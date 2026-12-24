"""首次启动交互引导：TTY 下交互设账号密码，非交互回退随机生成。"""
import getpass
import io
import os
import shutil
import sys
import tempfile

import bcrypt
import pytest

from framework.api import auth
from framework.api.webapp import create_web_app
from framework.core import Framework
from framework.database import init_db


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch):
    """本组用例自行控制环境变量，排除 conftest 预设密码干扰。"""
    for key in ('ZCBOT_INITIAL_ADMIN_PASSWORD', 'ZCBOT_INITIAL_ADMIN_USERNAME',
                'ZCBOT_NO_INTERACTIVE_SETUP'):
        monkeypatch.delenv(key, raising=False)


class _FakeTTY(io.StringIO):
    def __init__(self, isatty=True):
        super().__init__()
        self._isatty = isatty

    def isatty(self):
        return self._isatty


def _patch_tty(monkeypatch, inputs, passwords, tty=True):
    """模拟交互终端：stdin/stdout 均为 TTY，input/getpass 返回预设序列。"""
    monkeypatch.setattr(sys, 'stdin', _FakeTTY(tty))
    monkeypatch.setattr(sys, 'stdout', _FakeTTY(tty))
    it = iter(inputs)
    monkeypatch.setattr('builtins.input', lambda *a, **k: next(it))
    pw = iter(passwords)
    monkeypatch.setattr(getpass, 'getpass', lambda *a, **k: next(pw))


def test_interactive_sets_username_and_password(monkeypatch):
    _patch_tty(monkeypatch, ['ops'], ['MyStr0ng!Pass', 'MyStr0ng!Pass'])
    user, pw, source = init_db._initial_admin_credentials()
    assert (user, pw, source) == ('ops', 'MyStr0ng!Pass', 'interactive')


def test_interactive_default_username_and_weak_password_retry(monkeypatch):
    # 首轮弱口令 admin123，次轮过短，第三轮合法；用户名回车用默认 admin
    _patch_tty(monkeypatch, [''],
               ['admin123', 'short', 'GoodPass9!x', 'GoodPass9!x'])
    user, pw, source = init_db._initial_admin_credentials()
    assert (user, pw, source) == ('admin', 'GoodPass9!x', 'interactive')


def test_interactive_mismatch_retries_then_succeeds(monkeypatch):
    _patch_tty(monkeypatch, ['admin'],
               ['GoodPass9!x', 'OtherPass9!y', 'GoodPass9!x', 'GoodPass9!x'])
    user, pw, source = init_db._initial_admin_credentials()
    assert (user, pw, source) == ('admin', 'GoodPass9!x', 'interactive')


def test_non_tty_falls_back_to_random(monkeypatch):
    _patch_tty(monkeypatch, [], [], tty=False)
    user, pw, source = init_db._initial_admin_credentials()
    assert source == 'random'
    assert user == 'admin'
    assert pw != 'admin123' and len(pw) >= 8


def test_explicit_disable_skips_interactive(monkeypatch):
    monkeypatch.setenv('ZCBOT_NO_INTERACTIVE_SETUP', '1')
    _patch_tty(monkeypatch, ['ops'], ['MyStr0ng!Pass', 'MyStr0ng!Pass'])
    _, _, source = init_db._initial_admin_credentials()
    assert source == 'random'


def test_eof_falls_back_to_random(monkeypatch):
    monkeypatch.setattr(sys, 'stdin', _FakeTTY(True))
    monkeypatch.setattr(sys, 'stdout', _FakeTTY(True))

    def _eof(*a, **k):
        raise EOFError

    monkeypatch.setattr('builtins.input', _eof)
    user, pw, source = init_db._initial_admin_credentials()
    assert source == 'random' and user == 'admin' and pw != 'admin123'


def test_env_preset_takes_priority_over_interactive(monkeypatch):
    monkeypatch.setenv('ZCBOT_INITIAL_ADMIN_PASSWORD', 'EnvPass9!x')
    monkeypatch.setenv('ZCBOT_INITIAL_ADMIN_USERNAME', 'envadmin')
    _patch_tty(monkeypatch, ['ops'], ['MyStr0ng!Pass', 'MyStr0ng!Pass'])
    user, pw, source = init_db._initial_admin_credentials()
    assert (user, pw, source) == ('envadmin', 'EnvPass9!x', 'env')


def test_env_weak_password_or_bad_username_falls_back(monkeypatch):
    monkeypatch.setenv('ZCBOT_INITIAL_ADMIN_PASSWORD', 'admin123')
    monkeypatch.setenv('ZCBOT_INITIAL_ADMIN_USERNAME', "bad'name")
    _patch_tty(monkeypatch, [], [], tty=False)
    user, pw, source = init_db._initial_admin_credentials()
    assert source == 'random' and user == 'admin' and pw != 'admin123'


def _make_env():
    tmp = tempfile.mkdtemp(prefix='zcbot_tty_e2e_')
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
    return tmp, cfg


def test_interactive_credentials_persist_and_login(monkeypatch):
    _patch_tty(monkeypatch, ['ops'], ['MyStr0ng!Pass', 'MyStr0ng!Pass'])
    tmp, cfg = _make_env()
    try:
        fw = Framework(config_path=cfg, role='standard')
        assert getattr(fw.db, 'initial_admin_username', None) == 'ops'
        assert getattr(fw.db, 'initial_admin_password_source', None) == 'interactive'
        row = fw.db.query_one(
            'SELECT password_hash FROM admin_users WHERE username=%s', ('ops',))
        assert row and bcrypt.checkpw(b'MyStr0ng!Pass', row['password_hash'].encode('utf-8'))
        assert row['password_hash'].encode('utf-8') != auth.DEFAULT_ADMIN_PASSWORD_HASH

        client = create_web_app(fw).test_client()
        r = client.post('/api/login', json={'username': 'ops', 'password': 'MyStr0ng!Pass'})
        assert r.status_code == 200, r.get_json()
        assert r.get_json()['data'].get('source') != 'file'

        # 重启后凭据不变（交互设置的密码不会因重启丢失）
        fw2 = Framework(config_path=cfg, role='standard')
        row2 = fw2.db.query_one(
            'SELECT password_hash FROM admin_users WHERE username=%s', ('ops',))
        assert row2['password_hash'] == row['password_hash']
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
