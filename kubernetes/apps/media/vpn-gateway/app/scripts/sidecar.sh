#!/bin/bash
set -e
. /default_config/settings.sh
. /config/settings.sh

vxlan_gateway_ip="$VXLAN_IP_NETWORK.1"

/bin/bash /scripts/guard.sh || true

while true; do
  while ping -c "$CONNECTION_RETRY_COUNT" "$vxlan_gateway_ip" > /dev/null; do
    sleep 10 &
    wait $!
  done
  echo "gateway $vxlan_gateway_ip unreachable, reconnecting to $GATEWAY_NAME"
  iptables -F POD_GATEWAY_GUARD 2>/dev/null || true
  /bin/client_init.sh
  /bin/bash /scripts/guard.sh
done
