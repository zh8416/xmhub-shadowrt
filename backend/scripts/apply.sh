#!/bin/sh
# ShadoWRT proxy_arp side-router deployment (pure POSIX sh)
# Usage: sh /data/backup/plugins/shadowrt/apply.sh [static]
# Runs entirely on the device; does not depend on the SSH session staying alive.
# Never edits /etc/dhcpcd.conf, never restarts dhcpcd, and NEVER enslaves the
# physical NIC enu1u3 to a bridge: on firmware 1.0.10.499 the r8152 USB NIC
# locks up permanently in bridge promiscuous mode under side-router traffic,
# requiring a power cycle. Instead the host forwards IP packets between
# enu1u3 and the isolated Docker bridge br-shadow, and answers ARP for the
# side-router IP via proxy_arp (no NAT, host MAC shared on the LAN).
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
DOCKER_IP=172.30.0.2
DOCKER_GW=172.30.0.1
IP_MODE=static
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

# Single-NIC proxy_arp requires a fixed LAN IP; DHCP client mode is unsupported.
[ "$IP_MODE" = "static" ] || fail "invalid ip mode: $IP_MODE"
[ -x "$DOCKER" ] || fail "docker client missing"
"$DOCKER" image inspect "$IMG" >/dev/null 2>&1 || fail "image $IMG missing"
[ -f "$STATE/root_hash" ] || fail "root hash file missing"

log "=== APPLY START mode=$IP_MODE (proxy_arp, no host bridge) ==="

# 1) Stop guard during the atomic transition, start 90s independent watchdog
systemctl stop shadowrt-guard.service >/dev/null 2>&1
echo 0 > "$STATE/fail_count"
touch "$STATE/applying"
nohup sh -c "sleep 90; if [ -f '$STATE/applying' ]; then echo \"\$(date '+%F %T') WATCHDOG: no success flag, rollback\" >> '$LOG'; sh '$BASE/rollback.sh' >> '$LOG' 2>&1; rm -f '$STATE/applying'; echo 0 > '$STATE/enabled'; echo baseline > '$STATE/mode'; systemctl start shadowrt-guard.service >/dev/null 2>&1; fi" >/dev/null 2>&1 &
log "watchdog armed (90s)"

# 2) Create isolated private docker bridge (172.30.0.0/24 -> br-shadow).
# enu1u3 is intentionally NOT enslaved; the host stays in normal non-promisc mode.
if ! "$DOCKER" network inspect "$NET" >/dev/null 2>&1; then
  "$DOCKER" network create --driver bridge \
    --subnet 172.30.0.0/24 --gateway "$DOCKER_GW" \
    --opt com.docker.network.bridge.name="$BR" \
    "$NET" >> "$LOG" 2>&1 || fail "create docker network"
fi
ip link show "$BR" >/dev/null 2>&1 || fail "bridge $BR not created"
ip link set "$BR" up >/dev/null 2>&1 || fail "bring up $BR"

# 3) Enable host IP forwarding + proxy_arp on the physical NIC only.
# proxy_arp on br-shadow must stay 0 so the host never answers its own ARP.
sysctl -w net.ipv4.ip_forward=1 >/dev/null 2>&1 || fail "enable ip_forward"
sysctl -w "net.ipv4.conf.$NIC.proxy_arp=1" >/dev/null 2>&1 || fail "enable proxy_arp"
sysctl -w "net.ipv4.conf.$BR.proxy_arp=0" >/dev/null 2>&1 || true
if [ "$IP_MODE" = "static" ]; then
  ip route replace "$CT_IP/32" dev "$BR" src "$HOST_SRC" >/dev/null 2>&1 || fail "proxy_arp route"
fi
log "proxy_arp forwarding enabled on $NIC (host NIC untouched)"

# 4) Start container with persistent data directory on the mechanical disk.
rm -rf "$DATA_DIR/root/history-config"
if [ "$HISTORICAL" = "1" ]; then
  mkdir -p "$DATA_DIR/root/history-config"
  cp -a "$DATA_DIR/etc-config/." "$DATA_DIR/root/history-config/" 2>/dev/null || true
fi
"$DOCKER" rm -f "$CT" >/dev/null 2>&1
"$DOCKER" run -d --name "$CT" --hostname "$CT" \
  --network "$NET" --ip "$DOCKER_IP" \
  --cap-add NET_ADMIN --cap-add NET_RAW --cap-add SYS_ADMIN \
  --restart unless-stopped \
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
ROOT_HASH=$(cat "$STATE/root_hash" | tr -d ' \r\n')
cat > "$BASE/container-init.sh" <<INTEOF
#!/bin/sh
set -e
HASH='$ROOT_HASH'
IP_MODE='$IP_MODE'
CT_IP='$CT_IP'
GW='$GW'
DOCKER_IP='$DOCKER_IP'
DOCKER_GW='$DOCKER_GW'
HISTORICAL='$HISTORICAL'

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
  uci set network.lan.ipaddr='\$CT_IP'
  uci set network.lan.netmask='255.255.255.255'
  uci set network.lan.gateway='\$DOCKER_GW'
  uci -q delete network.lan.dns || true
  uci add_list network.lan.dns='\$GW'
else
  uci set network.lan.proto='dhcp'
  for k in ipaddr netmask gateway dns; do uci -q delete network.lan.\$k || true; done
fi
uci commit network

# Stop netifd and OpenWrt firewall: netifd would overwrite eth0, and the
# default legacy iptables rules drop inbound packets from the LAN side-router IP.
/etc/init.d/network disable >/dev/null 2>&1 || true
/etc/init.d/network stop >/dev/null 2>&1 || true
/etc/init.d/firewall disable >/dev/null 2>&1 || true
/etc/init.d/firewall stop >/dev/null 2>&1 || true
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
grep -q '/etc/init.d/firewall stop' /etc/rc.local || sed -i '/^exit 0/i /etc/init.d/firewall stop >/dev/null 2>&1' /etc/rc.local
grep -q 'container-init-ip.sh' /etc/rc.local || sed -i '/^exit 0/i sh /root/container-init-ip.sh >/dev/null 2>&1' /etc/rc.local
echo '=== CONTAINER IP ==='
ip -4 addr show dev eth0 | grep 'inet ' || true
ip route show | head -5
INTEOF
chmod 644 "$BASE/container-init.sh"
# Container IP script: Docker subnet address for host<->container plus a /32
# LAN-side address for proxy_arp, with default route via the Docker gateway and
# explicit src so return packets always carry the side-router LAN IP (no NAT).
cat > "$DATA_DIR/root/container-init-ip.sh" <<IPEOF
#!/bin/sh
IP_MODE='$IP_MODE'
CT_IP='$CT_IP'
DOCKER_IP='$DOCKER_IP'
DOCKER_GW='$DOCKER_GW'
ip link set eth0 up >/dev/null 2>&1
ip -4 addr flush dev eth0 >/dev/null 2>&1
ip addr add "\$DOCKER_IP/24" dev eth0 >/dev/null 2>&1
if [ "\$IP_MODE" = "static" ]; then
  ip addr add "\$CT_IP/32" dev eth0 >/dev/null 2>&1
  ip route replace default via "\$DOCKER_GW" dev eth0 src "\$CT_IP" >/dev/null 2>&1
  echo "\$CT_IP" > /root/ct-ip
else
  cat > /root/udhcpc-proxy.sh <<'UEOF'
#!/bin/sh
case "\$1" in
  bound|renew)
    ip -4 addr flush dev eth0 >/dev/null 2>&1
    ip addr add "$DOCKER_IP/24" dev eth0 >/dev/null 2>&1
    ip addr add "\$ip/32" dev eth0 >/dev/null 2>&1
    ip route replace default via "$DOCKER_GW" dev eth0 src "\$ip" >/dev/null 2>&1
    echo "\$ip" > /root/ct-ip
    ;;
esac
UEOF
  chmod 755 /root/udhcpc-proxy.sh
  udhcpc -i eth0 -n -q -t 6 -s /root/udhcpc-proxy.sh >/dev/null 2>&1 || true
fi
IPEOF
chmod 755 "$DATA_DIR/root/container-init-ip.sh"
"$DOCKER" cp "$BASE/container-init.sh" "$CT:/root/container-init.sh" >> "$LOG" 2>&1 || fail "docker cp init"
"$DOCKER" exec "$CT" sh /root/container-init.sh >> "$LOG" 2>&1 || fail "container init"

# 6) Register the container's actual LAN IP route for proxy_arp on the host.
CT_ACTUAL=$("$DOCKER" exec "$CT" cat /root/ct-ip 2>/dev/null | tr -d ' \r\n')
[ -n "$CT_ACTUAL" ] || CT_ACTUAL="$CT_IP"
ip route replace "$CT_ACTUAL/32" dev "$BR" src "$HOST_SRC" >/dev/null 2>&1 || fail "host route to $CT_ACTUAL"
echo "$CT_ACTUAL" > "$STATE/ct-ip"
log "proxy_arp target=$CT_ACTUAL dev=$BR"

# 7) Verify container IP, DHCP server off, and end-to-end connectivity
i=0
while [ "$i" -lt 12 ]; do
  "$DOCKER" exec "$CT" ip -4 addr show dev eth0 2>/dev/null | grep -q "$CT_ACTUAL/32" && break
  i=$((i + 1))
  sleep 1
done
"$DOCKER" exec "$CT" ip -4 addr show dev eth0 2>/dev/null | grep -q "$CT_ACTUAL/32" || fail "container LAN IP not applied"
if "$DOCKER" exec "$CT" sh -c "netstat -lun 2>/dev/null | grep -qE ':67 |:547 '" 2>/dev/null; then
  fail "DHCP server detected inside container"
fi
ping_ok() {
  sleep 2
  k=0
  while [ "$k" -lt 6 ]; do
    "$@" >/dev/null 2>&1 && return 0
    k=$((k + 1))
    sleep 2
  done
  return 1
}
ping_ok "$DOCKER" exec "$CT" ping -c 1 -W 2 "$GW" || fail "container -> gateway"
ping_ok "$DOCKER" exec "$CT" ping -c 1 -W 2 223.5.5.5 || fail "container -> public"
ping_ok ping -c 1 -W 2 "$CT_ACTUAL" || fail "host -> container LAN IP"
ping -c 1 -W 2 "$GW" >/dev/null 2>&1 || fail "host gateway final"
ping -c 1 -W 2 223.5.5.5 >/dev/null 2>&1 || fail "host public final"
CUR_SHA=$(sha256sum /etc/dhcpcd.conf | awk '{print $1}')
OLD_SHA=$(awk '{print $1}' "$PRE/dhcpcd.conf.sha256")
[ "$CUR_SHA" = "$OLD_SHA" ] || fail "dhcpcd.conf changed"

# 8) Success: switch guard mode, cancel watchdog
rm -f "$STATE/applying"
echo bridge > "$STATE/mode"
echo 0 > "$STATE/fail_count"
systemctl start shadowrt-guard.service >/dev/null 2>&1
log "=== APPLY SUCCESS mode=$IP_MODE proxy_arp target=$CT_ACTUAL ==="
echo "CONTAINER_IP=$CT_ACTUAL"
exit 0
