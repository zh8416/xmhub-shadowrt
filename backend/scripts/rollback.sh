#!/bin/sh
# ShadoWRT offline host-network rollback (pure POSIX sh)
# Idempotent: from either baseline single-NIC state or bridge state,
# returns the host to 10.20.3.10/22 on enu1u3 with default via 10.20.0.1 metric 1004.
# Never edits /etc/dhcpcd.conf and never restarts dhcpcd.
set -u

BASE=/data/backup/plugins/shadowrt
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

mkdir -p "$BASE/logs"
log() { echo "$(date '+%F %T') $*" >> "$LOG"; }

[ -f "$PRE/baseline.txt" ] && . "$PRE/baseline.txt"

log "=== ROLLBACK START ==="

# 1) Remove container and private docker network (do not restart docker daemon)
if [ -x "$DOCKER" ]; then
  "$DOCKER" rm -f "$CT" >/dev/null 2>&1 && log "removed container $CT"
  "$DOCKER" network rm "$NET" >/dev/null 2>&1 && log "removed network $NET"
fi

# 2) Wait until the kernel has fully released the bridge slave before configuring L3.
# docker network rm is asynchronous; racing it left the host without a default route.
i=0
while [ "$i" -lt 12 ]; do
  ip link show "$BR" >/dev/null 2>&1 || break
  ip link set "$NIC" nomaster >/dev/null 2>&1
  i=$((i + 1))
  sleep 1
done
if ip link show "$BR" >/dev/null 2>&1; then
  ip link set "$NIC" nomaster >/dev/null 2>&1
  ip addr flush dev "$BR" >/dev/null 2>&1
  ip link set "$BR" down >/dev/null 2>&1
  ip link del "$BR" >/dev/null 2>&1
  log "removed leftover bridge $BR"
fi
ip link set "$NIC" nomaster >/dev/null 2>&1
ip link set "$NIC" up >/dev/null 2>&1

# 3) Restore baseline address and default route with retries (BusyBox ip may reject
# L3 changes while docker is still tearing down the bridge).
i=0
while [ "$i" -lt 20 ]; do
  ip -4 addr show dev "$NIC" | awk '/inet / {print $2}' | while read -r a; do
    [ "$a" = "$HOST_IP" ] || ip addr del "$a" dev "$NIC" >/dev/null 2>&1
  done
  ip -4 addr show dev "$NIC" | grep -q "$HOST_IP" || \
    ip addr add "$HOST_IP" dev "$NIC" >/dev/null 2>&1
  ip route show | grep '^default ' | while read -r line; do
    case "$line" in
      "default via $GW dev $NIC"*"metric $METRIC"*) ;;
      *) ip route del default ${line#default } >/dev/null 2>&1 ;;
    esac
  done
  ip route replace default via "$GW" dev "$NIC" src "$HOST_SRC" metric "$METRIC" >/dev/null 2>&1
  ip route show | grep '^default ' | grep -q "default via $GW dev $NIC .* metric $METRIC" && break
  i=$((i + 1))
  sleep 1
done
log "baseline L3 restore attempts=$i"

# 4) Remove any competing default routes
# NOTE: BusyBox ip ignores "show default" filter, so always grep '^default ' explicitly.
ip route show | grep '^default ' | while read -r line; do
  case "$line" in
    "default via $GW dev $NIC"*"metric $METRIC"*) ;;
    *) ip route del default ${line#default } >/dev/null 2>&1 ;;
  esac
done
# 5) Guarantee the baseline default route exists after competing cleanup
i=0
while [ "$i" -lt 6 ]; do
  ip route show | grep '^default ' | grep -q "default via $GW dev $NIC .* metric $METRIC" && break
  ip route replace default via "$GW" dev "$NIC" src "$HOST_SRC" metric "$METRIC" >/dev/null 2>&1
  ip route show | grep '^default ' | grep -q "default via $GW dev $NIC .* metric $METRIC" && break
  i=$((i + 1))
  sleep 1
done

# 6) Clear proxy_arp if it was enabled
sysctl -w "net.ipv4.conf.$NIC.proxy_arp=0" >/dev/null 2>&1
if ip link show "$BR" >/dev/null 2>&1; then
  sysctl -w "net.ipv4.conf.$BR.proxy_arp=0" >/dev/null 2>&1
fi

# 7) Verify against baseline snapshot
ADDR_OK=0; ROUTE_OK=0; DHCP_OK=0
ip -4 addr show dev "$NIC" | grep -q "$HOST_IP" && ADDR_OK=1
ip route show | grep '^default ' | grep -q "default via $GW dev $NIC .* metric $METRIC" && ROUTE_OK=1
if [ -f "$PRE/dhcpcd.conf.sha256" ]; then
  CUR=$(sha256sum /etc/dhcpcd.conf | awk '{print $1}')
  OLD=$(awk '{print $1}' "$PRE/dhcpcd.conf.sha256")
  [ "$CUR" = "$OLD" ] && DHCP_OK=1
else
  DHCP_OK=1
fi

echo "$(date '+%F %T') STATUS addr=$ADDR_OK route=$ROUTE_OK dhcpcd=$DHCP_OK" >> "$LOG"
ip -4 addr show dev "$NIC" | grep 'inet ' >> "$LOG"
ip route show | grep '^default ' >> "$LOG"
log "=== ROLLBACK DONE ==="

[ "$ADDR_OK" = 1 ] && [ "$ROUTE_OK" = 1 ] && [ "$DHCP_OK" = 1 ]
