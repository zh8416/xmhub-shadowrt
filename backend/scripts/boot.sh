#!/bin/sh
# ShadoWRT boot self-heal
# Phase 1: when disabled, clean any leftover bridge/container and verify baseline state.
set -u

BASE=/data/backup/plugins/shadowrt
STATE="$BASE/state"
LOG="$BASE/logs/boot.log"
DOCKER=/data/docker/docker

mkdir -p "$STATE" "$BASE/logs"
log() { echo "$(date '+%F %T') $*" >> "$LOG"; }

ENABLED=0
[ -f "$STATE/enabled" ] && [ "$(cat "$STATE/enabled" | tr -d ' \r\n')" = "1" ] && ENABLED=1
MODE=baseline
[ -f "$STATE/mode" ] && MODE=$(cat "$STATE/mode" | tr -d ' \r\n')

log "=== BOOT CHECK enabled=$ENABLED mode=$MODE ==="

if [ "$ENABLED" = "0" ]; then
  RESIDUE=0
  ip link show br-shadow >/dev/null 2>&1 && RESIDUE=1
  if [ -x "$DOCKER" ]; then
    [ -n "$("$DOCKER" ps -aq -f name=shadowrt1 2>/dev/null)" ] && RESIDUE=1
  fi
  if [ "$RESIDUE" = "1" ]; then
    log "disabled but residue found, executing rollback"
    /bin/sh "$BASE/rollback.sh" >> "$LOG" 2>&1
  else
    log "baseline ok, no action"
  fi
else
  IP_MODE=static
  [ -f "$STATE/config.env" ] && . "$STATE/config.env"
  log "enabled=1 mode=$MODE, re-applying bridge (ip_mode=$IP_MODE)"
  if ! /bin/sh "$BASE/apply.sh" "$IP_MODE" >> "$LOG" 2>&1; then
    /bin/sh "$BASE/rollback.sh" >> "$LOG" 2>&1
    echo 0 > "$STATE/enabled"
    echo baseline > "$STATE/mode"
    log "boot re-apply failed, disabled auto-retry to avoid network flapping"
  fi
fi
log "=== BOOT CHECK DONE ==="
