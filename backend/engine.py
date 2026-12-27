"""ShadoWRT 旁路由插件后端核心（GPL-3.0-or-later）。

所有宿主机网络变更都由 /data/backup/plugins/shadowrt/ 下的纯 POSIX sh 脚本
在设备本地原子执行；本模块只做配置校验、镜像准备、任务编排、状态汇总与审计。
铁律：绝不修改 /etc/dhcpcd.conf，绝不重启 dhcpcd，绝不使用 denyinterfaces。
"""
from __future__ import annotations

import ipaddress
import json
import os
import random
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

VERSION = '1.0.3'
BASE = Path('/data/backup/plugins/shadowrt')
STATE = BASE / 'state'
PRE = BASE / 'pre'
LOGS = BASE / 'logs'
DOCKER = Path('/data/docker/docker')
SCRIPT_DIR = Path(__file__).resolve().parent / 'scripts'
CONFIG_DIR = Path(__file__).resolve().parent / 'config'
SYSTEMD_DIR = Path('/etc/systemd/system')
DROPIN_DIR = SYSTEMD_DIR / 'minas.boot_check.service.d'

USER_RE = re.compile(r'^u\d+$')
NIC = 'enu1u3'
BR = 'br-shadow'
CT = 'shadowrt1'
NET = 'shadow-lan'
HOST_IP_DEFAULT = '10.20.3.10/22'
HOST_SRC_DEFAULT = '10.20.3.10'
GW_DEFAULT = '10.20.0.1'
CT_IP_DEFAULT = '10.20.3.11'
NETMASK = '255.255.252.0'
METRIC = 1004
IMG_OFFICIAL = 'istoreos-official:arm64'
IMG_PUBLIC = 'istoreos-public:arm64'
PUBLIC_SOURCE = 'wukongdaily/openwrt-istoreos:arm64-latest'
FIRMWARE_VERSIONS = (
    '25.12.6-2026110611',
    '24.10.8-2026073111',
)
FIRMWARE_HOSTS = (
    'https://fw.d4ctech.com',
    'https://fw.koolcenter.com',
    'https://downloads.istoreos.com',
)
DOCKER_MIRRORS = (
    'docker.1panel.live',
    'docker.1ms.run',
    'docker.xuanyuan.me',
    'hub.rat.dev',
    'docker.m.daocloud.io',
)
FORBIDDEN_KEYS = frozenset({
    'dhcp_server', 'dhcpServer', 'dhcp_service', 'dhcpService',
    'enable_dhcp', 'enableDhcp', 'dnsmasq', 'odhcpd',
})
ALLOWED_CONFIG_KEYS = frozenset({
    'ipMode', 'ip', 'gateway', 'dns', 'imageMode', 'password',
})
DEFAULTS = {
    'ipMode': 'static',
    'ip': CT_IP_DEFAULT,
    'gateway': GW_DEFAULT,
    'dns': GW_DEFAULT,
    'imageMode': 'official',
}

_lock = threading.RLock()
_progress = {'busy': False, 'task': '', 'message': '', 'percent': 0, 'startedAt': 0}


def log(message: str):
    try:
        LOGS.mkdir(parents=True, exist_ok=True)
        with (LOGS / 'engine.log').open('a', encoding='utf-8') as fp:
            fp.write('%s %s\n' % (time.strftime('%F %T'), message))
    except OSError:
        pass


def audit(owner: str, action: str, detail: str, result: str = '成功'):
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        entry = {'time': time.strftime('%F %T'), 'user': owner,
                 'action': action, 'detail': detail, 'result': result}
        with (STATE / 'audit.log').open('a', encoding='utf-8') as fp:
            fp.write(json.dumps(entry, ensure_ascii=False) + '\n')
    except OSError:
        pass


def set_progress(task: str, message: str, busy: bool = True, percent=None):
    if percent is None:
        percent = 0 if not busy else _progress.get('percent', 0)
    _progress.update({'busy': busy, 'task': task, 'message': message,
                      'percent': max(0, min(100, int(percent))),
                      'startedAt': int(time.time())})
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        (STATE / 'progress.json').write_text(
            json.dumps(_progress, ensure_ascii=False), encoding='utf-8')
    except OSError:
        pass


def get_progress() -> dict:
    try:
        raw = (STATE / 'progress.json').read_text(encoding='utf-8')
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return dict(_progress)


def run(cmd, timeout=60, capture=True):
    """执行本地命令，返回 (returncode, stdout, stderr)。"""
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          timeout=timeout, check=False)
    out = proc.stdout.decode('utf-8', 'replace')
    err = proc.stderr.decode('utf-8', 'replace')
    if proc.returncode != 0:
        log('cmd failed (%d): %s | %s' % (proc.returncode, ' '.join(map(str, cmd)), err.strip()[:300]))
    return proc.returncode, out, err


def read_state_file(name: str, default: str = '') -> str:
    try:
        return (STATE / name).read_text(encoding='utf-8', errors='replace').strip()
    except OSError:
        return default


def read_config() -> dict:
    try:
        raw = json.loads((STATE / 'config.json').read_text(encoding='utf-8'))
        if isinstance(raw, dict):
            return {**DEFAULTS, **{k: v for k, v in raw.items() if k in DEFAULTS}}
    except (OSError, ValueError):
        pass
    return dict(DEFAULTS)


def write_config(config: dict):
    STATE.mkdir(parents=True, exist_ok=True)
    (STATE / 'config.json').write_text(
        json.dumps(config, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')


def baseline_values() -> dict:
    """从安装前快照读取宿主基线，避免硬编码地址。"""
    vals = {'NIC': NIC, 'BR': BR, 'CT': CT, 'NET': NET,
            'HOST_IP': HOST_IP_DEFAULT, 'HOST_SRC': HOST_SRC_DEFAULT,
            'GW': GW_DEFAULT, 'METRIC': str(METRIC)}
    try:
        for line in (PRE / 'baseline.txt').read_text(encoding='utf-8').splitlines():
            if '=' in line:
                k, v = line.split('=', 1)
                if k in vals:
                    vals[k] = v.strip()
    except OSError:
        pass
    return vals


def take_baseline():
    """仅在首次安装时拍摄全量基线快照，绝不在升级时覆盖。"""
    if (PRE / 'baseline.txt').is_file():
        return
    PRE.mkdir(parents=True, exist_ok=True)
    vals = baseline_values()
    (PRE / 'baseline.txt').write_text(
        ''.join('%s=%s\n' % (k, v) for k, v in vals.items()), encoding='utf-8')
    snapshots = {
        'ip-4-addr.txt': ['ip', '-4', 'addr', 'show'],
        'ip-route.txt': ['ip', 'route', 'show'],
        'iptables.txt': ['iptables', '-S'],
        'iptables-nat.txt': ['iptables', '-t', 'nat', '-S'],
        'docker-networks.txt': [str(DOCKER), 'network', 'ls'],
        'docker-containers.txt': [str(DOCKER), 'ps', '-a'],
        'systemd-units.txt': ['systemctl', 'list-unit-files', '--type=service', '--no-pager'],
        'sysctl.txt': ['sysctl', 'net.ipv4.ip_forward',
                       'net.ipv4.conf.all.proxy_arp',
                       'net.ipv4.conf.%s.proxy_arp' % vals['NIC']],
    }
    for name, cmd in snapshots.items():
        _, out, _ = run(cmd)
        (PRE / name).write_text(out, encoding='utf-8')
    _, out, _ = run(['sha256sum', '/etc/dhcpcd.conf'])
    (PRE / 'dhcpcd.conf.sha256').write_text(out, encoding='utf-8')
    log('baseline snapshot saved')


def sync_scripts():
    """把随包脚本与 systemd 单元同步到持久目录，绝不覆盖 pre/ 与 state/。"""
    for sub in ('pre', 'state', 'logs'):
        (BASE / sub).mkdir(parents=True, exist_ok=True)
    for name in ('rollback.sh', 'guard.sh', 'boot.sh', 'apply.sh'):
        src = SCRIPT_DIR / name
        dst = BASE / name
        if src.is_file():
            shutil.copyfile(src, dst)
            dst.chmod(0o755)
    for name in ('shadowrt-guard.service', 'shadowrt-boot.service'):
        src = CONFIG_DIR / name
        dst = SYSTEMD_DIR / name
        if src.is_file():
            shutil.copyfile(src, dst)
            dst.chmod(0o644)
    dropin = CONFIG_DIR / '90-shadowrt-guard.conf'
    if dropin.is_file():
        DROPIN_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(dropin, DROPIN_DIR / '90-shadowrt-guard.conf')
        (DROPIN_DIR / '90-shadowrt-guard.conf').chmod(0o644)
    take_baseline()


def ensure_dirs():
    with _lock:
        sync_scripts()
        # A killed WSGI worker may leave a stale busy flag in progress.json.
        try:
            p = json.loads((STATE / 'progress.json').read_text(encoding='utf-8'))
            if p.get('busy') and int(time.time()) - int(p.get('startedAt', 0)) > 180:
                set_progress('', '上次任务已中断，已恢复可用状态', busy=False)
                log('cleared stale busy progress')
        except (OSError, ValueError):
            pass
        run(['systemctl', 'daemon-reload'])
        run(['systemctl', 'enable', 'shadowrt-guard.service', 'shadowrt-boot.service'])
        if read_state_file('enabled', '0') == '1':
            # 开机后由 boot.sh 负责重建；此处仅确保守护在线
            pass
        run(['systemctl', 'start', 'shadowrt-guard.service'])


def validate_config(data: dict) -> dict:
    if not isinstance(data, dict):
        raise ValueError('无效请求')
    bad = sorted(set(data) & FORBIDDEN_KEYS)
    if bad:
        raise ValueError('DHCP 服务器开关不受支持，分身不会下发地址：' + ', '.join(bad))
    unknown = sorted(set(data) - ALLOWED_CONFIG_KEYS)
    if unknown:
        raise ValueError('存在不支持的配置项：' + ', '.join(unknown))
    cfg = read_config()
    vals = baseline_values()
    host_src = vals['HOST_SRC']
    host_ip = vals['HOST_IP'].split('/')[0]

    ip_mode = data.get('ipMode', cfg['ipMode'])
    if ip_mode not in ('static', 'dhcp'):
        raise ValueError('IP 协议仅支持静态地址或从路由器获取 DHCP')
    image_mode = data.get('imageMode', cfg['imageMode'])
    if image_mode not in ('official', 'public'):
        raise ValueError('镜像来源仅支持官方原版或公开镜像')

    ip_text = str(data.get('ip', cfg['ip'])).strip()
    gw_text = str(data.get('gateway', cfg['gateway'])).strip()
    dns_text = str(data.get('dns', cfg['dns'])).strip()
    try:
        ip = ipaddress.IPv4Address(ip_text)
        gw = ipaddress.IPv4Address(gw_text)
        dns = ipaddress.IPv4Address(dns_text)
        subnet = ipaddress.IPv4Network('%s/22' % host_src, strict=False)
    except ipaddress.AddressValueError:
        raise ValueError('IP 地址或网关格式不正确')
    if ip not in subnet or gw not in subnet or dns not in subnet:
        raise ValueError('请填写与 NAS 同一网段（%s）的地址' % subnet)
    if str(ip) == host_src or str(ip) == host_ip:
        raise ValueError('分身 IP 不能与 NAS 自身地址相同')
    if str(ip) == str(gw):
        raise ValueError('分身 IP 不能与网关地址相同')

    password = data.get('password')
    if password is not None:
        if not isinstance(password, str) or len(password) < 8 or len(password) > 64:
            raise ValueError('分身后台密码长度需为 8–64 位')
        if any(c in password for c in ('\n', '\r', "'", '\\', '$')):
            raise ValueError('分身后台密码包含不支持的字符')

    cfg.update({'ipMode': ip_mode, 'ip': str(ip), 'gateway': str(gw),
                'dns': str(dns), 'imageMode': image_mode})
    return cfg


def set_root_password(password: str):
    salt = ''.join(random.choices(
        'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789', k=8))
    rc, out, err = run(['openssl', 'passwd', '-6', '-salt', salt, password])
    if rc != 0 or not out.strip().startswith('$6$'):
        raise ValueError('生成密码哈希失败')
    STATE.mkdir(parents=True, exist_ok=True)
    target = STATE / 'root_hash'
    target.write_text(out.strip() + '\n', encoding='utf-8')
    target.chmod(0o600)


def write_config_env(cfg: dict, image: str):
    ip_mode = cfg['ipMode']
    STATE.mkdir(parents=True, exist_ok=True)
    lines = [
        'IP_MODE=%s' % ip_mode,
        'CT_IP=%s' % cfg['ip'],
        'GW=%s' % cfg['gateway'],
        'IMG=%s' % image,
    ]
    (STATE / 'config.env').write_text('\n'.join(lines) + '\n', encoding='utf-8')


def image_exists(name: str) -> bool:
    rc, _, _ = run([str(DOCKER), 'image', 'inspect', name], timeout=20)
    return rc == 0


def _pull_with_progress(ref: str) -> bool:
    proc = subprocess.Popen([str(DOCKER), 'pull', ref],
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    last = 0
    for raw in proc.stdout:
        try:
            obj = json.loads(raw.decode('utf-8', 'replace').strip())
        except ValueError:
            continue
        detail = obj.get('progressDetail') or {}
        cur, tot = detail.get('current'), detail.get('total')
        if isinstance(cur, int) and isinstance(tot, int) and tot > 0:
            pct = min(88, int(cur * 88 / tot))
            if pct > last:
                last = pct
                set_progress('prepare_image',
                             '正在拉取 %s：%s' % (ref.split('/')[0], obj.get('status', '下载中')),
                             percent=pct)
    proc.wait(timeout=600)
    return proc.returncode == 0


def _download_with_progress(url: str, dest: Path) -> bool:
    _, head, _ = run(['curl', '-k', '-sIL', '--max-time', '20', url], timeout=30)
    expected = 0
    for line in reversed(head.splitlines()):
        if line.lower().startswith('content-length:'):
            try:
                expected = int(line.split(':', 1)[1].strip())
                break
            except ValueError:
                pass
    if not expected:
        expected = 180 * 1024 * 1024
    proc = subprocess.Popen(
        ['curl', '-k', '-fL', '--connect-timeout', '15', '--max-time', '900', url],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    got = 0
    last = 0
    with dest.open('wb') as fp:
        while True:
            chunk = proc.stdout.read(262144)
            if not chunk:
                break
            fp.write(chunk)
            got += len(chunk)
            pct = min(65, int(got * 65 / expected))
            if pct > last:
                last = pct
                set_progress('prepare_image', '正在下载官方原版固件…', percent=pct)
    _, err = proc.communicate(timeout=30)
    return proc.returncode == 0 and dest.is_file() and dest.stat().st_size > 50 * 1024 * 1024


def pull_public_image() -> str:
    """按国内镜像加速器顺序尝试，最后回退直连。"""
    if image_exists(IMG_PUBLIC):
        set_progress('prepare_image', '公开镜像已就绪', percent=100)
        return IMG_PUBLIC
    candidates = [m + '/' + PUBLIC_SOURCE for m in DOCKER_MIRRORS] + [PUBLIC_SOURCE]
    errors = []
    for ref in candidates:
        set_progress('prepare_image', '正在尝试拉取镜像：' + ref.split('/')[0], percent=2)
        if _pull_with_progress(ref):
            set_progress('prepare_image', '正在整理镜像标签…', percent=95)
            rc2, _, _ = run([str(DOCKER), 'tag', ref, IMG_PUBLIC], timeout=30)
            if rc2 == 0:
                set_progress('prepare_image', '公开镜像已就绪', percent=100)
                return IMG_PUBLIC
        errors.append(ref.split('/')[0])
    raise RuntimeError('镜像拉取失败，已尝试全部加速器与直连：' + ', '.join(errors))


def prepare_official_image() -> str:
    """优先复用本机官方原版镜像，否则按官方源多源重试提取 rootfs 并导入。"""
    if image_exists(IMG_OFFICIAL):
        set_progress('prepare_image', '官方原版镜像已就绪', percent=100)
        return IMG_OFFICIAL
    tmp = BASE / 'tmp'
    tmp.mkdir(parents=True, exist_ok=True)
    mount_dir = tmp / 'rootfs'
    mount_dir.mkdir(exist_ok=True)
    filename = 'istoreos-%s-armsr-squashfs-combined-efi.img.gz' % FIRMWARE_VERSIONS[0]
    urls = ['%s/iStoreOS/%s/armsr/%s' % (host, FIRMWARE_VERSIONS[0], filename)
            for host in FIRMWARE_HOSTS]
    img = tmp / filename
    ok = False
    for url in urls:
        set_progress('prepare_image', '正在从官方源获取固件：' + url.split('/')[2], percent=2)
        if _download_with_progress(url, img):
            ok = True
            break
    if not ok:
        raise RuntimeError('官方原版镜像获取失败；可通过 SSH 导入后重试，或改用公开镜像模式')
    try:
        set_progress('prepare_image', '正在解压官方固件…', percent=68)
        raw = tmp / 'firmware.img'
        with raw.open('wb') as out:
            proc = subprocess.Popen(['gzip', '-dc', str(img)], stdout=out,
                                    stderr=subprocess.PIPE)
            _, err = proc.communicate(timeout=300)
            if proc.returncode != 0:
                raise RuntimeError('解压固件失败：' + err.decode('utf-8', 'replace')[-200:])
        loop = ''
        try:
            rc, loop, _ = run(['losetup', '-o', '134479872', '--sizelimit', '268435456',
                               '--show', '-f', str(raw)], timeout=60)
            if rc != 0 or not loop.strip():
                raise RuntimeError('挂载固件分区失败')
            loop = loop.strip()
            rc, _, err = run(['mount', '-t', 'squashfs', loop, str(mount_dir)], timeout=60)
            if rc != 0:
                raise RuntimeError('读取 squashfs 分区失败：' + err.strip()[-200:])
            if not (mount_dir / 'etc' / 'openwrt_release').is_file():
                raise RuntimeError('固件分区内容校验失败')
            set_progress('prepare_image', '正在打包分身系统…', percent=78)
            tarball = tmp / 'official-rootfs.tar.gz'
            rc, _, err = run(['tar', '-czf', str(tarball), '-C', str(mount_dir), '.'], timeout=600)
            if rc != 0:
                raise RuntimeError('打包 rootfs 失败：' + err.strip()[-200:])
            set_progress('prepare_image', '正在导入官方原版镜像（约需 1–2 分钟）', percent=88)
            rc, _, err = run([str(DOCKER), 'import', str(tarball), IMG_OFFICIAL], timeout=900)
            if rc != 0:
                raise RuntimeError('导入镜像失败：' + err.strip()[-200:])
            set_progress('prepare_image', '官方原版镜像已就绪', percent=100)
        finally:
            run(['umount', str(mount_dir)], timeout=30)
            if loop:
                run(['losetup', '-d', loop], timeout=30)
    finally:
        for p in (img, tmp / 'firmware.img', tmp / 'official-rootfs.tar.gz'):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
    return IMG_OFFICIAL


def prepare_image(cfg: dict) -> str:
    if cfg['imageMode'] == 'public':
        return pull_public_image()
    return prepare_official_image()


def image_details() -> dict:
    out = {}
    for key, name in (('official', IMG_OFFICIAL), ('public', IMG_PUBLIC)):
        rc, text, _ = run([str(DOCKER), 'image', 'inspect',
                           '--format', '{{.Size}}|{{.Created}}', name], timeout=20)
        if rc == 0 and '|' in text:
            size_s, created = text.strip().split('|', 1)
            try:
                size_mb = round(int(size_s) / 1048576.0, 1)
            except ValueError:
                size_mb = 0
            out[key] = {'ready': True, 'name': name, 'sizeMB': size_mb,
                        'created': created[:19]}
        else:
            out[key] = {'ready': False, 'name': name, 'sizeMB': 0, 'created': ''}
    return out


def delete_image(image_mode: str, owner: str) -> dict:
    if image_mode not in ('official', 'public'):
        raise ValueError('未知的镜像类型')
    name = IMG_PUBLIC if image_mode == 'public' else IMG_OFFICIAL
    rc, running_img, _ = run([str(DOCKER), 'inspect', '-f', '{{.Config.Image}}', CT], timeout=15)
    if rc == 0 and running_img.strip() == name:
        raise ValueError('分身正在使用此镜像，请先停止或切换镜像来源')
    if not image_exists(name):
        return {'ok': True, 'message': '该镜像本来就不在本地，无需删除'}
    rc, _, err = run([str(DOCKER), 'rmi', name], timeout=180)
    if rc != 0:
        raise ValueError('删除镜像失败：' + err.strip()[-200:])
    audit(owner, '删除镜像', name)
    return {'ok': True, 'message': '已删除镜像：' + name}


def install_bridge(cfg: dict, owner: str):
    """在设备本地原子执行桥接与容器部署；失败自动回滚。"""
    with _lock:
        try:
            set_progress('install', '正在准备分身镜像…')
            image = prepare_image(cfg)
            write_config_env(cfg, image)
            if not (STATE / 'root_hash').is_file():
                raise ValueError('尚未设置分身后台密码，请先在「安装」页填写并保存')
            (STATE / 'enabled').write_text('1\n', encoding='utf-8')
            (STATE / 'cooldown').unlink(missing_ok=True)
            set_progress('install', '正在应用桥接并启动分身（约需 30–60 秒）…')
            rc, out, err = run(['/bin/sh', str(BASE / 'apply.sh'), cfg['ipMode']], timeout=180)
            if rc != 0:
                detail = (BASE / 'logs' / 'apply.log').read_text(
                    encoding='utf-8', errors='replace').splitlines()[-8:]
                raise RuntimeError('桥接部署失败并已自动回滚：' + ' | '.join(detail))
            audit(owner, '安装分身',
                  '模式=%s 镜像=%s 地址=%s' % (cfg['ipMode'], image, cfg['ip']))
            set_progress('', '安装完成', busy=False)
        except Exception as exc:
            log('install failed: %s' % exc)
            audit(owner, '安装分身', str(exc)[:300], '失败')
            set_progress('', str(exc)[:200], busy=False)


def rollback_host(owner: str, action: str = '恢复宿主网络', keep_enabled: bool = False):
    """一键恢复宿主网络，并对照安装前快照做全量校验。"""
    with _lock:
        try:
            set_progress(action, '正在还原宿主网络并校验基线…')
            run(['systemctl', 'stop', 'shadowrt-guard.service'], timeout=30)
            (STATE / 'applying').touch()
            rc, out, err = run(['/bin/sh', str(BASE / 'rollback.sh')], timeout=120)
            if not keep_enabled:
                (STATE / 'enabled').write_text('0\n', encoding='utf-8')
            (STATE / 'mode').write_text('baseline\n', encoding='utf-8')
            (STATE / 'fail_count').write_text('0\n', encoding='utf-8')
            (STATE / 'cooldown').write_text(str(int(time.time())) + '\n', encoding='utf-8')
            (STATE / 'applying').unlink(missing_ok=True)
            run(['systemctl', 'start', 'shadowrt-guard.service'], timeout=30)

            # 让 dhcpcd 续租与守护纠正完成，避免瞬时快照抖动
            time.sleep(2)
            checks = {
                'ip': (['ip', '-4', 'addr', 'show'], 'ip-4-addr.txt'),
                'route': (['ip', 'route', 'show'], 'ip-route.txt'),
                'iptables': (['iptables', '-S'], 'iptables.txt'),
                'iptables-nat': (['iptables', '-t', 'nat', '-S'], 'iptables-nat.txt'),
                'dhcpcd': (['sha256sum', '/etc/dhcpcd.conf'], 'dhcpcd.conf.sha256'),
                'containers': ([str(DOCKER), 'ps', '-a'], 'docker-containers.txt'),
            }
            def normalize(key, text):
                lines = text.splitlines()
                if key == 'ip':
                    # 忽略 valid_lft / dynamic / noprefixroute 等租约标志，只比对接口与实际地址
                    out = []
                    iface = ''
                    for line in lines:
                        head = re.match(r'^\d+:\s+([^:@\s]+)[:@]', line)
                        if head:
                            iface = head.group(1)
                        m = re.search(r'\binet\s+(\d+\.\d+\.\d+\.\d+/\d+)\b', line)
                        if m and iface:
                            out.append(iface + ' ' + m.group(1))
                    return '\n'.join(sorted(out))
                if key == 'containers':
                    # 基线为 docker ps -a 表格，只提取容器名与镜像，忽略相对时间
                    out = []
                    for line in lines[1:]:
                        cols = line.split()
                        if len(cols) >= 2:
                            out.append(cols[-1] + ' ' + cols[1])
                    return '\n'.join(sorted(out))
                return '\n'.join(lines)

            def check_baseline():
                bad = []
                for key, (cmd, pre_name) in checks.items():
                    pre_file = PRE / pre_name
                    if not pre_file.is_file():
                        continue
                    _, now, _ = run(cmd)
                    if normalize(key, now) != normalize(
                            key, pre_file.read_text(encoding='utf-8', errors='replace')):
                        bad.append(key)
                return bad

            mismatch = check_baseline()
            if rc != 0 or mismatch:
                log('baseline diff detected (%s), retrying rollback once' %
                    (','.join(mismatch) or 'rc=%d' % rc))
                time.sleep(2)
                rc, _, _ = run(['/bin/sh', str(BASE / 'rollback.sh')], timeout=120)
                time.sleep(2)
                (STATE / 'cooldown').write_text(str(int(time.time())) + '\n', encoding='utf-8')
                mismatch = check_baseline()
            ok = rc == 0 and not mismatch
            audit(owner, action, '基线比对=%s rc=%d' % ('完全一致' if ok else ','.join(mismatch), rc),
                  '成功' if ok else '存在差异')
            set_progress('', '宿主网络已还原' if ok else '已还原，但存在基线差异：' + ','.join(mismatch),
                         busy=False)
            return ok
        except Exception as exc:
            log('rollback failed: %s' % exc)
            audit(owner, action, str(exc)[:300], '失败')
            set_progress('', str(exc)[:200], busy=False)
            return False


def container_ip() -> str:
    rc, out, _ = run([str(DOCKER), 'exec', CT, 'ip', '-4', 'addr', 'show', 'dev', 'eth0'], timeout=20)
    if rc != 0:
        return ''
    m = re.search(r'inet\s+(\d+\.\d+\.\d+\.\d+/\d+)', out)
    return m.group(1) if m else ''


def container_mac() -> str:
    rc, out, _ = run([str(DOCKER), 'exec', CT, 'cat', '/sys/class/net/eth0/address'], timeout=20)
    return out.strip() if rc == 0 else ''


def dhcp_server_detected() -> bool:
    rc, out, _ = run(['ss', '-lun'], timeout=20)
    if rc == 0 and re.search(r':67\s|:547\s', out):
        return True
    rc, _, _ = run([str(DOCKER), 'inspect', '-f', '{{.State.Running}}', CT], timeout=15)
    if rc != 0:
        return False
    rc, _, _ = run([str(DOCKER), 'exec', CT, 'sh', '-c',
                    "netstat -lun 2>/dev/null | grep -qE ':67[[:space:]]|:547[[:space:]]'"],
                   timeout=20)
    return rc == 0


def luci_reachable(ip_text: str) -> bool:
    if not ip_text:
        return False
    rc, _, _ = run(['curl', '-k', '-s', '-o', '/dev/null', '--max-time', '3',
                    'http://%s/' % ip_text], timeout=10)
    return rc == 0


def status() -> dict:
    vals = baseline_values()
    mode = read_state_file('mode', 'baseline')
    enabled = read_state_file('enabled', '0') == '1'
    rc, out, _ = run(['systemctl', 'is-active', 'shadowrt-guard.service'], timeout=15)
    guard = out.strip() if rc == 0 else 'inactive'
    rc, _, _ = run([str(DOCKER), 'inspect', '-f', '{{.State.Running}}', CT], timeout=15)
    running = rc == 0
    _, routes, _ = run(['ip', 'route', 'show'], timeout=15)
    _, addrs, _ = run(['ip', '-4', 'addr', 'show'], timeout=15)
    host_ok = vals['HOST_IP'] in addrs and any(
        line.startswith('default via %s dev ' % vals['GW']) for line in routes.splitlines())
    c_ip = container_ip() if running else ''
    c_ipv4 = c_ip.split('/')[0]
    sha_text = ''
    try:
        sha_text = (PRE / 'dhcpcd.conf.sha256').read_text(encoding='utf-8').split()[0]
    except (OSError, IndexError):
        pass
    return {
        'ok': True,
        'version': VERSION,
        'installed': mode == 'bridge' and running,
        'running': running,
        'enabled': enabled,
        'mode': mode,
        'guard': guard,
        'busy': get_progress().get('busy', False),
        'progress': get_progress(),
        'host': {
            'ip': vals['HOST_IP'],
            'gateway': vals['GW'],
            'bridge': vals['BR'],
            'healthy': host_ok,
            'dhcpcdSha256': sha_text,
        },
        'container': {
            'name': CT,
            'ip': c_ip,
            'mac': container_mac() if running else '',
            'luciUrl': ('http://%s/' % c_ipv4) if c_ipv4 else '',
            'luciReachable': luci_reachable(c_ipv4),
        },
        'dhcpServer': dhcp_server_detected(),
        'image': {
            'official': image_exists(IMG_OFFICIAL),
            'public': image_exists(IMG_PUBLIC),
        },
        'images': image_details(),
    }


def capabilities() -> dict:
    vals = baseline_values()
    rc, out, _ = run(['uname', '-r'], timeout=15)
    _, cfg, _ = run(['zcat', '/proc/config.gz'], timeout=15)
    return {
        'ok': True,
        'docker': DOCKER.is_file() and os.access(DOCKER, os.X_OK),
        'kernel': out.strip(),
        'bridge': 'CONFIG_BRIDGE=' in cfg,
        'squashfs': 'squashfs' in Path('/proc/filesystems').read_text(encoding='utf-8', errors='replace'),
        'baseline': (PRE / 'baseline.txt').is_file(),
        'nic': vals['NIC'],
        'hostIp': vals['HOST_IP'],
        'defaults': DEFAULTS,
        'mirrors': list(DOCKER_MIRRORS),
        'imageMode': read_config()['imageMode'],
    }


def audit_entries() -> list:
    path = STATE / 'audit.log'
    items = []
    if path.is_file() and not path.is_symlink():
        for line in path.read_text(encoding='utf-8', errors='replace').splitlines()[-100:]:
            try:
                items.append(json.loads(line))
            except ValueError:
                continue
    return list(reversed(items))
