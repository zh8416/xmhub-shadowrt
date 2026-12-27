"""WSGI application for the xmhub-shadowrt extension (GPL-3.0-or-later).

The Hub's sdk_http.py runs this module as root behind an authenticated local
Unix socket and provides the NAS owner in environ["REMOTE_USER"].
"""
from __future__ import annotations

import json
import os
import threading

import engine

MAX_BODY = 262144
_started = False
_start_lock = threading.Lock()


def _start(owner):
    global _started
    with _start_lock:
        if _started:
            return
        engine.set_owner(owner)
        engine.ensure_dirs()
        engine.audit(owner, '插件启动', '守护=%s' % engine.read_state_file('mode', 'baseline'))
        _started = True


def defer_update():
    """Avoid disrupting the host bridge while the sidecar is active."""
    st = engine.status()
    if st.get('installed') or st.get('busy'):
        return True, '分身正在运行或任务执行中，暂缓更新'
    return False


def _respond(start, status, payload):
    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    start(status, [('Content-Type', 'application/json; charset=utf-8'),
                   ('Content-Length', str(len(body))),
                   ('Cache-Control', 'no-store'),
                   ('X-Content-Type-Options', 'nosniff')])
    return [body]


def _read_json(environ):
    try:
        length = int(environ.get('CONTENT_LENGTH') or '0')
    except ValueError:
        raise ValueError('请求大小无效')
    if not 0 < length <= MAX_BODY:
        raise ValueError('请求大小无效')
    raw = environ['wsgi.input'].read(length)
    if len(raw) != length:
        raise ValueError('请求不完整')
    data = json.loads(raw or b'{}')
    if not isinstance(data, dict):
        raise ValueError('无效请求')
    return data


def _background(fn, *args):
    threading.Thread(target=fn, args=args, daemon=True, name='shadowrt-task').start()


def _dispatch(action, owner, data):
    readonly = {'status', 'get_config', 'capabilities', 'audit', 'images',
                'instances', 'cleanup_preview'}
    if action == 'status':
        return engine.status()
    if action == 'get_config':
        cfg = engine.read_config()
        return {'ok': True, 'config': {**cfg, 'passwordSet': (engine.STATE / 'root_hash').is_file()},
                'defaults': engine.DEFAULTS}
    if action == 'capabilities':
        return engine.capabilities()
    if action == 'audit':
        return {'ok': True, 'entries': engine.audit_entries()}
    if action == 'images':
        return {'ok': True, 'images': engine.image_details(), 'progress': engine.get_progress()}
    if action == 'instances':
        return {'ok': True, 'instances': engine.scan_instances(),
                'dataDir': str(engine.instance_dir())}
    if action == 'cleanup_preview':
        return {'ok': True, 'containers': engine.related_containers(),
                'images': engine.related_images(),
                'dataDir': str(engine.instance_dir())}

    if action == 'save_config':
        cfg = engine.validate_config(data)
        engine.write_config(cfg)
        password = data.get('password')
        if password:
            engine.set_root_password(password)
        folder = engine.instance_dir()
        src_hash = engine.STATE / 'root_hash'
        if src_hash.is_file():
            folder.mkdir(parents=True, exist_ok=True)
            (folder / 'root_hash').write_bytes(src_hash.read_bytes())
            (folder / 'root_hash').chmod(0o600)
        engine.audit(owner, '保存安装配置',
                     'IP协议=%s 地址=%s 镜像=%s%s' %
                     (cfg['ipMode'], cfg['ip'], cfg['imageMode'],
                      '（已设置后台密码）' if password else ''))
        return {'ok': True, 'saved': True,
                'message': '配置已保存。点击「安装并启动」后才会改动网络与启动分身。'}

    if action == 'prepare_image':
        cfg = engine.read_config()
        mode = data.get('imageMode')
        if mode is not None:
            if mode not in ('official', 'public'):
                raise ValueError('镜像来源无效')
            cfg = {**cfg, 'imageMode': mode}
        if engine.get_progress().get('busy'):
            return {'ok': False, 'error': '已有任务进行中，请稍候'}
        engine.set_progress('prepare_image', '正在准备镜像…', percent=1)
        _background(_prepare_image_task, cfg, owner)
        return {'ok': True, 'queued': True, 'message': '已开始准备分身镜像，可在「镜像」页查看进度。'}

    if action == 'delete_image':
        return engine.delete_image(data.get('imageMode'), owner)

    if action == 'backup_image':
        mode = data.get('imageMode', engine.read_config()['imageMode'])
        if mode not in ('official', 'public'):
            raise ValueError('镜像来源无效')
        if not engine.backup_image_to_disk(mode, owner):
            raise ValueError('镜像备份失败，请确认镜像已下载且机械盘可写')
        engine.audit(owner, '备份镜像到机械盘', mode)
        return {'ok': True, 'message': '镜像已保存到机械盘，恢复出厂后可直接导入。'}

    if action == 'adopt_instance':
        return engine.adopt_instance(owner, data.get('dataDir', ''))

    if action == 'cleanup':
        return engine.cleanup_host(owner)

    if action in ('install', 'start', 'restart'):
        if engine.get_progress().get('busy'):
            return {'ok': False, 'error': '已有任务进行中，请稍候'}
        cfg = engine.read_config()
        if action == 'restart':
            engine.rollback_host(owner, '重启前恢复宿主网络', keep_enabled=True)
        _background(engine.install_bridge, cfg, owner)
        return {'ok': True, 'queued': True,
                'message': '正在安装并启动分身，过程约需 30–60 秒；如有异常将自动回滚。'}

    if action in ('uninstall', 'rollback', 'stop'):
        ok = engine.rollback_host(owner, {'uninstall': '卸载分身', 'rollback': '恢复宿主网络',
                                          'stop': '停止分身'}.get(action, '恢复宿主网络'))
        if action == 'uninstall':
            # 卸载时保留镜像与配置，仅恢复网络并关闭启用标记
            engine.audit(owner, '卸载完成', '宿主网络已还原')
        return {'ok': ok, 'restored': ok,
                'message': '宿主网络已完全还原到安装前状态。' if ok else '已还原，但基线比对存在差异，请查看操作记录。'}

    raise KeyError('未知操作')


def _prepare_image_task(cfg, owner):
    try:
        image = engine.prepare_image(cfg, owner)
        engine.audit(owner, '准备镜像', image)
        engine.set_progress('', '镜像已就绪', busy=False)
    except Exception as exc:
        engine.log('prepare_image failed: %s' % exc)
        engine.audit(owner, '准备镜像', str(exc)[:300], '失败')
        engine.set_progress('', str(exc)[:200], busy=False)


def application(environ, start_response):
    owner = environ.get('REMOTE_USER') or ''
    if not engine.USER_RE.fullmatch(owner):
        return _respond(start_response, '403 Forbidden', {'ok': False, 'error': '无法确认机主身份'})
    try:
        _start(owner)
    except Exception as exc:
        engine.log('startup failed: %s' % exc)
        return _respond(start_response, '500 Internal Server Error', {'ok': False, 'error': '服务初始化失败'})

    path = environ.get('PATH_INFO', '')
    if not path.startswith('/api/'):
        return _respond(start_response, '404 Not Found', {'ok': False, 'error': 'Not found'})
    action = path[5:].strip('/')
    method = environ.get('REQUEST_METHOD', 'GET')
    readonly = {'status', 'get_config', 'capabilities', 'audit', 'images',
                'instances', 'cleanup_preview'}
    if method == 'GET':
        if action not in readonly:
            return _respond(start_response, '405 Method Not Allowed', {'ok': False, 'error': 'Use POST'})
        data = {}
    elif method == 'POST':
        try:
            data = _read_json(environ)
        except ValueError as exc:
            return _respond(start_response, '400 Bad Request', {'ok': False, 'error': str(exc)})
    else:
        return _respond(start_response, '405 Method Not Allowed', {'ok': False, 'error': 'Method not allowed'})
    try:
        return _respond(start_response, '200 OK', _dispatch(action, owner, data))
    except ValueError as exc:
        return _respond(start_response, '200 OK', {'ok': False, 'error': str(exc)})
    except KeyError:
        return _respond(start_response, '404 Not Found', {'ok': False, 'error': '未知操作'})
    except Exception as exc:
        engine.log('api %s failed: %s' % (action, exc))
        return _respond(start_response, '500 Internal Server Error',
                        {'ok': False, 'error': '内部服务处理异常，请稍后重试'})


_startup_owner = os.environ.get('NAS_USER_ID') or ''
if engine.USER_RE.fullmatch(_startup_owner):
    try:
        _start(_startup_owner)
    except Exception as exc:
        engine.log('module startup failed: %s' % exc)
