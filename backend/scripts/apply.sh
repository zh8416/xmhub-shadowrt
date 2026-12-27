#!/bin/sh
# ShadoWRT phase-2 atomic bridge + container deployment
# Usage: sh /data/backup/plugins/shadowrt/apply.sh [static|dhcp]
# Runs entirely on the device; does not depend on the SSH session staying alive.
# Never edits /etc/dhcpcd.conf and never restarts dhcpcd.
set -u

BASE=/data/backup/plugins/shadowrt
STATE="$BASE/state"
LOG="$BASE/logs/apply.log"
PRE="$BASE/pre"
DOCKER=/data/docker/docker
NIC=enu1u3
BR=br-shadow
CT=shadowrt1
NET=shadow-lan
IMG=istoreos-official:arm64
HOST_IP=10.20.3.10/22
HOST_SRC=10.20.3.10
GW=10.20.0.1
METRIC=1004
CT_IP=10.20.3.11
CT_MAC=02:5a:73:68:61:01
IP_MODE=static
IMG=istoreos-official:arm64
DATA_DIR="$BASE/instances/$CT"

mkdir -p "$STATE" "$BASE/logs"
[ -f "$PRE/baseline.txt" ] && . "$PRE/baseline.txt"
[ -f "$STATE/config.env" ] && . "$STATE/config.env"
[ -n "${1:-}" ] && IP_MODE="$1"
mkdir -p "$DATA_DIR/etc-config" "$DATA_DIR/root" "$DATA_DIR/dropbear"
HISTORICAL=0
[ -f "$DATA_DIR/etc-config/network" ] && HISTORICAL=1
log() { echo "$(date '+%F %T') $*" >> "$LOG"; }

fail() {
  log "FAILED: $1 -> executing rollback"
  /bin/sh "$BASE/rollback.sh" >> "$LOG" 2>&1
  date +%s > "$STATE/cooldown"
  rm -f "$STATE/applying"
  echo 0 > "$STATE/enabled"
  echo baseline > "$STATE/mode"
  echo 0 > "$STATE/fail_count"
  systemctl start shadowrt-guard.service >/dev/null 2>&1
  exit 1
}

[ "$IP_MODE" = "static" ] || [ "$IP_MODE" = "dhcp" ] || fail "invalid ip mode: $IP_MODE"
[ -x "$DOCKER" ] || fail "docker client missing"
"$DOCKER" image inspect "$IMG" >/dev/null 2>&1 || fail "image $IMG missing"
[ -f "$STATE/root_hash" ] || fail "root hash file missing"

log "=== APPLY START mode=$IP_MODE ==="

# 1) Stop guard during the atomic transition, start 90s independent watchdog
systemctl stop shadowrt-guard.service >/dev/null 2>&1
echo 0 > "$STATE/fail_count"
touch "$STATE/applying"
nohup sh -c "sleep 90; if [ -f '$STATE/applying' ]; then echo \"\$(date '+%F %T') WATCHDOG: no success flag, rollback\" >> '$LOG'; sh '$BASE/rollback.sh' >> '$LOG' 2>&1; rm -f '$STATE/applying'; echo 0 > '$STATE/enabled'; echo baseline > '$STATE/mode'; systemctl start shadowrt-guard.service >/dev/null 2>&1; fi" >/dev/null 2>&1 &
log "watchdog armed (90s)"

# 2) Create private docker bridge (172.30.0.0/24 -> br-shadow)
if ! "$DOCKER" network inspect "$NET" >/dev/null 2>&1; then
  "$DOCKER" network create --driver bridge \
    --subnet 172.30.0.0/24 --gateway 172.30.0.1 \
    --opt com.docker.network.bridge.name="$BR" \
    "$NET" >> "$LOG" 2>&1 || fail "create docker network"
fi
ip link show "$BR" >/dev/null 2>&1 || fail "bridge $BR not created"

# 3) Atomic L3 migration to br-shadow (order verified on 2026-12-23)
# BusyBox ip rejects "src" before an address exists on the target device,
# so move the address first, then set routes; all steps run in one local script.
ip link set "$BR" up >/dev/null 2>&1 || fail "bring up $BR"
ip addr del "$HOST_IP" dev "$NIC" >/dev/null 2>&1
ip link set "$NIC" nomaster >/dev/null 2>&1
ip link set "$NIC" master "$BR" >/dev/null 2>&1 || fail "enslave $NIC"
ip -4 addr show dev "$BR" 2>/dev/null | grep -q "$HOST_IP" || \
  ip addr add "$HOST_IP" dev "$BR" >/dev/null 2>&1 || fail "addr add on $BR"
ip link set "$NIC" up >/dev/null 2>&1
ip route replace default via "$GW" dev "$BR" src "$HOST_SRC" metric "$METRIC" >/dev/null 2>&1 || fail "route replace default"
ip route replace 10.20.0.0/22 dev "$BR" src "$HOST_SRC" metric "$METRIC" >/dev/null 2>&1
ip route show | grep '^default ' | grep "dev $NIC " | while read -r line; do
  ip route del default ${line#default } >/dev/null 2>&1
done
ip -4 addr show dev "$NIC" | awk '/inet / {print $2}' | while read -r a; do
  ip addr del "$a" dev "$NIC" >/dev/null 2>&1
done
log "L3 migrated to $BR"

ping -c 1 -W 2 "$GW" >/dev/null 2>&1 || fail "gateway unreachable after migration"
ping -c 1 -W 2 223.5.5.5 >/dev/null 2>&1 || fail "public net unreachable after migration"
log "host connectivity OK after migration"

# 4) Start container with persistent data directory on the mechanical disk.
# Back up historical UCI config into /root before uci-defaults can rewrite bind-mounted /etc/config.
rm -rf "$DATA_DIR/root/history-config"
if [ "$HISTORICAL" = "1" ]; then
  mkdir -p "$DATA_DIR/root/history-config"
  cp -a "$DATA_DIR/etc-config/." "$DATA_DIR/root/history-config/" 2>/dev/null || true
fi
"$DOCKER" rm -f "$CT" >/dev/null 2>&1
"$DOCKER" run -d --name "$CT" --hostname "$CT" \
  --network "$NET" --ip 172.30.0.2 --mac-address "$CT_MAC" \
  --privileged --restart unless-stopped \
  -v "$DATA_DIR/etc-config:/etc/config:rw" \
  -v "$DATA_DIR/root:/root:rw" \
  -v "$DATA_DIR/dropbear:/etc/dropbear:rw" \
  "$IMG" /sbin/init >> "$LOG" 2>&1 || fail "docker run"
i=0
while [ "$i" -lt 40 ]; do
  "$DOCKER" inspect -f '{{.State.Running}}' "$CT" 2>/dev/null | grep -q true || break
  "$DOCKER" exec "$CT" sh -c "grep -q \"config interface 'lan'\" /etc/config/network" >/dev/null 2>&1 && break
  i=$((i + 1))
  sleep 1
done
"$DOCKER" inspect -f '{{.State.Running}}' "$CT" 2>/dev/null | grep -q true || fail "container not running"
"$DOCKER" exec "$CT" sh -c "grep -q \"config interface 'lan'\" /etc/config/network" >/dev/null 2>&1 || fail "uci-defaults did not generate lan section"

# 5) Build and run container init script (强制关闭 DHCP 服务端)
# NOTE: iStoreOS 25.12.6 defaults lan to br-lan, which fails with NO_DEVICE inside
# Docker. Modify the uci-defaults generated config with uci instead of overwriting it.
ROOT_HASH=$(cat "$STATE/root_hash" | tr -d ' \r\n')
cat > "$BASE/container-init.sh" <<INTEOF
#!/bin/sh
set -e
HASH='$ROOT_HASH'
IP_MODE='$IP_MODE'
CT_IP='$CT_IP'
GW='$GW'
HISTORICAL='$HISTORICAL'

# Wait for procd/ubus before calling /etc/init.d/network restart
i=0
while [ "\$i" -lt 20 ]; do
  ubus call system board >/dev/null 2>&1 && break
  i=\$((i + 1))
  sleep 1
done
# Restore historical user config files (network/dhcp are managed by this plugin)
if [ "\$HISTORICAL" = "1" ] && [ -d /root/history-config ]; then
  for f in /root/history-config/*; do
    [ -f "\$f" ] || continue
    b=\$(basename "\$f")
    case "\$b" in network|dhcp) continue ;; esac
    cp -f "\$f" "/etc/config/\$b" 2>/dev/null || true
  done
fi

uci -q get network.lan.device >/dev/null 2>&1 || uci set network.lan='interface'
uci set network.lan.device='eth0'
for s in \$(uci show network | grep '=device' | grep "name='br-lan'" | cut -d. -f2); do
  uci -q delete network.\$s || true
done
uci -q delete network.lan6 || true

if [ "\$IP_MODE" = "static" ]; then
  uci set network.lan.proto='static'
  uci set network.lan.ipaddr='$CT_IP'
  uci set network.lan.netmask='255.255.252.0'
  uci set network.lan.gateway='$GW'
  uci -q delete network.lan.dns || true
  uci add_list network.lan.dns='$GW'
else
  uci set network.lan.proto='dhcp'
  for k in ipaddr netmask gateway dns; do uci -q delete network.lan.\$k || true; done
fi
uci commit network
ip link set eth0 up
sh /root/container-init-ip.sh
sleep 2

if [ "\$HISTORICAL" != "1" ]; then
cat > /etc/config/system <<'SYSCFG'
config system
	option hostname 'shadowrt1'
	option ttylogin '0'
	option zonename 'Asia/Shanghai'
	option timezone 'CST-8'

config timeserver 'ntp'
	list server 'ntp.aliyun.com'
	list server 'ntp.tencent.com'
SYSCFG
fi

# Hard guard: never serve DHCP / RA inside the container
uci -q batch <<'UDHCP'
set dhcp.lan.ignore='1'
set dhcp.lan.dhcpv4='disabled'
set dhcp.lan.dhcpv6='disabled'
set dhcp.lan.ra='disabled'
set quickstart.main.disable_dhns='1'
commit dhcp
commit quickstart
UDHCP
/etc/init.d/dnsmasq disable >/dev/null 2>&1 || true
/etc/init.d/dnsmasq stop >/dev/null 2>&1 || true
/etc/init.d/odhcpd disable >/dev/null 2>&1 || true
/etc/init.d/odhcpd stop >/dev/null 2>&1 || true

sed -i "s|^root:[^:]*:|root:\$HASH:|" /etc/shadow
chmod 600 /etc/shadow
/etc/init.d/rpcd enable >/dev/null 2>&1 || true
/etc/init.d/rpcd restart >/dev/null 2>&1 || true
/etc/init.d/uhttpd enable >/dev/null 2>&1 || true
/etc/init.d/uhttpd restart >/dev/null 2>&1 || true
grep -q '/etc/init.d/rpcd start' /etc/rc.local || sed -i '/^exit 0/i /etc/init.d/rpcd start >/dev/null 2>&1' /etc/rc.local
grep -q 'container-init-ip.sh' /etc/rc.local || sed -i '/^exit 0/i sh /root/container-init-ip.sh >/dev/null 2>&1' /etc/rc.local
echo '=== CONTAINER IP ==='
ip -4 addr show dev eth0 | grep 'inet ' || true
ip route show | head -5
INTEOF
chmod 644 "$BASE/container-init.sh"
# Direct IP setup script (bind-mounted in /root): avoids /etc/init.d/network restart
# failing on the fuse.cfs-backed /etc/config, and runs again on every container start.
cat > "$DATA_DIR/root/container-init-ip.sh" <<IPEOF
#!/bin/sh
IP_MODE='$IP_MODE'
CT_IP='$CT_IP'
GW='$GW'
ip link set eth0 up >/dev/null 2>&1
ip -4 addr flush dev eth0 >/dev/null 2>&1
if [ "\$IP_MODE" = "static" ]; then
  ip addr add "\$CT_IP/22" dev eth0 >/dev/null 2>&1
  ip route replace default via "\$GW" dev eth0 >/dev/null 2>&1
else
  udhcpc -i eth0 -n -q -t 6 >/dev/null 2>&1 || true
fi
IPEOF
chmod 755 "$DATA_DIR/root/container-init-ip.sh"
"$DOCKER" cp "$BASE/container-init.sh" "$CT:/root/container-init.sh" >> "$LOG" 2>&1 || fail "docker cp init"
"$DOCKER" exec "$CT" sh /root/container-init.sh >> "$LOG" 2>&1 || fail "container init"

# 6) Verify container IP came up, DHCP service is off, and connectivity works
i=0
while [ "$i" -lt 12 ]; do
  if [ "$IP_MODE" = "static" ]; then
    "$DOCKER" exec "$CT" ip -4 addr show dev eth0 2>/dev/null | grep -q "$CT_IP/22" && break
  else
    "$DOCKER" exec "$CT" ip -4 addr show dev eth0 2>/dev/null | grep -q 'inet 10\.20\.' && break
  fi
  i=$((i + 1))
  sleep 1
done
if [ "$IP_MODE" = "static" ]; then
  "$DOCKER" exec "$CT" ip -4 addr show dev eth0 2>/dev/null | grep -q "$CT_IP/22" || fail "container static IP not applied"
else
  "$DOCKER" exec "$CT" ip -4 addr show dev eth0 2>/dev/null | grep -q 'inet 10\.20\.' || fail "container DHCP lease not obtained"
fi
if "$DOCKER" exec "$CT" sh -c "netstat -lun 2>/dev/null | grep -qE ':67 |:547 '" 2>/dev/null; then
  fail "DHCP server detected inside container"
fi
ping_ok() {
  k=0
  while [ "$k" -lt 3 ]; do
    "$@" >/dev/null 2>&1 && return 0
    k=$((k + 1))
    sleep 1
  done
  return 1
}
ping_ok "$DOCKER" exec "$CT" ping -c 1 -W 2 "$GW" || fail "container -> gateway"
ping_ok "$DOCKER" exec "$CT" ping -c 1 -W 2 "$HOST_SRC" || fail "container -> host"
if [ "$IP_MODE" = "static" ]; then
  ping_ok ping -c 1 -W 2 "$CT_IP" || fail "host -> container static IP"
fi
ping -c 1 -W 2 "$GW" >/dev/null 2>&1 || fail "host gateway final"
ping -c 1 -W 2 223.5.5.5 >/dev/null 2>&1 || fail "host public final"
CUR_SHA=$(sha256sum /etc/dhcpcd.conf | awk '{print $1}')
OLD_SHA=$(awk '{print $1}' "$PRE/dhcpcd.conf.sha256")
[ "$CUR_SHA" = "$OLD_SHA" ] || fail "dhcpcd.conf changed"

# 7) Success: switch guard mode, cancel watchdog
rm -f "$STATE/applying"
echo bridge > "$STATE/mode"
echo 0 > "$STATE/fail_count"
systemctl start shadowrt-guard.service >/dev/null 2>&1
log "=== APPLY SUCCESS mode=$IP_MODE ==="
echo "CONTAINER_IP=$("$DOCKER" exec "$CT" ip -4 addr show dev eth0 | grep -m1 'inet ' | awk '{print $2}')"
exit 0
