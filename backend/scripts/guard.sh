#!/bin/sh
# ShadoWRT host-network health guard (runs every 10s, independent of Hub)
# Phase 1: baseline monitor mode only; never creates a bridge, never touches dhcpcd.conf.
set -u

BASE=/data/backup/plugins/shadowrt
STATE="$BASE/state"
LOG="$BASE/logs/guard.log"
DOCKER=/data/docker/docker
NIC=enu1u3
BR=br-shadow
CT=shadowrt1
GW=10.20.0.1
METRIC=1004
HOST_IP=10.20.3.10/22
HOST_SRC=10.20.3.10

mkdir -p "$STATE" "$BASE/logs"
[ -f "$BASE/pre/baseline.txt" ] && . "$BASE/pre/baseline.txt"

log() { echo "$(date '+%F %T') $*" >> "$LOG"; }
# IFF_UP from sysfs (BusyBox "ip link show" omits the "state UP" token)
link_up() {
  F=$(cat "/sys/class/net/$1/flags" 2>/dev/null || echo 0)
  [ $((F & 1)) -eq 1 ]
}

MODE=baseline
[ -f "$STATE/mode" ] && MODE=$(cat "$STATE/mode" | tr -d ' \r\n')
FAIL_FILE="$STATE/fail_count"
DRILL_FILE="$STATE/drill-fail"
COOLDOWN_FILE="$STATE/cooldown"
COOLDOWN=60
log "=== GUARD START mode=$MODE ==="

while :; do
  # Stay silent while an atomic apply/rollback transaction is in progress
  if [ -f "$STATE/applying" ]; then
    sleep 10
    continue
  fi
  # Cooldown after a rollback to avoid repeated network perturbations
  if [ -f "$COOLDOWN_FILE" ]; then
    NOW=$(date +%s)
    LAST=$(cat "$COOLDOWN_FILE" 2>/dev/null || echo 0)
    case "$LAST" in ''|*[!0-9]*) LAST=0 ;; esac
    if [ $((NOW - LAST)) -lt "$COOLDOWN" ]; then
      sleep 10
      continue
    fi
    rm -f "$COOLDOWN_FILE"
  fi
  # Docker bridge teardown can asynchronously clear IFF_UP on the physical NIC
  # even after IP/route were restored. Re-assert UP before any L3 check.
  if ! link_up "$NIC"; then
    if [ "$MODE" = "baseline" ] && ip link show dev "$NIC" | grep -q 'master '; then
      ip link set "$NIC" nomaster >/dev/null 2>&1
    fi
    ip link set "$NIC" up >/dev/null 2>&1
    link_up "$NIC" && log "CORRECT: brought $NIC UP"
  fi
  L3_OK=1
  if [ "$MODE" = "bridge" ]; then
    # proxy_arp mode: host NIC enu1u3 keeps its baseline IP/route and is NEVER
    # enslaved to br-shadow. Forwarding relies on ip_forward + proxy_arp on
    # enu1u3 + a /32 route to the container's LAN IP via br-shadow.
    ip -4 addr show dev "$NIC" 2>/dev/null | grep -q "$HOST_IP" || {
      ip -4 addr show dev "$NIC" | awk '/inet / {print $2}' | while read -r a; do
        ip addr del "$a" dev "$NIC" >/dev/null 2>&1
      done
      ip addr add "$HOST_IP" dev "$NIC" >/dev/null 2>&1
      log "CORRECT: restored baseline address on $NIC"
    }
    ip route show | grep '^default ' | grep -q "default via $GW dev $NIC .* metric $METRIC" || {
      ip route replace default via "$GW" dev "$NIC" src "$HOST_SRC" metric "$METRIC" >/dev/null 2>&1
      log "CORRECT: restored baseline default route on $NIC"
    }
    sysctl -w net.ipv4.ip_forward=1 >/dev/null 2>&1
    PVAL=$(cat "/proc/sys/net/ipv4/conf/$NIC/proxy_arp" 2>/dev/null || echo 0)
    [ "$PVAL" = "1" ] || {
      sysctl -w "net.ipv4.conf.$NIC.proxy_arp=1" >/dev/null 2>&1
      log "CORRECT: enabled proxy_arp on $NIC"
    }
    sysctl -w "net.ipv4.conf.$BR.proxy_arp=0" >/dev/null 2>&1
    CT_ACTUAL=$(cat "$STATE/ct-ip" 2>/dev/null | tr -d ' \r\n')
    if [ -n "$CT_ACTUAL" ]; then
      ip route show | grep -qE "$CT_ACTUAL(/32)? dev $BR " || {
        ip route replace "$CT_ACTUAL/32" dev "$BR" src "$HOST_SRC" >/dev/null 2>&1
        log "CORRECT: restored proxy_arp route to $CT_ACTUAL"
      }
    fi
    ip -4 addr show dev "$NIC" 2>/dev/null | grep -q "$HOST_IP" || L3_OK=0
    ip route show | grep '^default ' | grep -q "default via $GW dev $NIC .* metric $METRIC" || L3_OK=0
    [ "$(cat "/proc/sys/net/ipv4/conf/$NIC/proxy_arp" 2>/dev/null || echo 0)" = "1" ] || L3_OK=0
  else
    ip -4 addr show dev "$NIC" 2>/dev/null | grep -q "$HOST_IP" || {
      ip addr add "$HOST_IP" dev "$NIC" >/dev/null 2>&1
      log "CORRECT: restored baseline address on $NIC"
    }
    ip route show | grep '^default ' | grep -q "default via $GW dev $NIC .* metric $METRIC" || {
      ip route replace default via "$GW" dev "$NIC" src "$HOST_SRC" metric "$METRIC" >/dev/null 2>&1
      log "CORRECT: restored baseline default route on $NIC"
    }
    ip -4 addr show dev "$NIC" 2>/dev/null | grep -q "$HOST_IP" || L3_OK=0
    ip route show | grep '^default ' | grep -q "default via $GW dev $NIC .* metric $METRIC" || L3_OK=0
    # Baseline mode: remove any competing default route (e.g. drill injected)
    ip route show | grep '^default ' | while read -r line; do
      case "$line" in
        "default via $GW dev $NIC"*"metric $METRIC"*) ;;
        *) ip route del default ${line#default } >/dev/null 2>&1
           log "CORRECT: removed competing default route: $line" ;;
      esac
    done
    [ "$(cat "/proc/sys/net/ipv4/conf/$NIC/proxy_arp" 2>/dev/null || echo 0)" = "0" ] || {
      sysctl -w "net.ipv4.conf.$NIC.proxy_arp=0" >/dev/null 2>&1
      log "CORRECT: disabled proxy_arp on $NIC"
    }
  fi

  NET_OK=1
  ping -c 1 -W 2 "$GW" >/dev/null 2>&1 || NET_OK=0
  if [ -f "$DRILL_FILE" ]; then
    NET_OK=0
  else
    ping -c 1 -W 2 223.5.5.5 >/dev/null 2>&1 || NET_OK=0
  fi

  DHCP_SRV=0
  if command -v ss >/dev/null 2>&1; then
    ss -lun 2>/dev/null | grep -qE ':67[[:space:]]|:547[[:space:]]' && DHCP_SRV=1
  fi
  if [ "$DHCP_SRV" = 0 ] && [ -x "$DOCKER" ] && \
     "$DOCKER" inspect -f '{{.State.Running}}' "$CT" 2>/dev/null | grep -q true; then
    "$DOCKER" exec "$CT" sh -c "netstat -lun 2>/dev/null | grep -qE ':67[[:space:]]|:547[[:space:]]'" >/dev/null 2>&1 && DHCP_SRV=1
  fi

  FAIL=$(cat "$FAIL_FILE" 2>/dev/null || echo 0)
  case "$FAIL" in ''|*[!0-9]*) FAIL=0 ;; esac

  if [ "$DHCP_SRV" = 1 ]; then
    log "ALERT: DHCP server port detected, stopping container and rolling back"
    [ -x "$DOCKER" ] && "$DOCKER" stop "$CT" >/dev/null 2>&1
    /bin/sh "$BASE/rollback.sh" >/dev/null 2>&1
    date +%s > "$COOLDOWN_FILE"
    FAIL=0
    rm -f "$DRILL_FILE"
  elif [ "$L3_OK" = 0 ] || [ "$NET_OK" = 0 ]; then
    FAIL=$((FAIL + 1))
    if [ "$L3_OK" = 0 ]; then log "ALERT: L3 mismatch mode=$MODE fail=$FAIL/3"; fi
    if [ "$NET_OK" = 0 ]; then log "ALERT: connectivity check failed fail=$FAIL/3"; fi
  else
    FAIL=0
  fi
  echo "$FAIL" > "$FAIL_FILE"

  if [ "$FAIL" -ge 3 ]; then
    # Only roll back on a real outage; a transient public-net blip with a
    # reachable gateway is logged and ignored to avoid perturbing the host.
    if ping -c 1 -W 2 "$GW" >/dev/null 2>&1 && [ "$L3_OK" = 1 ] && [ ! -f "$DRILL_FILE" ]; then
      log "INFO: public-net transient blip with gateway OK, skip rollback"
      echo 0 > "$FAIL_FILE"
    else
      log "ALERT: 3 consecutive failures, executing rollback"
      /bin/sh "$BASE/rollback.sh" >/dev/null 2>&1
      date +%s > "$COOLDOWN_FILE"
      echo 0 > "$FAIL_FILE"
      rm -f "$DRILL_FILE"
    fi
  fi

  if [ -f "$LOG" ]; then
    LINES=$(wc -l < "$LOG")
    if [ "$LINES" -gt 500 ]; then
      tail -n 200 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"
    fi
  fi
  sleep 10
done
