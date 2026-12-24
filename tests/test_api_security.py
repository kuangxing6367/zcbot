"""framework/api 安全面真实 HTTP 行为回归测试。

与 tests/test_security_hardening.py（源码字符串匹配）互补：本文件验证
「运行期防护真的生效」，而不是「源码里写了防护字符串」。

覆盖 v1.7.3 七项安全加固中最关键的运行时行为：
  · 认证绕过防护：无 token 一律 401
  · /api/db 敏感表（admin_users/api_tokens）对普通管理员隐藏 + schema/rows 403
  · 高危操作（/api/security/*、/api/plugins/upload 等）收紧为 super
  · 登录失败文案统一（防用户名枚举）
  · 数据库文件下载对普通管理员 403

注意：本测试验证的是「应用层」401/403 鉴权契约（认证是否生效、角色隔离是否生效）。
框架默认安全档位为 medium，其中 silent_auth 与 human_check 会让未携带通行票据 /
认证失败的请求被「静默丢弃」为 444（nginx 约定，扫描器拿不到任何反馈）——那是
网络层防护，由 tests/smoke_webui_security.py 另测。为避免两种语义混淆，本 fixture
显式关闭两项主动防御（silent_auth / human_check），从而稳定断言 401/403 行为。

⚠️ 不要用 `security.level: off` 来关闭：YAML 会把 `off` 解析成布尔 False，
normalize_level(False) 得不到合法档位会回落为默认 medium（仍静默丢弃），导致本测试
继续拿到 444。故这里走「逐键显式覆盖」：`silent_auth: false` + `human_check.enabled: false`。

实现说明：用真实 Framework（SQLite，全新临时库，core_plugins 全关）初始化，
仅 Framework() 不 start()，避免拉起网络/等待线程（CI 友好）；init_db 在建表时
会插入默认 admin/super 账号（admin/TestPass9!x），本测试再插入一个普通管理员与一个
被禁用管理员用于对比。create_web_app(fw) 构建完整 Flask 路由后用 test_client 发请求。

运行：pytest tests/test_api_security.py  （或 python tests/test_api_security.py）
"""
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import bcrypt
import pytest

from framework.api.webapp import create_web_app
from framework.core import Framework


def _write_config(tmp):
    cfg = os.path.join(tmp, 'config.yaml')
    db = os.path.join(tmp, 'sec_test.db').replace('\\', '/')
    with open(cfg, 'w', encoding='utf-8') as f:
        f.write(
            f"database:\n  type: sqlite\n  path: {db}\n"
            "plugin:\n  heartbeat_interval: 60\n"
            "log:\n  level: ERROR\n"
            # 关闭主动防御（silent_auth / human_check 默认会把未认证请求静默丢弃为 444），
            # 让本测试稳定断言「应用层」401/403 鉴权契约；444 静默逻辑另由 smoke 测试覆盖。
            # 注意：用 security.level: off 不行——YAML 会把 off 解析成布尔 False 并回落 medium。
            "security:\n  silent_auth: false\n  human_check:\n    enabled: false\n"
            "web:\n  host: 127.0.0.1\n  port: 0\n"
            "core_plugins:\n"
            "  onebot_adapter: false\n  webui: false\n  http_api: false\n"
            "  http_inject: false\n  ws_client: false\n  qq_official: false\n"
            "  telegram: false\n  discord: false\n  session: false\n"
            "  scheduler: false\n  image_renderer: false\n"
        )
    return cfg, db


@pytest.fixture(scope='module')
def env():
    tmp = tempfile.mkdtemp(prefix='zcbot_api_sec_')
    cfg, db_path = _write_config(tmp)
    fw = Framework(config_path=cfg, role='standard')
    # 仅初始化，不 start()，避免拉起网络/等待线程（CI 友好）

    pw = bcrypt.hashpw(b'TestPass9!x', bcrypt.gensalt(12)).decode('utf-8')
    for uname, active in (('normaladmin', 1), ('disabledadmin', 0)):
        try:
            fw.db.execute(
                "INSERT INTO admin_users (username, password_hash, role, is_active) "
                "VALUES (%s, %s, 'admin', %s)",
                (uname, pw, active),
            )
        except Exception:
            # 全新库理论上不会已存在，忽略即可
            pass

    app = create_web_app(fw)
    client = app.test_client()

    data = {'fw': fw, 'client': client, 'db_path': db_path, 'tmp': tmp}
    yield data

    # teardown：释放线程池 + 清理临时库与目录
    try:
        fw._db_executor.shutdown(wait=False)
    except Exception:
        pass
    for p in (db_path, db_path + '-wal', db_path + '-shm'):
        try:
            os.remove(p)
        except OSError:
            pass
    shutil.rmtree(tmp, ignore_errors=True)


def _login(client, username, password):
    r = client.post('/api/login', json={'username': username, 'password': password})
    if r.status_code == 200:
        return r.get_json().get('data', {}).get('token')
    return None


def test_auth_required_without_token(env):
    c = env['client']
    assert c.get('/api/db/tables').status_code == 401
    assert c.get('/api/me').status_code == 401


def test_sensitive_tables_hidden_for_normal_admin(env):
    c = env['client']
    super_token = _login(c, 'admin', 'TestPass9!x')
    normal_token = _login(c, 'normaladmin', 'TestPass9!x')
    assert super_token and normal_token

    r_super = c.get('/api/db/tables', headers={'Authorization': f'Bearer {super_token}'})
    r_normal = c.get('/api/db/tables', headers={'Authorization': f'Bearer {normal_token}'})
    assert r_super.status_code == 200
    assert r_normal.status_code == 200

    names_super = {t['name'] for t in r_super.get_json()['data']}
    names_normal = {t['name'] for t in r_normal.get_json()['data']}
    assert 'admin_users' in names_super and 'api_tokens' in names_super
    assert 'admin_users' not in names_normal and 'api_tokens' not in names_normal


def test_sensitive_table_schema_403_for_normal_admin(env):
    c = env['client']
    super_token = _login(c, 'admin', 'TestPass9!x')
    normal_token = _login(c, 'normaladmin', 'TestPass9!x')

    r = c.get('/api/db/tables/admin_users/schema',
              headers={'Authorization': f'Bearer {normal_token}'})
    assert r.status_code == 403
    r = c.get('/api/db/tables/admin_users/schema',
              headers={'Authorization': f'Bearer {super_token}'})
    assert r.status_code == 200


def test_sensitive_table_rows_403_for_normal_admin(env):
    c = env['client']
    super_token = _login(c, 'admin', 'TestPass9!x')
    normal_token = _login(c, 'normaladmin', 'TestPass9!x')

    r = c.get('/api/db/tables/api_tokens/rows',
              headers={'Authorization': f'Bearer {normal_token}'})
    assert r.status_code == 403
    r = c.get('/api/db/tables/api_tokens/rows',
              headers={'Authorization': f'Bearer {super_token}'})
    assert r.status_code == 200


def test_login_message_uniform(env):
    c = env['client']
    # 不存在用户
    r = c.post('/api/login', json={'username': 'ghost', 'password': 'whatever'})
    assert r.status_code == 401
    assert r.get_json()['msg'] == '用户名或密码错误'
    # 禁用账号（文案一致，防枚举）
    r = c.post('/api/login', json={'username': 'disabledadmin', 'password': 'TestPass9!x'})
    assert r.status_code == 401
    assert r.get_json()['msg'] == '用户名或密码错误'
    # 正确凭证
    r = c.post('/api/login', json={'username': 'admin', 'password': 'TestPass9!x'})
    assert r.status_code == 200
    assert len(r.get_json()['data']['token']) == 2048


def test_super_only_endpoints(env):
    c = env['client']
    super_token = _login(c, 'admin', 'TestPass9!x')
    normal_token = _login(c, 'normaladmin', 'TestPass9!x')

    # 高危只读接口：普通管理员 403，super 200
    r = c.get('/api/security/blacklist',
              headers={'Authorization': f'Bearer {normal_token}'})
    assert r.status_code == 403
    r = c.get('/api/security/blacklist',
              headers={'Authorization': f'Bearer {super_token}'})
    assert r.status_code == 200

    # 高危写操作：插件上传收紧为 super（普通管理员被装饰器拦截 403）
    r = c.post('/api/plugins/upload',
               headers={'Authorization': f'Bearer {normal_token}'})
    assert r.status_code == 403
    r = c.post('/api/plugins/upload',
               headers={'Authorization': f'Bearer {super_token}'})
    # super 进入函数体（无文件 → 400 缺文件），核心是被装饰器放行 ≠ 403
    assert r.status_code != 403


def test_db_file_download_blocked_for_normal_admin(env):
    c = env['client']
    super_token = _login(c, 'admin', 'TestPass9!x')
    normal_token = _login(c, 'normaladmin', 'TestPass9!x')

    target = os.path.join(ROOT, '_sec_dl_tmp.db')
    responses = []
    try:
        with open(target, 'wb') as f:
            f.write(b'SQLite format 3\x00')
        path = os.path.abspath(target)

        r = c.get(f'/api/files/download?path={path}',
                  headers={'Authorization': f'Bearer {normal_token}'})
        responses.append(r)
        assert r.status_code == 403
        r = c.get(f'/api/files/download?path={path}',
                  headers={'Authorization': f'Bearer {super_token}'})
        responses.append(r)
        assert r.status_code == 200
    finally:
        # send_file 的 direct_passthrough 会一直持有文件句柄：Windows 上不先
        # 关响应就 os.remove 会抛 PermissionError。旧代码 except OSError:pass
        # 把它吞掉，每跑一轮就留一个 16 字节残留，guard_workspace 本地变红。
        for resp in responses:
            try:
                resp.close()
            except Exception:
                pass
        try:
            os.remove(target)
        except FileNotFoundError:
            pass
        # 清理契约显性化：残留由本用例负责，不再靠事后护栏发现。
        assert not os.path.exists(target), '测试临时库未清理干净'


def test_audit_logs_requires_super(env):
    """审计日志只给 super：普通管理员登录后可访问其它接口，但读不到审计表。"""
    c = env['client']
    super_token = _login(c, 'admin', 'TestPass9!x')
    normal_token = _login(c, 'normaladmin', 'TestPass9!x')
    assert super_token and normal_token

    assert c.get('/api/audit_logs').status_code in (401, 403)
    r_normal = c.get('/api/audit_logs',
                     headers={'Authorization': f'Bearer {normal_token}'})
    assert r_normal.status_code == 403
    r_super = c.get('/api/audit_logs',
                    headers={'Authorization': f'Bearer {super_token}'})
    assert r_super.status_code == 200
    assert 'audit_logs' not in (r_normal.get_json() or {})


def test_audit_table_hidden_from_normal_admin(env):
    """审计表与 admin_users / api_tokens 同级：普通管理员连表名都看不到。"""
    c = env['client']
    super_token = _login(c, 'admin', 'TestPass9!x')
    normal_token = _login(c, 'normaladmin', 'TestPass9!x')

    names_super = {t['name'] for t in c.get(
        '/api/db/tables', headers={'Authorization': f'Bearer {super_token}'}
    ).get_json()['data']}
    names_normal = {t['name'] for t in c.get(
        '/api/db/tables', headers={'Authorization': f'Bearer {normal_token}'}
    ).get_json()['data']}
    assert 'audit_logs' in names_super
    assert 'audit_logs' not in names_normal

    hdr = {'Authorization': f'Bearer {normal_token}'}
    assert c.get('/api/db/tables/audit_logs/schema', headers=hdr).status_code == 403
    assert c.get('/api/db/tables/audit_logs/rows', headers=hdr).status_code == 403


def test_audit_table_cannot_be_changed_by_raw_sql(env):
    """即使是 super，raw SQL 也不能删改或插入审计记录。"""
    c = env['client']
    token = _login(c, 'admin', 'TestPass9!x')
    hdr = {'Authorization': f'Bearer {token}'}
    for sql in (
        'DELETE FROM audit_logs',
        "UPDATE audit_logs SET result='success'",
        'DROP TABLE audit_logs',
        'TRUNCATE TABLE audit_logs',
        "INSERT INTO audit_logs (action) VALUES ('forged')",
        'WITH x AS (SELECT 1) DELETE FROM audit_logs',
    ):
        r = c.post('/api/db/query', json={'sql': sql, 'write': True}, headers=hdr)
        assert r.status_code == 403, (sql, r.status_code, r.get_json())
        assert 'append' in (r.get_json() or {}).get('msg', '') or '审计' in (r.get_json() or {}).get('msg', '')

    # 只读查询不受影响；字符串字面量里的 delete 不是破坏性动词。
    for sql in (
        'SELECT COUNT(*) AS c FROM audit_logs',
        "SELECT * FROM audit_logs WHERE action='delete'",
    ):
        r = c.post('/api/db/query', json={'sql': sql}, headers=hdr)
        assert r.status_code == 200, (sql, r.get_json())


if __name__ == '__main__':
    import pytest as _pytest
    _pytest.main([__file__, '-v', '-o', 'asyncio_mode=auto'])
