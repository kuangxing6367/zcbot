"""第 32 轮 P1 修复回归：应急管理员密码哈希与登录限速。

两条用例分别锁住：
1. 应急凭据落盘的是带盐 bcrypt 哈希，不是纯 SHA256 摘要；
2. /api/login 在短时间内重复失败后会返回 429，不再无限重试。

两条在 findings 描述的旧实现（纯 sha256 摘要、登录流程无 gate）上都无法成立。
"""
import os
import re
import shutil
import sys
import tempfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from framework.api import emergency_admin
from framework.api.webapp import create_web_app
from framework.core import Framework

_BCRYPT_PREFIX = re.compile(r'^\$2[aby]\$')
_SHA256_HEX = re.compile(r'^[0-9a-f]{64}$')


def test_emergency_password_hash_is_bcrypt_not_plain_sha256(tmp_path):
    """修复前：密码被 hashlib.sha256 直接求摘要落盘（64 位十六进制）。"""
    base = str(tmp_path)
    cfg, password = emergency_admin.ensure_config(base, announce=False)
    saved = emergency_admin.load_config(base)

    digests = [saved['password_hash']]
    digests.extend(a['password_hash'] for a in saved['admins'])
    assert digests, '配置里没有密码哈希'
    for digest in digests:
        assert _BCRYPT_PREFIX.match(digest), f'不是 bcrypt 哈希: {digest!r}'
        assert not _SHA256_HEX.match(digest), f'落盘仍是纯 SHA256 摘要: {digest!r}'
    assert emergency_admin.verify_password(cfg['username'], password, base=base)


def test_reset_and_add_admin_store_salted_hash(tmp_path):
    """改存与新增加急账号也必须走带盐哈希，不能退回明文/纯哈希。"""
    base = str(tmp_path)
    cfg, _ = emergency_admin.ensure_config(base, announce=False)

    _, new_password = emergency_admin.reset_password(
        base, announce=False, username=cfg['username'])
    assert _BCRYPT_PREFIX.match(emergency_admin.load_config(base)['password_hash'])
    assert emergency_admin.verify_password(cfg['username'], new_password, base=base)

    emergency_admin.add_admin('r32_second', 's3cur3-pass!', base=base)
    saved = emergency_admin.load_config(base)
    entry = next(a for a in saved['admins'] if a['username'] == 'r32_second')
    assert _BCRYPT_PREFIX.match(entry['password_hash'])
    assert emergency_admin.verify_password('r32_second', 's3cur3-pass!', base=base)


@pytest.fixture
def login_env():
    tmp = tempfile.mkdtemp(prefix='zcbot_r32_')
    cfg = os.path.join(tmp, 'config.yaml')
    db_path = os.path.join(tmp, 'r32.db').replace('\\', '/')
    with open(cfg, 'w', encoding='utf-8') as f:
        f.write(
            f"database:\n  type: sqlite\n  path: {db_path}\n"
            "plugin:\n  heartbeat_interval: 60\n"
            "log:\n  level: ERROR\n"
            "security:\n  silent_auth: false\n  human_check:\n    enabled: false\n"
            "web:\n  host: 127.0.0.1\n  port: 0\n"
            "core_plugins:\n"
            "  onebot_adapter: false\n  webui: false\n  http_api: false\n"
            "  http_inject: false\n  ws_client: false\n  qq_official: false\n"
            "  telegram: false\n  discord: false\n  session: false\n"
            "  scheduler: false\n  image_renderer: false\n"
        )
    fw = Framework(config_path=cfg, role='standard')
    client = create_web_app(fw).test_client()
    yield fw, client
    try:
        fw._db_executor.shutdown(wait=False)
    except Exception:
        pass
    for path in (db_path, db_path + '-wal', db_path + '-shm'):
        try:
            os.remove(path)
        except OSError:
            pass
    shutil.rmtree(tmp, ignore_errors=True)


def test_login_rate_limit_blocks_repeated_failures(login_env):
    """修复前：登录流程不查限速闸门，同一 IP 可无限次重试。"""
    _, client = login_env
    ip = '10.32.7.9'
    codes = []
    for _ in range(6):
        resp = client.post(
            '/api/login',
            json={'username': 'r32_no_such_user', 'password': 'wrong'},
            environ_overrides={'REMOTE_ADDR': ip},
        )
        codes.append(resp.status_code)

    assert codes[:5] == [401] * 5, codes
    assert codes[5] == 429, codes
    assert resp.get_json().get('code') == 429, resp.get_json()
