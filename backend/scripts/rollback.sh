#!/bin/sh
# ShadoWRT offline host-network rollback (pure POSIX sh)
# Idempotent: returns the host to 10.20.3.10/22 on enu1u3 with default via
# 10.20.0.1 metric 1004, proxy_arp off, and no side-router route.
# Never edits /etc/dhcpcd.conf and never restarts dhcpcd.
set -u

BASE=/data/backup/plugins/shadowrt
STATE="$BASE/state"
LOG="$BASE/logs/rollback.log"
PRE="$BASE/pre"
DOCKER=/data/docker/docker
NIC=enu1u3
BR=br-shadow
CT=shadowrt1
NET=shadow-lan
HOST_IP=10.20.3.10/22
HOST_SRC=10.20.3.10
GW=10.20.0.1
METRIC=1004
CT_IP=10.20.3.11

mkdir -p "$BASE/logs"
log() { echo "$(date '+%F %T') $*" >> "$LOG"; }
# IFF_UP from sysfs (BusyBox "ip link show" omits the "state UP" token)
link_up() {
  F=$(cat "/sys/class/net/$1/flags" 2>/dev/null || echo 0)
  [ $((F & 1)) -eq 1 ]
}

[ -f "$PRE/baseline.txt" ] && . "$PRE/baseline.txt"
[ -f "$STATE/config.env" ] && . "$STATE/config.env"
[ -f "$STATE/ct-ip" ] && CT_IP=$(cat "$STATE/ct-ip" | tr -d ' \r\n')

log "=== ROLLBACK START (proxy_arp mode) ==="

# 1) Restore host L3 FIRST, with zero routing blackout.
i=0
while [ "$i" -lt 3 ]; do
  ip link set "$NIC" nomaster >/dev/null 2>&1
  ip link set "$NIC" up >/dev/null 2>&1
  ip -4 addr show dev "$NIC" | grep -q "$HOST_IP" || \
    ip addr add "$HOST_IP" dev "$NIC" >/dev/null 2>&1
  ip route replace default via "$GW" dev "$NIC" src "$HOST_SRC" metric "$METRIC" >/dev/null 2>&1
  ip route show | grep '^default ' | while read -r line; do
    case "$line" in
      "default via $GW dev $NIC"*"metric $METRIC"*) ;;
      *) ip route del default ${line#default } >/dev/null 2>&1 ;;
    esac
  done
  ip -4 addr show dev "$NIC" | grep -q "$HOST_IP" && \
    ip route show | grep '^default ' | grep -q "default via $GW dev $NIC .* metric $METRIC" && break
  i=$((i + 1))
  sleep 1
done
log "baseline L3 restore attempts=$i"

# 2) Disable proxy_arp and remove route to the side-router IP.
sysctl -w "net.ipv4.conf.$NIC.proxy_arp=0" >/dev/null 2>&1
ip route show | grep "dev $BR " | grep -q "$CT_IP" && \
  ip route del "$CT_IP/32" dev "$BR" >/dev/null 2>&1
rm -f "$STATE/ct-ip"

# 3) Remove container and private docker network (host NIC is never enslaved).
if [ -x "$DOCKER" ]; then
  "$DOCKER" rm -f "$CT" >/dev/null 2>&1 && log "removed container $CT"
  "$DOCKER" network rm "$NET" >/dev/null 2>&1 && log "removed network $NET"
fi

# 4) Final link + route convergence AFTER docker teardown.
LINK_UP=0
i=0
while [ "$i" -lt 15 ]; do
  ip link set "$NIC" nomaster >/dev/null 2>&1
  ip link set "$NIC" up >/dev/null 2>&1
  ip -4 addr show dev "$NIC" | grep -q "$HOST_IP" || \
    ip addr add "$HOST_IP" dev "$NIC" >/dev/null 2>&1
  ip route replace default via "$GW" dev "$NIC" src "$HOST_SRC" metric "$METRIC" >/dev/null 2>&1
  ip route show | grep '^default ' | while read -r line; do
    case "$line" in
      "default via $GW dev $NIC"*"metric $METRIC"*) ;;
      *) ip route del default ${line#default } >/dev/null 2>&1 ;;
    esac
  done
  link_up "$NIC" && \
    ip -4 addr show dev "$NIC" | grep -q "$HOST_IP" && \
    ip route show | grep '^default ' | grep -q "default via $GW dev $NIC .* metric $METRIC" && {
      LINK_UP=1
      break
    }
  i=$((i + 1))
  sleep 1
done
log "final link+route convergence attempts=$i link_up=$LINK_UP"

# 5) Clear proxy_arp on any leftover bridge
if ip link show "$BR" >/dev/null 2>&1; then
  sysctl -w "net.ipv4.conf.$BR.proxy_arp=0" >/dev/null 2>&1
fi

# 6) Verify against baseline snapshot
ADDR_OK=0; ROUTE_OK=0; DHCP_OK=0; LINK_OK=0; PROXY_OK=0
link_up "$NIC" && LINK_OK=1
ip -4 addr show dev "$NIC" | grep -q "$HOST_IP" && ADDR_OK=1
ip route show | grep '^default ' | grep -q "default via $GW dev $NIC .* metric $METRIC" && ROUTE_OK=1
PVAL=$(cat "/proc/sys/net/ipv4/conf/$NIC/proxy_arp" 2>/dev/null || echo 0)
[ "$PVAL" = "0" ] && PROXY_OK=1
if [ -f "$PRE/dhcpcd.conf.sha256" ]; then
  CUR=$(sha256sum /etc/dhcpcd.conf | awk '{print $1}')
  OLD=$(awk '{print $1}' "$PRE/dhcpcd.conf.sha256")
  [ "$CUR" = "$OLD" ] && DHCP_OK=1
else
  DHCP_OK=1
fi

echo "$(date '+%F %T') STATUS link=$LINK_OK addr=$ADDR_OK route=$ROUTE_OK proxy_arp=$PROXY_OK dhcpcd=$DHCP_OK" >> "$LOG"
ip -4 addr show dev "$NIC" | grep 'inet ' >> "$LOG"
ip route show | grep '^default ' >> "$LOG"
log "=== ROLLBACK DONE ==="

[ "$LINK_OK" = 1 ] && [ "$ADDR_OK" = 1 ] && [ "$ROUTE_OK" = 1 ] && \
  [ "$PROXY_OK" = 1 ] && [ "$DHCP_OK" = 1 ]
