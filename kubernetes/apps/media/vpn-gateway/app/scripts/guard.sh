#!/bin/bash
set -eo pipefail
. /default_config/settings.sh
. /config/settings.sh

gw=$(bridge fdb show dev vxlan0 | awk '$1 == "00:00:00:00:00:00" { for (i = 2; i < NF; i++) if ($i == "dst") print $(i + 1) }' | head -n 1)
if [ -z "$gw" ]; then
  echo "guard: no gateway address on vxlan0" >&2
  exit 1
fi

iptables -N POD_GATEWAY_GUARD 2>/dev/null || iptables -F POD_GATEWAY_GUARD
iptables -C INPUT -j POD_GATEWAY_GUARD 2>/dev/null || iptables -I INPUT 1 -j POD_GATEWAY_GUARD
iptables -A POD_GATEWAY_GUARD -p udp --dport "$VXLAN_PORT" -s "$gw" -j RETURN
iptables -A POD_GATEWAY_GUARD -p udp --dport "$VXLAN_PORT" -j DROP

iptables -N POD_GATEWAY_EGRESS 2>/dev/null || iptables -F POD_GATEWAY_EGRESS
iptables -C OUTPUT -o eth0 -j POD_GATEWAY_EGRESS 2>/dev/null || iptables -I OUTPUT 1 -o eth0 -j POD_GATEWAY_EGRESS
iptables -A POD_GATEWAY_EGRESS -m conntrack --ctstate ESTABLISHED,RELATED -j RETURN
for cidr in $DIRECT_CIDRS; do
  iptables -A POD_GATEWAY_EGRESS -d "$cidr" -j RETURN
done
iptables -A POD_GATEWAY_EGRESS -j REJECT

echo "guard: vxlan only from the gateway, eth0 limited to cluster traffic and replies"
