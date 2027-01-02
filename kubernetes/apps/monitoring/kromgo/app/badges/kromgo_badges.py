"""Publish kromgo README badges to the homelab-badges repository.

Runs in the cluster: reads kromgo over the service network, signs a GitHub
App JWT with the standard library only, writes metrics.yaml to one repository and
reports the outcome to a Gatus external endpoint. Any failure leaves the last
published file untouched and exits non-zero.
"""

import base64
import hashlib
import json
import logging
import math
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime

logger = logging.getLogger("kromgo_badges")

GITHUB_API = "https://api.github.com"
REPOSITORY_OWNER = "ChristfriedBalizou"
REPOSITORY_NAME = "homelab-badges"
TARGET_BRANCH = "main"
TARGET_PATH = "metrics.yaml"
REQUEST_TIMEOUT_SECONDS = 15
BADGE_TAGS = (
    "cluster_age_days",
    "cluster_node_count",
    "cluster_pod_count",
    "cluster_cpu_usage",
    "cluster_memory_usage",
    "cluster_power_usage",
    "cluster_uptime_days",
    "talos_version",
    "kubernetes_version",
    "flux_version",
)
GATUS_ENDPOINT_KEY = "kromgo_badges"
DEFAULT_KROMGO_URL = "http://kromgo.monitoring.svc.cluster.local:8080"
DEFAULT_GATUS_URL = "http://gatus.monitoring.svc.cluster.local"
CLIENT_ID_PATTERN = re.compile(r"^Iv[0-9A-Za-z.]{8,}$")
SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")
RSA_ENCRYPTION_OID = bytes.fromhex("2a864886f70d010101")


class BadgeError(Exception):
    """An expected failure with a short reason that is safe to report."""


@dataclass(frozen=True)
class Settings:
    client_id: str
    private_key_pem: str
    heartbeat_token: str
    kromgo_url: str
    gatus_url: str


@dataclass(frozen=True)
class RsaPrivateKey:
    modulus: int
    public_exponent: int
    private_exponent: int
    prime_p: int
    prime_q: int
    exponent_p: int
    exponent_q: int
    coefficient: int


@dataclass(frozen=True)
class HttpResult:
    status: int
    body: bytes

    def json(self) -> dict:
        try:
            return json.loads(self.body)
        except ValueError as error:
            raise BadgeError("response is not JSON") from error


def load_settings(environ: dict[str, str]) -> Settings:
    settings = Settings(
        client_id=environ.get("GITHUB_APP_CLIENT_ID", "").strip(),
        private_key_pem=environ.get("GITHUB_APP_PRIVATE_KEY", "").strip(),
        heartbeat_token=environ.get("KROMGO_HEARTBEAT_TOKEN", "").strip(),
        kromgo_url=environ.get("KROMGO_URL", DEFAULT_KROMGO_URL).rstrip("/"),
        gatus_url=environ.get("GATUS_URL", DEFAULT_GATUS_URL).rstrip("/"),
    )
    if not settings.heartbeat_token:
        raise BadgeError("KROMGO_HEARTBEAT_TOKEN is empty")
    if not CLIENT_ID_PATTERN.match(settings.client_id):
        raise BadgeError("GITHUB_APP_CLIENT_ID is empty or malformed")
    if not settings.private_key_pem:
        raise BadgeError("GITHUB_APP_PRIVATE_KEY is empty")
    return settings


def read_der_element(data: bytes, offset: int) -> tuple[int, bytes, int]:
    """Return (tag, value, next offset) for one DER TLV."""
    if offset + 2 > len(data):
        raise BadgeError("private key is malformed")
    tag = data[offset]
    length = data[offset + 1]
    position = offset + 2
    if length & 0x80:
        length_size = length & 0x7F
        if length_size == 0 or length_size > 4:
            raise BadgeError("private key is malformed")
        length = int.from_bytes(data[position : position + length_size])
        position += length_size
    end = position + length
    if end > len(data):
        raise BadgeError("private key is malformed")
    return tag, data[position:end], end


def split_der_elements(content: bytes) -> list[tuple[int, bytes]]:
    elements = []
    offset = 0
    while offset < len(content):
        element_tag, value, offset = read_der_element(content, offset)
        elements.append((element_tag, value))
    return elements


def read_der_sequence(data: bytes) -> list[tuple[int, bytes]]:
    tag, content, _ = read_der_element(data, 0)
    if tag != 0x30:
        raise BadgeError("private key is malformed")
    return split_der_elements(content)


def decode_pem(pem: str) -> tuple[str, bytes]:
    match = re.search(
        r"-----BEGIN ([A-Z ]+)-----(.*?)-----END \1-----", pem, re.DOTALL
    )
    if not match:
        raise BadgeError("private key is not PEM")
    try:
        der = base64.b64decode("".join(match.group(2).split()), validate=True)
    except ValueError as error:
        raise BadgeError("private key is malformed") from error
    return match.group(1), der


def unwrap_pkcs8(der: bytes) -> bytes:
    elements = read_der_sequence(der)
    if len(elements) < 3 or elements[1][0] != 0x30 or elements[2][0] != 0x04:
        raise BadgeError("private key is malformed")
    algorithm = split_der_elements(elements[1][1])
    if not algorithm or algorithm[0] != (0x06, RSA_ENCRYPTION_OID):
        raise BadgeError("private key is not RSA")
    return elements[2][1]


def parse_private_key(pem: str) -> RsaPrivateKey:
    label, der = decode_pem(pem)
    if label == "PRIVATE KEY":
        der = unwrap_pkcs8(der)
    elif label != "RSA PRIVATE KEY":
        raise BadgeError("private key type is unsupported")
    elements = read_der_sequence(der)
    if len(elements) < 9 or any(tag != 0x02 for tag, _ in elements[:9]):
        raise BadgeError("private key is malformed")
    numbers = [int.from_bytes(value) for _, value in elements[:9]]
    key = RsaPrivateKey(*numbers[1:9])
    if key.prime_p * key.prime_q != key.modulus or key.modulus.bit_length() < 2048:
        raise BadgeError("private key is inconsistent")
    return key


def encode_pkcs1_v15_sha256(message: bytes, modulus_length: int) -> int:
    digest_info = SHA256_DIGEST_INFO + hashlib.sha256(message).digest()
    padding_length = modulus_length - len(digest_info) - 3
    if padding_length < 8:
        raise BadgeError("private key is too short")
    encoded = b"\x00\x01" + b"\xff" * padding_length + b"\x00" + digest_info
    return int.from_bytes(encoded)


def apply_private_exponent(key: RsaPrivateKey, value: int) -> int:
    part_p = pow(value, key.exponent_p, key.prime_p)
    part_q = pow(value, key.exponent_q, key.prime_q)
    combined = (key.coefficient * (part_p - part_q)) % key.prime_p
    return part_q + combined * key.prime_q


def choose_blinding_factor(modulus: int) -> int:
    while True:
        candidate = secrets.randbelow(modulus - 2) + 2
        if math.gcd(candidate, modulus) == 1:
            return candidate


def sign_rs256(key: RsaPrivateKey, message: bytes) -> bytes:
    """RSASSA-PKCS1-v1_5 with SHA-256, blinded, verified before release."""
    modulus_length = (key.modulus.bit_length() + 7) // 8
    encoded = encode_pkcs1_v15_sha256(message, modulus_length)
    blinding = choose_blinding_factor(key.modulus)
    blinded = (encoded * pow(blinding, key.public_exponent, key.modulus)) % key.modulus
    blinded_signature = apply_private_exponent(key, blinded)
    signature = (blinded_signature * pow(blinding, -1, key.modulus)) % key.modulus
    if pow(signature, key.public_exponent, key.modulus) != encoded:
        raise BadgeError("signature self-check failed")
    return signature.to_bytes(modulus_length)


def encode_base64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def build_app_jwt(client_id: str, key: RsaPrivateKey, now: int) -> str:
    header = encode_base64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claims = {"iat": now - 60, "exp": now + 540, "iss": client_id}
    payload = encode_base64url(json.dumps(claims).encode())
    signing_input = f"{header}.{payload}".encode("ascii")
    return f"{header}.{payload}.{encode_base64url(sign_rs256(key, signing_input))}"


def send_request(
    method: str,
    url: str,
    headers: dict[str, str] | None = None,
    payload: dict | None = None,
) -> HttpResult:
    body = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(url, data=body, method=method)
    for name, value in (headers or {}).items():
        request.add_header(name, value)
    if body is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
            return HttpResult(response.status, response.read())
    except urllib.error.HTTPError as error:
        with error:
            return HttpResult(error.code, error.read())
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise BadgeError(f"{method} {urllib.parse.urlsplit(url).netloc} failed: {type(error).__name__}") from error


def github_headers(token: str, scheme: str = "token") -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"{scheme} {token}",
        "User-Agent": "kromgo-badges",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def fetch_badge(kromgo_url: str, tag: str) -> dict:
    result = send_request("GET", f"{kromgo_url}/badges/{tag}?format=shields")
    if result.status != 200:
        raise BadgeError(f"kromgo {tag} returned {result.status}")
    badge = result.json()
    if not isinstance(badge, dict) or not badge.get("label") or "message" not in badge:
        raise BadgeError(f"kromgo {tag} returned an invalid badge")
    return badge


def collect_badges(kromgo_url: str, pulled_at: str) -> dict[str, dict]:
    badges = {}
    failed_tags = []
    for tag in BADGE_TAGS:
        try:
            badges[tag] = fetch_badge(kromgo_url, tag) | {"pulledAt": pulled_at}
        except BadgeError as error:
            logger.error("badge %s failed: %s", tag, error)
            failed_tags.append(tag)
    if failed_tags:
        raise BadgeError(f"badges failed: {','.join(failed_tags)}")
    return badges


def mint_installation_token(settings: Settings) -> str:
    key = parse_private_key(settings.private_key_pem)
    app_jwt = build_app_jwt(settings.client_id, key, int(time.time()))
    repository = f"{GITHUB_API}/repos/{REPOSITORY_OWNER}/{REPOSITORY_NAME}"
    installation = send_request(
        "GET", f"{repository}/installation", github_headers(app_jwt, "Bearer")
    )
    if installation.status != 200:
        raise BadgeError(f"installation lookup returned {installation.status}")
    installation_id = installation.json().get("id")
    access = send_request(
        "POST",
        f"{GITHUB_API}/app/installations/{installation_id}/access_tokens",
        github_headers(app_jwt, "Bearer"),
        {"repositories": [REPOSITORY_NAME], "permissions": {"contents": "write"}},
    )
    if access.status != 201:
        raise BadgeError(f"token request returned {access.status}")
    token = access.json().get("token")
    if not token:
        raise BadgeError("token response has no token")
    verify_installation_scope(token)
    return token


def verify_installation_scope(token: str) -> None:
    """Refuse to run if the App can reach any repository besides the target."""
    listing = send_request(
        "GET", f"{GITHUB_API}/installation/repositories", github_headers(token)
    )
    if listing.status != 200:
        raise BadgeError(f"installation scope check returned {listing.status}")
    names = [
        repository.get("full_name", "").casefold()
        for repository in listing.json().get("repositories", [])
    ]
    if names != [f"{REPOSITORY_OWNER}/{REPOSITORY_NAME}".casefold()]:
        raise BadgeError(f"installation scope drift: {len(names)} repositories")


def render_metrics(badges: dict[str, dict]) -> bytes:
    return (json.dumps({"metrics": badges}, indent=2) + "\n").encode()


def publish_metrics(token: str, content: bytes) -> str:
    contents_url = (
        f"{GITHUB_API}/repos/{REPOSITORY_OWNER}/{REPOSITORY_NAME}"
        f"/contents/{TARGET_PATH}"
    )
    current = send_request(
        "GET", f"{contents_url}?ref={TARGET_BRANCH}", github_headers(token)
    )
    if current.status != 200:
        raise BadgeError(f"reading {TARGET_BRANCH} returned {current.status}")
    update = send_request(
        "PUT",
        contents_url,
        github_headers(token),
        {
            "message": "chore: refresh kromgo badges",
            "content": base64.b64encode(content).decode("ascii"),
            "sha": current.json().get("sha"),
            "branch": TARGET_BRANCH,
        },
    )
    if update.status not in (200, 201):
        raise BadgeError(f"writing {TARGET_BRANCH} returned {update.status}")
    return update.json().get("commit", {}).get("sha", "")


def report_to_gatus(
    gatus_url: str, heartbeat_token: str, success: bool, reason: str
) -> bool:
    query = {"success": "true" if success else "false"}
    if reason:
        query["error"] = reason[:200]
    url = (
        f"{gatus_url}/api/v1/endpoints/{GATUS_ENDPOINT_KEY}/external?"
        f"{urllib.parse.urlencode(query)}"
    )
    try:
        result = send_request(
            "POST", url, {"Authorization": f"Bearer {heartbeat_token}"}
        )
    except BadgeError as error:
        logger.error("gatus report failed: %s", error)
        return False
    if result.status != 200:
        logger.error("gatus report returned %s", result.status)
        return False
    return True


def run(environ: dict[str, str]) -> int:
    try:
        settings = load_settings(environ)
    except BadgeError as error:
        logger.error("configuration invalid: %s", error)
        heartbeat_token = environ.get("KROMGO_HEARTBEAT_TOKEN", "").strip()
        if heartbeat_token:
            gatus_url = environ.get("GATUS_URL", DEFAULT_GATUS_URL).rstrip("/")
            report_to_gatus(gatus_url, heartbeat_token, False, str(error))
        return 1
    try:
        pulled_at = datetime.now(UTC).isoformat(timespec="seconds")
        badges = collect_badges(settings.kromgo_url, pulled_at)
        token = mint_installation_token(settings)
        commit = publish_metrics(token, render_metrics(badges))
    except BadgeError as error:
        logger.error("refresh failed: %s", error)
        report_to_gatus(
            settings.gatus_url, settings.heartbeat_token, False, str(error)
        )
        return 1
    logger.info("published %d badges in commit %s", len(badges), commit)
    reported = report_to_gatus(
        settings.gatus_url, settings.heartbeat_token, True, ""
    )
    return 0 if reported else 1


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    sys.exit(run(dict(os.environ)))
