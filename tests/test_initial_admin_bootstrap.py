"""首次初始化随机管理员密码引导：禁用公开默认口令 admin123 后新装仍可登录。"""
import os
import tempfile

import bcrypt
import pytest

from framework.api import auth
from framework.api.webapp import create_web_app
from framework.core import Framework


@pytest.fixture(autouse=True)
def _no_preset_password(monkeypatch):
    """本组用例专测随机引导，排除 conftest 预设密码的干扰。"""
    monkeypatch.delenv('ZCBOT_INITIAL_ADMIN_PASSWORD', raising=False)


def _make_env():
    tmp = tempfile.mkdtemp(prefix='zcbot_bootstrap_')
    cfg = os.path.join(tmp, 'config.yaml')
    db_path = os.path.join(tmp, 'boot.db').replace(chr(92), '/')
    with open(cfg, 'w', encoding='utf-8') as f:
        f.write(
            f"database:\n  type: sqlite\n  path: {db_path}\n  password: 'x'\n"
            "log:\n  level: ERROR\n"
            "security:\n  silent_auth: false\n  human_check:\n    enabled: false\n"
            "  honeypot:\n    enabled: false\n"
            "web:\n  host: 127.0.0.1\n  port: 8080\n"
            "core_plugins:\n"
            "  onebot_adapter: false\n  webui: false\n  http_api: false\n"
            "  http_inject: false\n  ws_client: false\n  qq_official: false\n"
            "  telegram: false\n  discord: false\n  session: false\n"
            "  scheduler: false\n  image_renderer: false\n"
        )
    fw = Framework(config_path=cfg, role='standard')
    app = create_web_app(fw)
    return tmp, fw, app.test_client()


def test_first_init_generates_random_password_not_default():
    tmp, fw, _ = _make_env()
    try:
        pw = getattr(fw.db, 'initial_admin_password', None)
        assert pw and pw != 'admin123'
        row = fw.db.query_one(
            'SELECT password_hash FROM admin_users WHERE username=%s', ('admin',))
        assert bcrypt.checkpw(pw.encode('utf-8'), row['password_hash'].encode('utf-8'))
        assert row['password_hash'].encode('utf-8') != auth.DEFAULT_ADMIN_PASSWORD_HASH
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_generated_password_can_login_and_default_is_rejected():
    tmp, fw, client = _make_env()
    try:
        pw = fw.db.initial_admin_password
        r = client.post('/api/login', json={'username': 'admin', 'password': pw})
        assert r.status_code == 200, r.get_json()
        data = r.get_json()['data']
        assert not data.get('emergency')
        assert data.get('source') != 'file'

        # 新装的 admin 密码已随机化，admin123 属于错误密码 → 401（防枚举口径一致）
        r2 = client.post('/api/login', json={'username': 'admin', 'password': 'admin123'})
        assert r2.status_code == 401

        # 历史部署仍为公开默认口令哈希时，登录接口明确 403 拒绝
        fw.db.execute(
            'UPDATE admin_users SET password_hash=%s WHERE username=%s',
            (auth.DEFAULT_ADMIN_PASSWORD_HASH.decode('utf-8'), 'admin'))
        r3 = client.post('/api/login', json={'username': 'admin', 'password': 'admin123'})
        assert r3.status_code == 403
        assert 'admin123' in r3.get_json()['msg']
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_restart_does_not_overwrite_admin_password():
    tmp, fw, _ = _make_env()
    try:
        pw = fw.db.initial_admin_password
        before = fw.db.query_one(
            'SELECT password_hash FROM admin_users WHERE username=%s', ('admin',))
        fw2 = Framework(config_path=os.path.join(tmp, 'config.yaml'), role='standard')
        after = fw2.db.query_one(
            'SELECT password_hash FROM admin_users WHERE username=%s', ('admin',))
        assert after['password_hash'] == before['password_hash']
        assert bcrypt.checkpw(pw.encode('utf-8'), after['password_hash'].encode('utf-8'))
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
