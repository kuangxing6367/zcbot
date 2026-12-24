"""第 9 轮 P1 修复回归：鉴权故障误封、写库失败假成功、启动校验绕过、
旧 token 回写 Cookie、任务/插件启停状态与真实对象脱节、非法数值静默改默认值。

每条用例在修复前都会失败（返回码/落库状态/调度器动作断言不成立）。
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile

import pytest


@pytest.fixture(scope='module')
def env():
    from framework.api import honeypot
    from framework.api.webapp import create_web_app
    from framework.core import Framework

    tmp = tempfile.mkdtemp(prefix='zcbot_round09_')
    cfg = os.path.join(tmp, 'config.yaml')
    db_path = os.path.join(tmp, 'r09.db').replace('\\', '/')
    with open(cfg, 'w', encoding='utf-8') as f:
        f.write(
            f"database:\n  type: sqlite\n  path: {db_path}\n  password: 'x'\n"
            "log:\n  level: ERROR\n"
            "security:\n"
            "  silent_auth: false\n"
            "  whitelist_ips: []\n"
            "  human_check:\n    enabled: false\n"
            "  honeypot:\n"
            "    enabled: true\n"
            "    tarpit_ms: 0\n"
            "    blacklist: true\n"
            "    blacklist_ttl: 2\n"
            "    ban_internal_ips: true\n"
            "    ban_threshold: 3\n"
            "    ban_window: 60\n"
            "web:\n  host: 127.0.0.1\n  port: 0\n  token_timeout: 3600\n"
            "core_plugins:\n"
            "  onebot_adapter: false\n  webui: false\n  http_api: false\n"
            "  http_inject: false\n  ws_client: false\n  qq_official: false\n"
            "  telegram: false\n  discord: false\n  session: false\n"
            "  scheduler: false\n  image_renderer: false\n"
        )
    fw = Framework(config_path=cfg, role='standard')
    app = create_web_app(fw)
    honeypot.reset_stats()
    yield {'fw': fw, 'app': app, 'client': app.test_client(),
           'hp': honeypot, 'cfg': cfg, 'db_path': db_path, 'tmp': tmp}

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
    shutil.rmtree(tmp, ignore_errors=True)


def _auth(token):
    return {'Authorization': 'Bearer ' + token}


def _token(env):
    r = env['client'].post('/api/login', json={'username': 'admin', 'password': 'TestPass9!x'})
    assert r.status_code == 200, r.get_data(as_text=True)[:200]
    token = (r.get_json().get('data') or {}).get('token')
    assert token, '登录未返回 token'
    return token


# ── P1：鉴权校验故障不能当成「未登录探测」 ───────────────────

def test_token_verification_db_error_does_not_ban_admin(env, monkeypatch):
    """有效管理员的 token 校验因 DB 异常失败时，未知路径按普通 503 返回。"""
    token = _token(env)
    hp = env['hp']
    hp.reset_stats()
    hp._strikes.clear()
    db = env['fw'].db
    original = db.query_one

    def broken_query(sql, params=None):
        if 'admin_users WHERE token_hash' in sql:
            raise RuntimeError('database is locked')
        return original(sql, params)

    monkeypatch.setattr(db, 'query_one', broken_query)
    c = env['app'].test_client()   # 不带登录 Cookie，只靠 Authorization
    r = c.get('/api/r09-does-not-exist', headers=_auth(token))

    assert r.status_code == 503, (r.status_code, r.get_data(as_text=True)[:200])
    assert (r.get_json() or {}).get('code') != 0, '不能返回蜜罐伪数据的 code=0'
    s = hp.get_stats()
    assert s['total_hits'] == 0, '鉴权故障被记成攻击命中'
    assert s['blacklisted'] == 0, '故障期间管理员可能被软封禁'


# ── P1：插件源写库失败必须报错、审计记失败 ────────────────────

def test_market_sources_save_db_failure_returns_error(env, monkeypatch):
    token = _token(env)
    db = env['fw'].db
    original = db.execute

    def broken_execute(sql, params=None):
        if 'system_config' in sql and ('INSERT' in sql or 'UPDATE' in sql):
            raise RuntimeError('database is locked')
        return original(sql, params)

    monkeypatch.setattr(db, 'execute', broken_execute)
    c = env['app'].test_client()
    r = c.post('/api/plugins/market/sources',
               json={'sources': [{'name': 'r09', 'url': 'https://example.invalid'}]},
               headers=_auth(token))

    assert r.status_code in (500, 503), (r.status_code, r.get_data(as_text=True)[:200])
    assert (r.get_json() or {}).get('code') != 0, '写库失败仍然报保存成功'
    rows = db.query("SELECT result FROM audit_logs WHERE action = %s ORDER BY id DESC LIMIT 1",
                    ('update_market_sources',))
    assert rows and rows[0]['result'] == 'failure', '审计仍记为成功'


# ── P1：面板不能写入启动校验会拒绝的配置 ──────────────────────

def test_config_put_rejects_key_rejected_on_startup(env):
    import yaml

    from framework import config as fwconfig

    token = _token(env)
    c = env['app'].test_client()
    with open(env['cfg'], encoding='utf-8') as f:
        before = f.read()

    r = c.put('/api/config/yaml/security',
              json={'data': {'rate_limit': {'global_qps': 500}}}, headers=_auth(token))
    assert r.status_code == 400, (r.status_code, r.get_data(as_text=True)[:200])
    with open(env['cfg'], encoding='utf-8') as f:
        assert f.read() == before, '非法配置已经落盘，下次启动会被 ConfigValidationError 拒绝'

    ok = c.put('/api/config/yaml/security',
               json={'data': {'level': 'medium'}}, headers=_auth(token))
    assert ok.status_code == 200, ok.get_data(as_text=True)[:200]
    with open(env['cfg'], encoding='utf-8') as f:
        sec = (yaml.safe_load(f) or {}).get('security') or {}
    assert sec.get('level') == 'medium'
    errors = [i for i in fwconfig.validate_config({'security': sec})
              if getattr(i, 'level', 'warning') == 'error']
    assert not errors, f'schema 内的合法配置重启仍被拒绝: {errors}'


# ── P1：登出写库失败不能报成功、不能把旧 token 写回 Cookie ────

def test_logout_db_failure_keeps_cookie_clean_and_audits_failure(env, monkeypatch):
    token = _token(env)
    db = env['fw'].db
    original = db.execute

    def broken_execute(sql, params=None):
        if 'UPDATE admin_users SET token' in sql:
            raise RuntimeError('database is locked')
        return original(sql, params)

    monkeypatch.setattr(db, 'execute', broken_execute)
    c = env['app'].test_client()   # 不携带登录 Cookie，便于观察 Set-Cookie
    r = c.post('/api/logout', headers=_auth(token))

    assert r.status_code == 500, (r.status_code, r.get_data(as_text=True)[:200])
    assert (r.get_json() or {}).get('code') != 0
    cookies = r.headers.getlist('Set-Cookie')
    assert not any(token in v for v in cookies), f'撤销失败却把旧 token 写回: {cookies}'
    rows = db.query("SELECT result FROM audit_logs WHERE action = %s ORDER BY id DESC LIMIT 1",
                    ('logout',))
    assert rows and rows[0]['result'] == 'failure', '审计仍记为成功'


# ── P1：任务启停必须操作真实 job_id，调度失败必须暴露 ─────────

def test_toggle_task_uses_registered_job_id_and_surfaces_failure(env, monkeypatch):
    token = _token(env)
    db = env['fw'].db
    db.execute(
        "INSERT INTO tasks (plugin_name, cron_expression, handler, description, is_active) "
        "VALUES (%s, %s, %s, %s, 1)", ('r09_demo', '*/5 * * * *', 'poll', 'round09 demo'))
    row = db.query_one("SELECT id FROM tasks WHERE plugin_name = %s AND handler = %s",
                       ('r09_demo', 'poll'))
    assert row, '测试任务未落库'
    task_id = row['id']

    class FakeScheduler:
        def __init__(self):
            self.calls = []
            self.jobs = {'r09_demo:poll': True}
            self.fail = False

        def pause_task(self, job_id):
            self.calls.append(('pause', job_id))
            if self.fail:
                return False
            self.jobs.pop(job_id, None)
            return True

        def resume_task(self, job_id):
            self.calls.append(('resume', job_id))
            if self.fail:
                return False
            self.jobs[job_id] = True
            return True

    scheduler = FakeScheduler()
    monkeypatch.setitem(env['fw'].services._services, 'scheduler', scheduler)
    c = env['app'].test_client()

    r = c.post(f'/api/tasks/{task_id}/toggle', json={'is_active': False}, headers=_auth(token))
    assert r.status_code == 200, r.get_data(as_text=True)[:200]
    assert scheduler.calls == [('pause', 'r09_demo:poll')], f'job_id 拼错: {scheduler.calls}'
    assert not scheduler.jobs, '任务并没有真正暂停'
    assert db.query_one("SELECT is_active FROM tasks WHERE id = %s", (task_id,))['is_active'] == 0

    scheduler.fail = True
    r = c.post(f'/api/tasks/{task_id}/toggle', json={'is_active': True}, headers=_auth(token))
    assert r.status_code == 500, '调度器恢复失败却报成功'
    assert db.query_one("SELECT is_active FROM tasks WHERE id = %s", (task_id,))['is_active'] == 0, \
        '调度失败后 DB 状态没有回滚，界面与真实任务不一致'


# ── P1：插件加载失败不能标记 active ───────────────────────────

def test_toggle_plugin_load_failure_rolls_back_active(env, monkeypatch):
    token = _token(env)
    db = env['fw'].db
    db.execute("INSERT OR IGNORE INTO plugins (plugin_name, is_active) VALUES (%s, 1)",
               ('r09_plugin',))

    def fail_load(name, plugin_path=None):
        return False

    monkeypatch.setattr(env['fw'].plugin_loader, 'load_plugin', fail_load)
    c = env['app'].test_client()
    r = c.post('/api/plugins/r09_plugin/toggle', json={'is_active': True}, headers=_auth(token))

    assert r.status_code == 500, (r.status_code, r.get_data(as_text=True)[:200])
    assert (r.get_json() or {}).get('code') != 0
    row = db.query_one("SELECT is_active FROM plugins WHERE plugin_name = %s", ('r09_plugin',))
    assert row and row['is_active'] == 0, '加载失败却把插件标成启用'


# ── P1：非法数值不能被默认值替换后落库 ────────────────────────

def test_plugin_config_rejects_non_numeric_input_without_writing(env, monkeypatch):
    token = _token(env)
    monkeypatch.setattr(env['fw'].plugin_loader, 'read_config_schema',
                        lambda name: {'count': {'type': 'int', 'default': 7}})
    db = env['fw'].db
    c = env['app'].test_client()
    url = '/api/plugins/r09_cfg/config_schema'
    sql = ("SELECT config_value FROM plugin_configs "
           "WHERE plugin_name = %s AND config_key = %s")

    r = c.put(url, json={'count': 'abc'}, headers=_auth(token))
    assert r.status_code == 400, (r.status_code, r.get_data(as_text=True)[:200])
    assert 'count' in (r.get_json() or {}).get('msg', ''), '错误响应没有点名字段'
    assert db.query_one(sql, ('r09_cfg', 'count')) is None, '非法输入被默认值替换后写库'

    ok = c.put(url, json={'count': '5'}, headers=_auth(token))
    assert ok.status_code == 200, ok.get_data(as_text=True)[:200]
    row = db.query_one(sql, ('r09_cfg', 'count'))
    assert row and json.loads(row['config_value']) == 5, row
