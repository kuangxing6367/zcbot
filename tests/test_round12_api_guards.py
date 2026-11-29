"""第 12 轮 P0/P1 回归：数据目录密钥文件越权 + /api/v1 别名绕过守卫。

P0：普通 admin 通过文件浏览器读/下载 <home>/data 下的 config_secret.yaml /
    admin_emergency.yaml，可拿到主加密密钥并伪造 super 身份。守卫必须按
    「data 顶层文件默认敏感」判定，而不是逐个文件名拉黑。
P1：/api/v1/* 与 /api/* 指向同一 view_func，但限速分档、人机验证免检、
    软封禁自救与会话闸门都按 request.path 判断。别名必须归一到原路径后再判定。
"""
import io
import math
import os
import shutil
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import bcrypt
import pytest

from framework.api.webapp import create_web_app
from framework.core import Framework

_PUBLIC_IP = '203.0.113.9'          # 非内网 IP：不会被限速/封禁豁免


def _write_config(tmp, *, human_check):
    cfg = os.path.join(tmp, 'config.yaml')
    db = os.path.join(tmp, 'round12.db').replace('\\', '/')
    with open(cfg, 'w', encoding='utf-8') as f:
        f.write(
            f"database:\n  type: sqlite\n  path: {db}\n  password: 'x'\n"
            "log:\n  level: ERROR\n"
            "security:\n"
            "  silent_auth: false\n"
            "  blacklist_enabled: true\n"
            "  trusted_proxies: [127.0.0.1]\n"
            f"  human_check:\n    enabled: {'true' if human_check else 'false'}\n"
            "web:\n  host: 127.0.0.1\n  port: 0\n"
            "core_plugins:\n"
            "  onebot_adapter: false\n  webui: false\n  http_api: false\n"
            "  http_inject: false\n  ws_client: false\n  qq_official: false\n"
            "  telegram: false\n  discord: false\n  session: false\n"
            "  scheduler: false\n  image_renderer: false\n"
        )
    return cfg, db


def _set_security(fw, *, session_tokens=False, strict_max=20):
    """rate_limit / session_tokens 不在配置 schema 的已知键里，写进 YAML 会被
    启动校验拒绝；这里在 Framework 加载完成后直接改内存配置（create_web_app
    之前），与热应用路径读的是同一处。"""
    sec = fw.config.setdefault('security', {})
    sec['rate_limit'] = {
        'strict_max': strict_max, 'strict_window': 5,
        'per_ip_max': 60, 'per_ip_window': 5,
    }
    sec['session_tokens'] = {'enabled': session_tokens}


@pytest.fixture
def env(tmp_path):
    """构造真实 Framework + Flask app，注入一个普通 admin，返回两个已登录客户端。

    tmp_path 作为 ZCBOT_HOME，<home>/data 落在临时目录；在 data 顶层放三个
    密钥文件（含一个报告未点名的新文件，用来验证默认拒绝而非名字匹配）。
    """
    tmp = str(tmp_path)
    old_home = os.environ.get('ZCBOT_HOME')
    os.environ['ZCBOT_HOME'] = tmp
    cfg, db_path = _write_config(tmp, human_check=False)

    fw = Framework(config_path=cfg, role='standard')
    _set_security(fw)
    pw = bcrypt.hashpw(b'admin123', bcrypt.gensalt(12)).decode('utf-8')
    fw.db.execute(
        "INSERT INTO admin_users (username, password_hash, role, is_active) "
        "VALUES (%s, %s, 'admin', 1)", ('round12admin', pw),
    )

    data_dir = os.path.join(tmp, 'data')
    os.makedirs(data_dir, exist_ok=True)
    markers = {
        'config_secret.yaml': 'key: ROUND12_MASTER_SECRET',
        'admin_emergency.yaml': 'token_secret: ROUND12_EMERGENCY_SECRET',
        'future_secret.yaml': 'token: ROUND12_FUTURE_SECRET',
    }
    for name, content in markers.items():
        with open(os.path.join(data_dir, name), 'w', encoding='utf-8') as f:
            f.write(content + '\n')

    app = create_web_app(fw)
    admin_client = app.test_client()
    super_client = app.test_client()
    r = admin_client.post('/api/login', json={
        'username': 'round12admin', 'password': 'admin123'})
    normal_token = (r.get_json() or {}).get('data', {}).get('token')
    r = super_client.post('/api/login', json={
        'username': 'admin', 'password': 'admin123'})
    super_token = (r.get_json() or {}).get('data', {}).get('token')
    assert normal_token and super_token, '登录失败，用例无法验证鉴权行为'
    admin_client.environ_base['HTTP_AUTHORIZATION'] = 'Bearer ' + normal_token

    yield {
        'fw': fw, 'app': app, 'admin': admin_client, 'super': super_client,
        'super_token': super_token, 'data_dir': data_dir, 'markers': markers,
    }

    try:
        fw._db_executor.shutdown(wait=False)
    except Exception:
        pass
    try:
        fw.db.shutdown()
    except Exception:
        pass
    for p in (db_path, db_path + '-wal', db_path + '-shm'):
        try:
            os.remove(p)
        except OSError:
            pass
    if old_home is None:
        os.environ.pop('ZCBOT_HOME', None)
    else:
        os.environ['ZCBOT_HOME'] = old_home


@pytest.fixture
def v1_app(tmp_path):
    """人机验证开启 + strict_max=2，IP 走代理头解析成公网 IP（不被豁免）。"""
    tmp = str(tmp_path)
    old_home = os.environ.get('ZCBOT_HOME')
    os.environ['ZCBOT_HOME'] = tmp
    cfg, db_path = _write_config(tmp, human_check=True)
    fw = Framework(config_path=cfg, role='standard')
    _set_security(fw, strict_max=2)
    app = create_web_app(fw)
    client = app.test_client()
    client.environ_base['HTTP_X_FORWARDED_FOR'] = _PUBLIC_IP
    yield {'fw': fw, 'app': app, 'client': client}

    try:
        fw._db_executor.shutdown(wait=False)
    except Exception:
        pass
    try:
        fw.db.shutdown()
    except Exception:
        pass
    for p in (db_path, db_path + '-wal', db_path + '-shm'):
        try:
            os.remove(p)
        except OSError:
            pass
    if old_home is None:
        os.environ.pop('ZCBOT_HOME', None)
    else:
        os.environ['ZCBOT_HOME'] = old_home


@pytest.fixture
def session_app(tmp_path):
    """会话令牌闸门开启、人机验证关闭：单独验证 v1 豁免名单。"""
    tmp = str(tmp_path)
    old_home = os.environ.get('ZCBOT_HOME')
    os.environ['ZCBOT_HOME'] = tmp
    cfg, db_path = _write_config(tmp, human_check=False)
    fw = Framework(config_path=cfg, role='standard')
    _set_security(fw, session_tokens=True)
    app = create_web_app(fw)
    client = app.test_client()
    client.environ_base['HTTP_X_FORWARDED_FOR'] = _PUBLIC_IP
    yield {'fw': fw, 'app': app, 'client': client}

    try:
        fw._db_executor.shutdown(wait=False)
    except Exception:
        pass
    try:
        fw.db.shutdown()
    except Exception:
        pass
    for p in (db_path, db_path + '-wal', db_path + '-shm'):
        try:
            os.remove(p)
        except OSError:
            pass
    if old_home is None:
        os.environ.pop('ZCBOT_HOME', None)
    else:
        os.environ['ZCBOT_HOME'] = old_home


# --------------------------------------------------------------------------
# P0：data 顶层密钥文件
# --------------------------------------------------------------------------

def test_admin_cannot_read_secret_files_in_data_dir(env):
    """普通 admin 不能预览 data 顶层密钥（含报告未点名的新文件）。"""
    for name in env['markers']:
        p = os.path.join(env['data_dir'], name).replace('\\', '/')
        r = env['admin'].get('/api/files/read?path=' + p)
        assert r.status_code == 403, (name, r.status_code, r.get_data(as_text=True)[:200])
        body = r.get_json() or {}
        assert env['markers'][name] not in body.get('data', {}).get('content', '')


def test_admin_cannot_download_secret_files_in_data_dir(env):
    """download 与 read 共用守卫，三种密钥文件都必须 403。"""
    for name in env['markers']:
        p = os.path.join(env['data_dir'], name).replace('\\', '/')
        r = env['admin'].get('/api/files/download?path=' + p)
        assert r.status_code == 403, (name, r.status_code, r.get_data(as_text=True)[:200])
        r.close()


def test_super_still_can_read_secret_files(env):
    """修复不能把 super 的运维能力一起砍掉。"""
    for name, marker in env['markers'].items():
        p = os.path.join(env['data_dir'], name).replace('\\', '/')
        r = env['super'].get('/api/files/read?path=' + p,
                             headers={'Authorization': 'Bearer ' + env['super_token']})
        assert r.status_code == 200, (name, r.status_code, r.get_data(as_text=True)[:200])
        assert marker in (r.get_json() or {}).get('data', {}).get('content', '')


def test_upload_to_data_root_keeps_benign_files_and_blocks_secret_names(env):
    """默认拒绝只收紧读/下载，不能顺手禁掉向 data 顶层投放普通文件。"""
    c = env['super']
    hdr = {'Authorization': 'Bearer ' + env['super_token']}
    r = c.post('/api/files/upload',
               data={'dir': env['data_dir'],
                     'files': (io.BytesIO(b'x'), 'round12_notes.txt')},
               content_type='multipart/form-data', headers=hdr)
    assert r.status_code == 200
    assert 'round12_notes.txt' in (r.get_json() or {}).get('saved', [])

    r = c.post('/api/files/upload',
               data={'dir': env['data_dir'],
                     'files': (io.BytesIO(b'x'), 'config_secret.yaml')},
               content_type='multipart/form-data', headers=hdr)
    assert r.status_code == 200
    assert not (r.get_json() or {}).get('saved'), '同名密钥文件不应被上传覆盖'


# --------------------------------------------------------------------------
# P1：v1 别名守卫一致性
# --------------------------------------------------------------------------

def test_v1_challenge_is_not_silently_dropped_by_human_check(v1_app):
    """v1 别名必须与 /api/challenge 一样免检，能拿到通行票据。"""
    r = v1_app['client'].get('/api/v1/challenge')
    assert r.status_code == 200, (r.status_code, r.get_data(as_text=True)[:200])
    assert (r.get_json() or {}).get('code') == 0


def test_v1_challenge_shares_strict_rate_limit_and_retry_after(v1_app):
    """v1 别名必须命中同一 strict 桶；不能放宽到普通档。"""
    c = v1_app['client']
    for _ in range(2):
        assert c.get('/api/challenge').status_code == 200
    r = c.get('/api/challenge')
    assert r.status_code == 429, r.status_code
    retry = r.headers.get('Retry-After')
    assert retry, '429 缺少 Retry-After'

    r2 = c.get('/api/v1/challenge')
    assert r2.status_code == 429, (r2.status_code, r2.get_data(as_text=True)[:200])
    assert r2.headers.get('Retry-After') == retry


def test_v1_handshake_and_confirm_exempt_from_session_gate(session_app):
    """开启会话闸门后，v1 握手/确认仍可自救，业务路径仍被闸门拦截。"""
    c = session_app['client']
    r = c.post('/api/v1/session/handshake')
    assert r.status_code == 200, (r.status_code, r.get_data(as_text=True)[:200])
    master = (r.get_json() or {}).get('data', {}).get('master')
    assert master and len(master) == 512

    size = math.ceil(len(master) / 6)
    parts = [master[i:i + size] for i in range(0, len(master), size)]
    r = c.post('/api/v1/session/confirm', json={'tokens': parts})
    assert r.status_code == 444, r.status_code       # 协议约定成功也返回 444

    # 非豁免业务路径在 v1 下同样要过闸门，不能因为别名整体放行
    fresh = session_app['app'].test_client()
    fresh.environ_base['HTTP_X_FORWARDED_FOR'] = _PUBLIC_IP
    assert fresh.get('/api/v1/version').status_code == 444


def test_v1_login_self_help_under_soft_ban(v1_app):
    """软封禁 IP 必须能经 v1 挑战接口自救，而不是被 403 挡在外面。"""
    app = v1_app['app']
    app.dual_auth.blacklist(_PUBLIC_IP, reason='regression test', source='auth',
                            soft=True, expires_at=time.time() + 300)
    assert app.dual_auth.is_soft_blacklisted(_PUBLIC_IP), '软封禁未生效，用例无意义'
    r = v1_app['client'].get('/api/v1/challenge')
    assert r.status_code == 200, (r.status_code, r.get_data(as_text=True)[:200])
