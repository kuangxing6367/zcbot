"""QQ 官方机器人扫码绑定（仅适配层，不进 framework）。

链路按官方 lite 接口实现：
  1. POST https://q.qq.com/lite/create_bind_task  {key: base64(AES-256 key)}
  2. 用户打开返回的 connect.html 扫码授权
  3. POST https://q.qq.com/lite/poll_bind_result  {task_id}
  4. status=2 时返回 bot_appid 与 bot_encrypt_secret，用创建任务时的 key 做 AES-GCM 解密

bind_key 只留在服务端内存，不回传浏览器；浏览器只拿 task_id 与二维码 URL。
凭证拿到后直接写回 core_plugins.yaml 的 qq_official.app_id / app_secret，
并在响应里回给前端一份用于填充当前编辑表单。
"""
import base64
import json
import logging
import secrets
import time
from urllib.parse import quote

import requests
from flask import jsonify, request

logger = logging.getLogger('zcbot')

_DEFAULT_HOST = 'q.qq.com'
_DEFAULT_TIMEOUT = 10
_DEFAULT_INTERVAL = 2
_TASK_TTL = 10 * 60

# task_id -> {'key': str, 'ts': float, 'host': str}
_TASKS = {}

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:  # pragma: no cover - 启动自检会提示安装依赖
    AESGCM = None


def _cfg(ctx):
    fw = getattr(ctx, '_framework', None)
    cfg = fw.config.get('qq_official', {}) if fw is not None else {}
    return fw, cfg if isinstance(cfg, dict) else {}


def _host(cfg):
    raw = str(cfg.get('qqofficial_bind_host') or '').strip()
    raw = raw.removeprefix('https://').removeprefix('http://').rstrip('/')
    return raw or _DEFAULT_HOST


def _timeout(cfg):
    try:
        return max(1, int(cfg.get('qqofficial_api_timeout_ms', _DEFAULT_TIMEOUT * 1000))) / 1000
    except (TypeError, ValueError):
        return _DEFAULT_TIMEOUT


def _interval(cfg):
    try:
        return max(1, int(cfg.get('qqofficial_qr_poll_interval', _DEFAULT_INTERVAL)))
    except (TypeError, ValueError):
        return _DEFAULT_INTERVAL


def _post_json(url, payload, timeout):
    r = requests.post(
        url,
        json=payload,
        headers={'Accept': 'application/json'},
        timeout=timeout,
    )
    r.raise_for_status()
    data = r.json()
    if not isinstance(data, dict):
        raise RuntimeError('QQ 绑定接口响应格式异常')
    retcode = data.get('retcode')
    if retcode is not None:
        try:
            ok = int(retcode) == 0
        except (TypeError, ValueError):
            ok = False
        if not ok:
            raise RuntimeError(
                str(data.get('msg') or data.get('message') or 'QQ 绑定接口返回失败')
            )
    return data


def _decrypt_secret(encrypted, bind_key):
    if AESGCM is None:
        raise RuntimeError('缺少 cryptography 依赖，无法解密 QQ 机器人凭证')
    try:
        key = base64.b64decode(bind_key, validate=True)
        raw = base64.b64decode(encrypted, validate=True)
    except Exception as exc:
        raise RuntimeError('QQ 机器人凭证解码失败') from exc
    if len(key) != 32 or len(raw) <= 28:
        raise RuntimeError('QQ 机器人凭证密文格式异常')
    try:
        return AESGCM(key).decrypt(raw[:12], raw[12:], None).decode('utf-8')
    except Exception as exc:
        raise RuntimeError('QQ 机器人凭证解密失败') from exc


def _map_result(data, bind_key):
    payload = data.get('data')
    if not isinstance(payload, dict):
        payload = {}
    try:
        status = int(payload.get('status', 0))
    except (TypeError, ValueError):
        status = 0

    if status == 2:
        appid = str(payload.get('bot_appid') or '').strip()
        encrypted = str(payload.get('bot_encrypt_secret') or '').strip()
        if not appid or not encrypted:
            return {'status': 'error', 'qr_status': status,
                    'message': '扫码成功但未返回完整凭证'}
        try:
            secret = _decrypt_secret(encrypted, bind_key)
        except RuntimeError as exc:
            return {'status': 'error', 'qr_status': status, 'message': str(exc)}
        return {'status': 'created', 'qr_status': status,
                'appid': appid, 'secret': secret}
    if status == 3:
        return {'status': 'expired', 'qr_status': status, 'message': '二维码已过期'}
    return {'status': 'pending', 'qr_status': status}


def _require_super():
    admin = getattr(request, 'admin', None) or {}
    if admin.get('role') != 'super':
        return jsonify({'code': 403, 'msg': '扫码绑定需要超级管理员'}), 403
    return None


def _audit(ctx, action, detail, result='success', error=None):
    admin = getattr(request, 'admin', None) or {}
    db = getattr(ctx, '_framework', None)
    db = getattr(db, 'db', None) if db is not None else None
    if db is None:
        return
    try:
        db.execute(
            'INSERT INTO audit_logs (admin_id, admin_name, action, target_type, '
            'target_name, detail, ip_address, result, error_message, created_at) '
            'VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())',
            (
                admin.get('id', 0),
                admin.get('username', ''),
                action,
                'qq_official',
                'bind',
                json.dumps(detail, ensure_ascii=False),
                request.remote_addr or '',
                result,
                error or '',
            ),
        )
    except Exception as exc:
        logger.debug('[qq_bind.audit] 审计写入失败: %s', exc)


def _save_credentials(ctx, appid, secret):
    fw, _ = _cfg(ctx)
    if fw is None or getattr(fw, 'db', None) is None:
        return False
    try:
        from framework.core_config_sync import update_from_panel
        from framework.paths import core_plugins_yaml_path

        yaml_path = core_plugins_yaml_path()
        ok1 = update_from_panel(fw.db, yaml_path, 'qq_official', 'app_id', appid)
        ok2 = update_from_panel(fw.db, yaml_path, 'qq_official', 'app_secret', secret)
        if not (ok1 and ok2):
            return False
        cfg = fw.config.setdefault('qq_official', {})
        cfg['app_id'] = appid
        cfg['app_secret'] = secret
        return True
    except Exception as exc:
        logger.warning('[qq_bind] 写入凭证失败: %s', exc)
        return False


def register_bind_api(ctx):
    """在插件 register 的最前面调用；即使 qq_official 未启用也要能扫码配置。"""

    def start_view():
        denied = _require_super()
        if denied is not None:
            return denied
        _, cfg = _cfg(ctx)
        bind_key = base64.b64encode(secrets.token_bytes(32)).decode('ascii')
        host = _host(cfg)
        try:
            data = _post_json(
                f'https://{host}/lite/create_bind_task',
                {'key': bind_key},
                _timeout(cfg),
            )
        except Exception as exc:
            _audit(ctx, 'qqofficial_bind_start', {}, 'failure', str(exc))
            return jsonify({'code': 500, 'msg': f'创建绑定任务失败：{exc}'}), 500
        payload = data.get('data') if isinstance(data.get('data'), dict) else {}
        task_id = str(payload.get('task_id') or '').strip()
        if not task_id:
            return jsonify({'code': 500, 'msg': '绑定任务响应缺少 task_id'}), 500
        _TASKS[task_id] = {'key': bind_key, 'ts': time.time(), 'host': host}
        _audit(ctx, 'qqofficial_bind_start', {'task_id': task_id})
        return jsonify({
            'code': 0,
            'data': {
                'task_id': task_id,
                'qrcode': (
                    f'https://{host}/qqbot/openclaw/connect.html'
                    f'?task_id={quote(task_id, safe="")}&_wv=2'
                ),
                'interval': _interval(cfg),
            },
        })

    def poll_view():
        denied = _require_super()
        if denied is not None:
            return denied
        body = request.get_json(silent=True) or {}
        task_id = str(body.get('task_id') or '').strip()
        if not task_id:
            return jsonify({'code': 400, 'msg': '缺少 task_id'}), 400
        item = _TASKS.get(task_id)
        if not item:
            return jsonify({'code': 400, 'msg': '绑定任务已失效，请重新扫码'})
        if time.time() - item['ts'] > _TASK_TTL:
            _TASKS.pop(task_id, None)
            return jsonify({'code': 400, 'msg': '绑定任务已过期，请重新扫码'})
        try:
            data = _post_json(
                f'https://{item["host"]}/lite/poll_bind_result',
                {'task_id': task_id},
                _timeout(_cfg(ctx)[1]),
            )
        except Exception as exc:
            _audit(ctx, 'qqofficial_bind_poll', {'task_id': task_id}, 'failure', str(exc))
            return jsonify({'code': 500, 'msg': f'查询绑定状态失败：{exc}'}), 500
        result = _map_result(data, item['key'])
        if result['status'] == 'created':
            if not _save_credentials(ctx, result['appid'], result['secret']):
                _audit(ctx, 'qqofficial_bind_poll', {'task_id': task_id},
                       'failure', '写入凭证失败')
                return jsonify({'code': 500, 'msg': '凭证已取得，但写入配置失败'})
            _TASKS.pop(task_id, None)
            _audit(ctx, 'qqofficial_bind_poll', {'task_id': task_id, 'appid': result['appid']})
            return jsonify({
                'code': 0,
                'data': {
                    'status': 'created',
                    'appid': result['appid'],
                    'secret_saved': True,
                    'message': '凭证已写入配置；启用适配器后需重启生效',
                },
            })
        if result['status'] == 'expired':
            _TASKS.pop(task_id, None)
        return jsonify({'code': 0, 'data': result})

    ctx.register_api(
        '/api/qqofficial/bind/start',
        start_view,
        methods=['POST'],
        description='创建 QQ 官方机器人扫码绑定任务',
    )
    ctx.register_api(
        '/api/qqofficial/bind/poll',
        poll_view,
        methods=['POST'],
        description='轮询 QQ 官方机器人扫码绑定状态',
    )
