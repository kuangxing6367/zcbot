"""第 11 轮 P1 修复回归：请求体上限、登录状态表上限、蜜罐路径截断、
分页下界、指标方法标签、日志行数上限、SSE 结束哨兵、纯 API 模式停机。

每条用例断言修复前不成立的可观察行为；测试只写 tmp_path，不碰真实配置、
VERSION 或工作目录，也不启动真实端口监听。
"""
from __future__ import annotations

import functools
import os
import queue as std_queue
import socket
import sys
import threading
import time
from types import SimpleNamespace

import pytest
from flask import Flask, jsonify, request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from framework.api import (
    aiwriter,
    auth,
    framework_ops,
    honeypot,
    logs,
    observability,
    stats,
    webserver,
)
from framework.api.webapp import create_web_app
from framework.core import Framework
from framework.terminal import cmd_core, terminal_commands
from framework.terminal.context import capture_stdout


def _pass_auth():
    def decorate(fn):
        @functools.wraps(fn)
        def wrapped(*args, **kwargs):
            request.admin = {'id': 1, 'username': 'tester', 'role': 'super'}
            return fn(*args, **kwargs)
        return wrapped
    return decorate


@pytest.fixture
def web_env(tmp_path):
    """真实 Framework + Flask test_client：安全等级 off 但显式打开蜜罐兜底。"""
    cfg = tmp_path / 'config.yaml'
    db_path = (tmp_path / 'r11.db').as_posix()
    cfg.write_text(
        f"database:\n  type: sqlite\n  path: {db_path}\n"
        "log:\n  level: ERROR\n"
        "security:\n"
        "  level: 'off'\n"
        "  silent_auth: false\n"
        "  human_check:\n    enabled: false\n"
        "  honeypot:\n"
        "    enabled: true\n"
        "    unknown_api_decoy: true\n"
        "    canary: true\n"
        "    blacklist: false\n"
        "    tarpit_ms: 0\n"
        "    evasion_detect: false\n"
        "    fake_404: false\n"
        "web:\n  host: 127.0.0.1\n  port: 0\n  max_body_bytes: 1024\n"
        "core_plugins:\n"
        "  onebot_adapter: false\n  webui: false\n  http_api: false\n"
        "  http_inject: false\n  ws_client: false\n  qq_official: false\n"
        "  telegram: false\n  discord: false\n  session: false\n"
        "  scheduler: false\n  image_renderer: false\n",
        encoding='utf-8')
    fw = Framework(config_path=str(cfg), role='standard')
    app = create_web_app(fw)
    yield {'app': app, 'client': app.test_client(), 'fw': fw}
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


# ── 1. 未认证大请求体在鉴权 / 蜜罐读取前被挡住 ──────────────────────

def test_oversized_body_rejected_before_login_or_honeypot_reads_it(web_env):
    client = web_env['client']
    assert web_env['app'].config['MAX_CONTENT_LENGTH'] == 1024

    before = honeypot.get_stats()['total_hits']
    login = client.post('/api/login', data=b'x' * 2048,
                        content_type='application/json')
    assert login.status_code == 413, login.get_data(as_text=True)[:200]

    fallback = client.post('/api/__r11_oversized__', data=b'x' * 2048,
                           content_type='text/plain')
    assert fallback.status_code == 413
    assert honeypot.get_stats()['total_hits'] == before, \
        '大 body 已经进入蜜罐命中链'


# ── 2. 登录状态表按 username 无界增长 ────────────────────────────────

def test_login_state_tables_bounded_across_unique_usernames(monkeypatch):
    fresh = [{}, {}, {}, {}, {}]
    for name, mapping in zip(
            ('_LOGIN_SEQUENCES', '_LOGIN_ACCOUNT_LOCKS', '_LOGIN_INFLIGHT',
             '_LOGIN_CANDIDATES', '_LOGIN_LAST_SEEN'), fresh, strict=False):
        monkeypatch.setattr(auth, name, mapping, raising=False)
    monkeypatch.setattr(auth, '_MAX_LOGIN_KEYS', 40, raising=False)

    app = Flask('r11_auth')

    @app.route('/api/login', methods=['POST'])
    @auth._track_login_attempt
    def _login(_login_key='', _login_seq=0):
        return jsonify({'key': _login_key})

    client = app.test_client()
    for i in range(80):
        kwargs = {'username': f'u{i}'}
        if i == 79:
            kwargs['username'] = 'u' * 500
        resp = client.post('/api/login', json=kwargs)
        assert resp.status_code == 200

    for mapping in fresh:
        assert len(mapping) <= 40, f'登录状态表无界增长: {len(mapping)}'
    assert all(len(key) <= 128 for key in fresh[0]), '超长用户名状态键未定长'


# ── 3. 蜜罐把超长路径原样存进缓存 / 审计 / 统计 ──────────────────────

def test_honeypot_truncates_long_path_in_cache_stats_and_audit():
    from framework.api import honeypot as hp

    hp.reset_stats()
    hp._canary_index.clear()
    audits = []

    app = Flask('r11_honeypot')

    ctx = SimpleNamespace(
        app=app,
        framework=SimpleNamespace(config={'security': {
            'level': 'off',
            'honeypot': {
                'enabled': True,
                'unknown_api_decoy': True,
                'canary': True,
                'blacklist': False,
                'tarpit_ms': 0,
                'evasion_detect': False,
                'fake_404': False,
            },
        }}),
        dual_auth=SimpleNamespace(
            is_whitelisted=lambda ip: False, is_internal=lambda ip: False),
        get_client_ip=lambda: '127.0.0.1',
        audit_log=lambda *a, **k: audits.append(a),
        _extract_token=lambda req: None,
        _verify_token=lambda token: False)
    hp.register(ctx)
    long_path = '/api/' + 'p' * 2000
    resp = app.test_client().get(long_path)
    assert resp.status_code in (200, 404)

    assert len(audits) == 1, '蜜罐没有写审计'
    detail = audits[0][5]
    assert len(detail['path']) <= 512, f"审计详情路径未截断: {len(detail['path'])}"
    assert all(len(k) <= 512 for k in hp._stats['by_path']), '统计键未截断'
    assert hp._canary_index, 'canary 未登记'
    cached = next(iter(hp._canary_index.values()))
    assert len(cached['path']) <= 512, 'canary 索引路径未截断'

    hp.reset_stats()
    hp._canary_index.clear()


# ── 4. 分页上限被负数绕过 ────────────────────────────────────────────

def test_negative_page_sizes_cannot_bypass_sql_limits():
    app = Flask('r11_limits')

    class _Db:
        def __init__(self):
            self.params = []

        def query(self, sql, params=None):
            self.params.append(params)
            return []

        def query_one(self, sql, params=None):
            return {'cnt': 0}

    db = _Db()
    auth_decorator = _pass_auth()
    logs_ctx = SimpleNamespace(
        app=app, db=db, require_auth=auth_decorator, require_super=auth_decorator,
        audit_log=lambda *a, **k: None, log_broker=SimpleNamespace(get_logs=lambda **k: []),
        _extract_token=lambda req: None, _verify_token=lambda token: None)
    stats_ctx = SimpleNamespace(
        app=app, db=db, framework=SimpleNamespace(config={}),
        require_auth=auth_decorator, _project_root=lambda: '')
    logs.register(logs_ctx)
    stats.register(stats_ctx)
    client = app.test_client()

    for value in (-1, 0):
        r = client.get(f'/api/audit_logs?size={value}')
        assert r.status_code == 200
        assert r.get_json()['size'] >= 1
    assert db.params[0][0] >= 1 and db.params[1][0] >= 1, 'LIMIT 参数仍为负数'

    r = client.get('/api/stats/commands?top=-1')
    assert r.status_code == 200
    assert db.params[-1][0] >= 1, '命令统计 LIMIT 参数仍为负数'


# ── 5. 请求指标按任意方法名无界建键 ──────────────────────────────────

def test_unknown_http_methods_collapse_into_one_metric_label():
    app = Flask('r11_metrics')

    @app.route('/r11-probe', methods=['GET', 'POST'])
    def _r11_probe():
        return 'ok'

    ctx = SimpleNamespace(
        app=app,
        framework=SimpleNamespace(config={'observability': {
            'health': False, 'metrics': True, 'metrics_token': 'x'}}))
    observability.register(ctx)

    with observability._REQ_LOCK:
        observability._REQ_COUNTS.clear()
    try:
        client = app.test_client()
        for i in range(40):
            assert client.open('/r11-probe', method=f'METHOD_{i}').status_code in (200, 405)
        with observability._REQ_LOCK:
            counts = dict(observability._REQ_COUNTS)
        assert sum(counts.values()) == 40
        assert len(counts) <= 10, f'指标键随方法名增长: {len(counts)}'
        assert any(method == 'OTHER' for method, _status in counts), \
            '未知方法没有并入固定标签'
    finally:
        with observability._REQ_LOCK:
            observability._REQ_COUNTS.clear()


# ── 6. Web 终端 log 命令单请求读完整日志 ───────────────────────────

def test_terminal_log_command_caps_lines_in_cli_and_web(tmp_path, monkeypatch):
    log_file = tmp_path / 'zcbot.log'
    log_file.write_text(''.join(f'line-{i}\n' for i in range(2000)), encoding='utf-8')
    fake_fw = SimpleNamespace(config={'log': {'file': str(log_file)}})
    cmd_core.register(fake_fw)

    with capture_stdout() as buf:
        terminal_commands.get('log')('999999999')
    printed = buf.getvalue().splitlines()
    assert len(printed) <= cmd_core.MAX_LOG_LINES + 3, \
        f'单条命令打印了整个日志: {len(printed)} 行'

    app = Flask('r11_ops')
    auth_decorator = _pass_auth()
    ctx = SimpleNamespace(
        app=app, framework=SimpleNamespace(config={}, stop=lambda: None),
        require_auth=auth_decorator, require_super=auth_decorator,
        audit_log=lambda *a, **k: None, get_client_ip=lambda: '127.0.0.1',
        _project_root=lambda: str(tmp_path),
        _get_framework_local_version=lambda: 'v0',
        _check_public_rate=lambda ip: True,
        db=None, _install_new_requirements=lambda: None,
        _parse_version_tuple=lambda v: (1,),
        _latest_release_tag=lambda repo: 'v1',
        _download_zip_file=lambda urls: None,
        _github_url_candidates=lambda url: [url])
    framework_ops.register(ctx)

    called = []

    def handler(args):
        called.append(args)

    with monkeypatch.context() as m:
        m.setattr(terminal_commands, 'get', lambda name: handler)
        resp = app.test_client().post('/api/terminal/exec',
                                      json={'command': 'log 999999999'})
    assert resp.status_code == 400, resp.get_data(as_text=True)[:200]
    assert not called, '超限 log 仍然进入 handler'


# ── 7. 队列满时 SSE 丢哨兵，永不结束 ─────────────────────────────────

class _FloodSvc:
    last_change_id = None

    def active_session(self):
        return 'terminal'

    def model_name(self):
        return 'fake'

    def run(self, text, on_event=None, session=None, should_stop=None):
        emit = on_event or (lambda *a: None)
        for i in range(60):
            emit('text', str(i))
        return 'done'

    def config(self):
        return {}

    def configure(self, patch):
        return True, patch


def test_full_queue_still_delivers_sse_sentinel_and_releases_job(
        monkeypatch):
    real_queue = std_queue.Queue
    monkeypatch.setattr(aiwriter.queue, 'Queue', lambda maxsize=0: real_queue(8))
    with aiwriter._JOBS_LOCK:
        aiwriter._JOBS.clear()

    app = Flask('r11_aiwriter')

    def require_super(fn):
        @functools.wraps(fn)
        def wrapped(*args, **kwargs):
            request.admin = {'id': 1, 'username': 'admin', 'role': 'super'}
            return fn(*args, **kwargs)
        return wrapped

    ctx = SimpleNamespace(
        app=app, framework=SimpleNamespace(services={'aiwriter': _FloodSvc()}),
        require_super=require_super, audit_log=lambda *a, **k: None)
    aiwriter.register(ctx)

    with app.test_request_context('/api/aiwriter/chat/stream', method='POST',
                                  json={'text': 'x', 'session': 'r11-session'}):
        resp = app.view_functions['aiwriter_chat_stream']()

    key = 'r11-session'
    job = aiwriter._JOBS.get(key)
    assert job is not None, '任务没有登记'
    deadline = time.monotonic() + 3
    while not (job.get('done') and job['done'].is_set()) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert job.get('done') and job['done'].is_set(), 'worker 结束状态没有同步'

    stream = resp.response
    delivered = 0
    finished = False
    for _ in range(120):
        try:
            next(stream)
            delivered += 1
        except StopIteration:
            finished = True
            break
    assert delivered > 0 and finished, '队列满后 SSE 没有收到结束哨兵'
    assert key not in aiwriter._JOBS, '流结束后任务记录没有回收'

    status = app.test_client().get('/api/aiwriter/chat/status?session=' + key)
    assert status.get_json()['data']['running'] is False


# ── 8. 纯 API 模式 stop() 不关闭监听器 ───────────────────────────────

def test_api_only_stop_releases_port_for_restart(monkeypatch):
    srv = webserver.WebServer.__new__(webserver.WebServer)
    sock = socket.socket()
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
    sock.close()

    srv.app = Flask('r11_webserver')
    srv.host = '127.0.0.1'
    srv.port = port
    srv.api_port = 0
    srv.api_listen = port
    srv.split_ports = False
    srv.api_only = True
    srv.ssl_context = None
    srv.scheme = 'http'
    srv.framework = None
    srv._thread = None
    srv._server = None
    srv._api_thread = None
    srv._api_server = None
    srv._running = False

    class _FakeWaitress:
        bound = set()

        def __init__(self, app, host=None, port=None, threads=None, ident=None):
            if port in _FakeWaitress.bound:
                raise OSError('Address already in use')
            _FakeWaitress.bound.add(port)
            self.port = port
            self.started = threading.Event()
            self.stopped = threading.Event()
            self.closed = False

        def run(self):
            self.started.set()
            self.stopped.wait(2)

        def close(self):
            self.closed = True
            _FakeWaitress.bound.discard(self.port)
            self.stopped.set()

    fake_module = SimpleNamespace(create_server=_FakeWaitress)
    monkeypatch.setitem(sys.modules, 'waitress.server', fake_module)
    try:
        srv.start()
        first = srv._api_server
        first_thread = srv._api_thread
        assert first is not None and first.started.wait(2)
        srv.stop()
        assert first.closed, '纯 API 模式 stop() 没有关闭监听器'
        assert first_thread is not None and not first_thread.is_alive(), \
            'API 线程没有回收'

        srv.start()
        second = srv._api_server
        assert second is not None and second is not first
        assert second.started.wait(2), '重启后端口仍被占用'
    finally:
        srv.stop()
