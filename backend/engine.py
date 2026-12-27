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

VERSION = '1.0.6'
BASE = Path('/data/backup/plugins/shadowrt')
STATE = BASE / 'state'
PRE = BASE / 'pre'
LOGS = BASE / 'logs'
DOCKER = Path('/data/docker/docker')
SCRIPT_DIR = Path(__file__).resolve().parent / 'scripts'
CONFIG_DIR = Path(__file__).resolve().parent / 'config'
SYSTEMD_DIR = Path('/etc/systemd/system')
DROPIN_DIR = SYSTEMD_DIR / 'minas.boot_check.service.d'
DATA_ROOT = Path('/nas/pool0')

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
_ACTIVE_OWNER = os.environ.get('NAS_USER_ID') or ''


def set_owner(owner: str):
    global _ACTIVE_OWNER
    if USER_RE.fullmatch(owner or ''):
        _ACTIVE_OWNER = owner


def data_root(owner: str = '') -> Path | None:
    """机主机械硬盘上的 ShadoWRT 数据根目录；恢复出厂不清除。"""
    who = owner or _ACTIVE_OWNER
    if not USER_RE.fullmatch(who):
        return None
    return DATA_ROOT / who / 'plugin' / 'shadowrt'


def instance_dir(owner: str = '') -> Path:
    """当前实例的持久化目录（同时作为 instance.json 所在目录）。"""
    root = data_root(owner)
    if root is not None:
        return root / CT
    return BASE / 'instances' / CT


def image_backup_dir(owner: str = '') -> Path:
    root = data_root(owner)
    if root is not None:
        return root / 'images'
    return BASE / 'images'


def image_backup_path(image_mode: str, owner: str = '') -> Path:
    name = IMG_PUBLIC if image_mode == 'public' else IMG_OFFICIAL
    return image_backup_dir(owner) / (name.replace('/', '_').replace(':', '-') + '.tar')


def _read_config_env() -> dict:
    out = {}
    try:
        for line in (STATE / 'config.env').read_text(encoding='utf-8').splitlines():
            if '=' in line:
                k, v = line.split('=', 1)
                out[k.strip()] = v.strip()
    except OSError:
        pass
    return out


def scan_instances() -> list:
    """扫描机械硬盘上历史容器数据文件夹，纳入插件实例管理。"""
    out = []
    if not DATA_ROOT.is_dir():
        return out
    current = _read_config_env().get('DATA_DIR', '')
    for user_dir in sorted(DATA_ROOT.glob('u*')):
        if not user_dir.is_dir() or not USER_RE.fullmatch(user_dir.name):
            continue
        base = user_dir / 'plugin' / 'shadowrt'
        if not base.is_dir():
            continue
        for folder in sorted(base.iterdir()):
            if not folder.is_dir():
                continue
            manifest = folder / 'instance.json'
            if not manifest.is_file():
                continue
            try:
                data = json.loads(manifest.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict) or data.get('name') != CT:
                continue
            cfg = data.get('config') if isinstance(data.get('config'), dict) else {}
            has_backup = False
            for mode in ('official', 'public'):
                if image_backup_path(mode, user_dir.name).is_file():
                    has_backup = True
                    break
            out.append({
                'id': CT,
                'owner': user_dir.name,
                'dataDir': str(folder),
                'ip': cfg.get('ip', data.get('ip', '')),
                'ipMode': cfg.get('ipMode', data.get('ipMode', 'static')),
                'imageMode': cfg.get('imageMode', data.get('imageMode', 'official')),
                'updatedAt': data.get('updatedAt', ''),
                'hasConfig': (folder / 'etc-config' / 'network').is_file(),
                'hasRootHash': (folder / 'root_hash').is_file(),
                'hasImageBackup': has_backup,
                'current': str(folder) == current,
            })
    return out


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


def normalize_config(raw: dict) -> dict:
    """读回历史配置时自动收敛到静态地址模式（本机单网口不支持 DHCP 客户端）。"""
    cfg = {**DEFAULTS, **{k: v for k, v in raw.items() if k in DEFAULTS}}
    if cfg.get('ipMode') != 'static':
        cfg['ipMode'] = 'static'
    return cfg


def read_config() -> dict:
    try:
        raw = json.loads((STATE / 'config.json').read_text(encoding='utf-8'))
        if isinstance(raw, dict):
            return normalize_config(raw)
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


def write_config_env(cfg: dict, image: str, owner: str = ''):
    ip_mode = cfg['ipMode']
    STATE.mkdir(parents=True, exist_ok=True)
    lines = [
        'IP_MODE=%s' % ip_mode,
        'CT_IP=%s' % cfg['ip'],
        'GW=%s' % cfg['gateway'],
        'IMG=%s' % image,
        'DATA_DIR=%s' % instance_dir(owner),
    ]
    (STATE / 'config.env').write_text('\n'.join(lines) + '\n', encoding='utf-8')


def write_instance_manifest(cfg: dict, image: str, owner: str = ''):
    """把实例清单、配置与密码哈希同步写入机械盘，供恢复出厂后接管。"""
    folder = instance_dir(owner)
    (folder / 'etc-config').mkdir(parents=True, exist_ok=True)
    (folder / 'root').mkdir(parents=True, exist_ok=True)
    (folder / 'dropbear').mkdir(parents=True, exist_ok=True)
    image_backup_dir(owner).mkdir(parents=True, exist_ok=True)
    src_hash = STATE / 'root_hash'
    if src_hash.is_file():
        (folder / 'root_hash').write_bytes(src_hash.read_bytes())
        (folder / 'root_hash').chmod(0o600)
    manifest = {
        'name': CT,
        'dataDir': str(folder),
        'owner': owner or _ACTIVE_OWNER,
        'image': image,
        'config': cfg,
        'updatedAt': time.strftime('%F %T'),
        'version': VERSION,
    }
    (folder / 'instance.json').write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')


def restore_instance_state(owner: str = '') -> bool:
    """当 /data 状态被清空时，从机械盘历史实例自动恢复配置与密码。"""
    if (STATE / 'config.json').is_file():
        return False
    folder = instance_dir(owner)
    manifest = folder / 'instance.json'
    if not manifest.is_file():
        return False
    try:
        data = json.loads(manifest.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    raw = data.get('config') if isinstance(data.get('config'), dict) else {}
    cfg = normalize_config(raw)
    write_config(cfg)
    src_hash = folder / 'root_hash'
    if src_hash.is_file():
        STATE.mkdir(parents=True, exist_ok=True)
        (STATE / 'root_hash').write_bytes(src_hash.read_bytes())
        (STATE / 'root_hash').chmod(0o600)
    write_config_env(cfg, data.get('image', ''), owner)
    log('restored instance config from disk: %s' % folder)
    return True


def ensure_dirs():
    with _lock:
        sync_scripts()
        restore_instance_state()
        instance_dir().mkdir(parents=True, exist_ok=True)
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
    if ip_mode == 'dhcp':
        raise ValueError('本机单网口架构下分身无法直接从主路由获取 DHCP 地址，请固定使用静态地址（默认 10.20.3.11）')
    if ip_mode != 'static':
        raise ValueError('IP 协议仅支持静态地址')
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


def load_image_backup(image_mode: str, owner: str = '') -> bool:
    """从机械盘离线包恢复镜像，恢复出厂后无需重新联网下载。"""
    name = IMG_PUBLIC if image_mode == 'public' else IMG_OFFICIAL
    tar = image_backup_path(image_mode, owner)
    if not tar.is_file() or tar.stat().st_size < 50 * 1024 * 1024:
        return False
    set_progress('prepare_image', '正在从机械盘备份恢复镜像…', percent=5)
    rc, _, err = run([str(DOCKER), 'load', '-i', str(tar)], timeout=900)
    if rc != 0:
        log('image backup load failed: %s' % err.strip()[-200:])
        return False
    if image_exists(name):
        set_progress('prepare_image', '镜像已从机械盘备份恢复', percent=100)
        return True
    return False


def backup_image_to_disk(image_mode: str, owner: str = '') -> bool:
    """把本地镜像导出一份到机械盘，供恢复出厂后直接导入。"""
    name = IMG_PUBLIC if image_mode == 'public' else IMG_OFFICIAL
    if not image_exists(name):
        return False
    dest = image_backup_path(image_mode, owner)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix('.tar.tmp')
    try:
        rc, _, err = run([str(DOCKER), 'save', '-o', str(tmp), name], timeout=900)
        if rc != 0 or not tmp.is_file() or tmp.stat().st_size < 50 * 1024 * 1024:
            log('image backup save failed: %s' % err.strip()[-200:])
            return False
        tmp.replace(dest)
        log('image backup saved: %s (%d MB)' % (dest, dest.stat().st_size // 1048576))
        return True
    finally:
        tmp.unlink(missing_ok=True)


def backup_image_async(image_mode: str, owner: str = ''):
    def _job():
        try:
            backup_image_to_disk(image_mode, owner)
        except Exception as exc:
            log('image backup task failed: %s' % exc)
    threading.Thread(target=_job, daemon=True, name='shadowrt-image-backup').start()


def prepare_image(cfg: dict, owner: str = '') -> str:
    mode = cfg['imageMode']
    name = IMG_PUBLIC if mode == 'public' else IMG_OFFICIAL
    if image_exists(name):
        return name
    if load_image_backup(mode, owner):
        return name
    return pull_public_image() if mode == 'public' else prepare_official_image()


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
            backup = image_backup_path(key)
            backup_mb = round(backup.stat().st_size / 1048576.0, 1) if backup.is_file() else 0
            out[key] = {'ready': True, 'name': name, 'sizeMB': size_mb,
                        'created': created[:19], 'backupMB': backup_mb}
        else:
            backup = image_backup_path(key)
            backup_mb = round(backup.stat().st_size / 1048576.0, 1) if backup.is_file() else 0
            out[key] = {'ready': False, 'name': name, 'sizeMB': 0, 'created': '',
                        'backupMB': backup_mb}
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
            set_owner(owner)
            image = prepare_image(cfg, owner)
            write_config_env(cfg, image, owner)
            if not (STATE / 'root_hash').is_file():
                raise ValueError('尚未设置分身后台密码，请先在「安装」页填写并保存')
            write_instance_manifest(cfg, image, owner)
            (STATE / 'enabled').write_text('1\n', encoding='utf-8')
            (STATE / 'cooldown').unlink(missing_ok=True)
            set_progress('install', '正在配置分身网络并启动（约需 30–60 秒）…')
            rc, out, err = run(['/bin/sh', str(BASE / 'apply.sh'), cfg['ipMode']], timeout=180)
            if rc != 0:
                detail = (BASE / 'logs' / 'apply.log').read_text(
                    encoding='utf-8', errors='replace').splitlines()[-8:]
                raise RuntimeError('分身部署失败并已自动回滚：' + ' | '.join(detail))
            audit(owner, '安装分身',
                  '模式=%s 镜像=%s 地址=%s' % (cfg['ipMode'], image, cfg['ip']))
            set_progress('', '安装完成', busy=False)
            if not image_backup_path(cfg['imageMode'], owner).is_file():
                backup_image_async(cfg['imageMode'], owner)
        except Exception as exc:
            # 失败后必须关闭启用标记，否则 minas.boot_check 触发的 boot.sh 会反复重试桥接，
            # 造成宿主周期性断网。
            (STATE / 'enabled').write_text('0\n', encoding='utf-8')
            (STATE / 'mode').write_text('baseline\n', encoding='utf-8')
            log('install failed: %s' % exc)
            audit(owner, '安装分身', str(exc)[:300], '失败')
            set_progress('', str(exc)[:200], busy=False)


def rollback_host(owner: str, action: str = '恢复宿主网络', keep_enabled: bool = False,
                  cleanup: bool = False):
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
            }
            if not cleanup:
                # Cleanup intentionally deletes containers and Docker networks,
                # so comparing those against the pre-install snapshot would
                # always report a false mismatch.
                checks['containers'] = ([str(DOCKER), 'ps', '-a'], 'docker-containers.txt')
                checks['iptables-nat'] = (['iptables', '-t', 'nat', '-S'], 'iptables-nat.txt')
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
    # Prefer the LAN-side address recorded by apply.sh, then the /32 LAN address
    # inside the container; never surface the internal Docker subnet address.
    ct_ip_file = STATE / 'ct-ip'
    if ct_ip_file.is_file():
        val = ct_ip_file.read_text(encoding='utf-8', errors='replace').strip()
        if val:
            return val
    rc, out, _ = run([str(DOCKER), 'exec', CT, 'ip', '-4', 'addr', 'show', 'dev', 'eth0'], timeout=20)
    if rc != 0:
        return ''
    addrs = re.findall(r'\binet\s+(\d+\.\d+\.\d+\.\d+/\d+)', out)
    configured = read_config().get('ip', '')
    for addr in addrs:
        if configured and addr.split('/')[0] == configured:
            return addr
    for addr in addrs:
        if not addr.startswith(('172.30.', '172.17.')):
            return addr
    return ''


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


def adopt_instance(owner: str, data_dir: str) -> dict:
    """接管机械硬盘上的历史分身数据文件夹，恢复其配置与后台密码。"""
    folder = Path(data_dir or '').resolve()
    root = data_root(owner)
    if root is None or folder.parent != root.resolve() or not USER_RE.fullmatch(folder.name):
        raise ValueError('数据文件夹不在当前机主的 ShadoWRT 数据根目录内')
    manifest = folder / 'instance.json'
    if not manifest.is_file():
        raise ValueError('该文件夹不是有效的 ShadoWRT 实例数据目录')
    try:
        data = json.loads(manifest.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        raise ValueError('实例清单读取失败')
    if not isinstance(data, dict) or data.get('name') != CT:
        raise ValueError('实例清单内容不匹配')
    raw = data.get('config') if isinstance(data.get('config'), dict) else {}
    cfg = validate_config(normalize_config(raw))
    write_config(cfg)
    src_hash = folder / 'root_hash'
    if src_hash.is_file():
        STATE.mkdir(parents=True, exist_ok=True)
        (STATE / 'root_hash').write_bytes(src_hash.read_bytes())
        (STATE / 'root_hash').chmod(0o600)
    image = data.get('image', IMG_OFFICIAL if cfg['imageMode'] == 'official' else IMG_PUBLIC)
    write_config_env(cfg, image, owner)
    (STATE / 'mode').write_text('baseline\n', encoding='utf-8')
    (STATE / 'enabled').write_text('0\n', encoding='utf-8')
    audit(owner, '接管历史实例', str(folder))
    log('adopted historical instance: %s' % folder)
    return {'ok': True, 'dataDir': str(folder), 'config': cfg,
            'passwordSet': (STATE / 'root_hash').is_file(),
            'message': '已接管历史分身数据，点「安装并启动」即可按原配置启动。'}


def _shadowrt_image_ids() -> set:
    ids = set()
    for name in (IMG_OFFICIAL, IMG_PUBLIC):
        rc, out, _ = run([str(DOCKER), 'image', 'inspect', '--format', '{{.Id}}', name], timeout=15)
        if rc == 0 and out.strip():
            ids.add(out.strip())
    return ids


def related_containers() -> list:
    """仅按镜像识别 ShadoWRT 相关容器：同 Image ID 或镜像名，不看容器名与挂载目录。"""
    rc, text, _ = run([str(DOCKER), 'ps', '-a', '--format', '{{.ID}}|{{.Image}}|{{.Names}}'], timeout=30)
    if rc != 0:
        return []
    target_ids = _shadowrt_image_ids()
    target_names = {IMG_OFFICIAL, IMG_PUBLIC}
    out = []
    for line in text.splitlines():
        parts = line.split('|', 2)
        if len(parts) < 3:
            continue
        cid, img, cname = parts[0].strip(), parts[1].strip(), parts[2].strip()
        reason = ''
        rc2, iid, _ = run([str(DOCKER), 'inspect', '--format', '{{.Image}}', cid], timeout=15)
        if rc2 == 0 and iid.strip() in target_ids:
            reason = '使用 ShadoWRT 镜像（同镜像 ID）'
        elif img in target_names or img.split(':')[0].endswith('/openwrt-istoreos'):
            reason = '使用 ShadoWRT 镜像'
        if reason:
            out.append({'id': cid[:12], 'image': img, 'name': cname, 'reason': reason})
    return out


def related_images() -> list:
    """列出与 ShadoWRT 镜像同 ID 的所有本地 tag（含加速器等别名）。"""
    target_ids = _shadowrt_image_ids()
    if not target_ids:
        return []
    rc, text, _ = run([str(DOCKER), 'images', '--format', '{{.Repository}}:{{.Tag}}|{{.ID}}'], timeout=30)
    if rc != 0:
        return []
    out = []
    for line in text.splitlines():
        parts = line.split('|', 1)
        if len(parts) < 2:
            continue
        ref, iid = parts[0].strip(), parts[1].strip()
        if iid in target_ids or ref in (IMG_OFFICIAL, IMG_PUBLIC):
            out.append(ref)
    return sorted(set(out))


def cleanup_host(owner: str) -> dict:
    """一键清理：还原宿主网络，按镜像智能识别并删除相关容器与镜像，清理宿主状态与兜底单元；保留机械盘数据。"""
    with _lock:
        set_progress('cleanup', '正在还原宿主网络并清理…')
        ok = rollback_host(owner, '一键清理：还原宿主网络', keep_enabled=False, cleanup=True)
        # 守护随后会被移除，必须先确认基线默认路由已稳定，避免清理后无人补路由
        vals = baseline_values()
        nic = vals['NIC']
        for _ in range(15):
            # Docker bridge teardown can clear IFF_UP asynchronously; re-assert
            # link UP before removing the guard so nobody is left to fix it.
            run(['ip', 'link', 'set', nic, 'up'], timeout=10)
            _, routes, _ = run(['ip', 'route', 'show'], timeout=10)
            _, flags, _ = run(['cat', '/sys/class/net/%s/flags' % nic], timeout=10)
            try:
                link_up = (int(flags.strip(), 16) & 1) == 1
            except ValueError:
                link_up = False
            if link_up and any(
                line.startswith('default via %s dev %s' % (vals['GW'], nic))
                for line in routes.splitlines()
            ):
                break
            run(['ip', 'route', 'replace', 'default', 'via', vals['GW'],
                 'dev', nic, 'src', vals['HOST_SRC'], 'metric', vals['METRIC']],
                timeout=10)
            time.sleep(1)
        steps = ['宿主网络已还原' if ok else '宿主网络已执行还原，但基线比对存在差异']
        containers = related_containers()
        cids = [c['id'] for c in containers]
        if cids:
            rc, _, _ = run([str(DOCKER), 'rm', '-f'] + cids, timeout=120)
            if rc != 0:
                for cid in cids:
                    run([str(DOCKER), 'rm', '-f', cid], timeout=60)
            steps.append('已删除 %d 个相关容器：%s' % (len(cids), ', '.join(c['name'] for c in containers)))
        else:
            steps.append('无相关容器需要删除')
        images = related_images()
        done = []
        for ref in images:
            rc, _, _ = run([str(DOCKER), 'rmi', ref], timeout=180)
            if rc == 0:
                done.append(ref)
        steps.append('已删除镜像：' + (', '.join(done) if done else '无相关镜像'))
        backups = []
        for mode in ('official', 'public'):
            backup = image_backup_path(mode, owner)
            try:
                if backup.is_file():
                    backup.unlink()
                    backups.append(backup.name)
            except OSError:
                pass
        steps.append('已删除镜像离线备份包：' + (', '.join(backups) if backups else '无'))
        audit(owner, '一键清理',
              '容器=%s 镜像=%s 备份包=%s；插件状态与兜底单元已清理；机械盘数据保留' %
              (', '.join(c['name'] for c in containers), ', '.join(done), ', '.join(backups)))
        run(['systemctl', 'stop', 'shadowrt-guard.service', 'shadowrt-boot.service'], timeout=30)
        run(['systemctl', 'disable', 'shadowrt-guard.service', 'shadowrt-boot.service'], timeout=30)
        for path in (SYSTEMD_DIR / 'shadowrt-guard.service',
                     SYSTEMD_DIR / 'shadowrt-boot.service',
                     DROPIN_DIR / '90-shadowrt-guard.conf'):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        run(['systemctl', 'daemon-reload'])
        shutil.rmtree(BASE, ignore_errors=True)
        steps.append('插件状态与宿主网络兜底单元已清理')
        _progress.update({'busy': False, 'task': '', 'message': '；'.join(steps),
                          'percent': 0, 'startedAt': 0})
        return {'ok': True, 'steps': steps,
                'message': '清理完成：' + '；'.join(steps) +
                           '。现在可到插件市场卸载本插件，选择「仅卸载程序（保留全部配置与状态）」。'}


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
        'dataDir': str(instance_dir()),
        'instances': scan_instances(),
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
        'dataDir': str(instance_dir()),
        'instances': scan_instances(),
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
