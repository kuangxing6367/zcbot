"""第 10 轮 P1 修复回归：配置写盘竞态、登录限速竞态、同账号登录覆盖、
同 IP 握手互相作废、插件备份目录撞名、源码更新交错、stdout 串写、失败 IP 无界。

每条用例断言的是修复前不成立的可观察行为（丢配置 / 超限放行 / 旧凭据假成功 /
444 / 备份嵌套 / 混合版本 / 输出串写 / 内存无界）。测试只写 tmp_path，
不碰真实 VERSION、config.yaml 或工作目录。
"""
from __future__ import annotations

import functools
import os
import sys
import tempfile
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
import yaml
from flask import Flask, request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from framework.api import app_helpers, auth, framework_update, plugin_market
from framework.api import session_tokens as st
from framework.api.webapp import create_web_app
from framework.core import Framework
from framework.terminal import terminal_commands
from framework.terminal.context import capture_stdout


@pytest.fixture
def env(tmp_path):
    """真实 Framework + Flask test_client，配置/数据库全部落在 tmp_path。"""
    cfg = tmp_path / 'config.yaml'
    db_path = (tmp_path / 'r10.db').as_posix()
    cfg.write_text(
        f"database:\n  type: sqlite\n  path: {db_path}\n"
        "log:\n  level: ERROR\n"
        "security:\n  silent_auth: false\n  human_check:\n    enabled: false\n"
        "web:\n  host: 127.0.0.1\n  port: 0\n  token_timeout: 3600\n"
        "core_plugins:\n"
        "  onebot_adapter: false\n  webui: false\n  http_api: false\n"
        "  http_inject: false\n  ws_client: false\n  qq_official: false\n"
        "  telegram: false\n  discord: false\n  session: false\n"
        "  scheduler: false\n  image_renderer: false\n",
        encoding='utf-8')
    fw = Framework(config_path=str(cfg), role='standard')
    app = create_web_app(fw)
    yield {'fw': fw, 'app': app, 'client': app.test_client(),
           'cfg': cfg, 'db_path': db_path, 'tmp': str(tmp_path)}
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


def _pass_auth():
    """最小 ctx 用的放行鉴权：把 request.admin 填好再进 handler。"""
    def decorate(fn):
        @functools.wraps(fn)
        def wrapped(*args, **kwargs):
            request.admin = {'id': 1, 'username': 'tester', 'role': 'super'}
            return fn(*args, **kwargs)
        return wrapped
    return decorate


# ── 1. config.yaml 读-改-写串行 + 原子替换 ─────────────────────

def test_config_sections_survive_concurrent_writes_and_use_atomic_replace(
        tmp_path, monkeypatch):
    """两个线程并发改不同段，两段都要在盘上；写盘必须走 os.replace。"""
    cfg = tmp_path / 'config.yaml'
    cfg.write_text("onebot:\n  enabled: false\ndatabase:\n  type: sqlite\n",
                   encoding='utf-8')
    fw = SimpleNamespace(config={'database': {'type': 'sqlite'}}, config_path=str(cfg))
    update = app_helpers.make_app_helpers(fw, None, str(tmp_path / 'plugins'))[
        '_update_yaml_section']

    # 两次读段在屏障处对齐：旧实现两段都基于同一份旧 lines 写回，先写的段必丢。
    barrier = threading.Barrier(2)
    real_load = app_helpers.yaml.safe_load

    def sync_load(doc):
        try:
            barrier.wait(timeout=0.2)
        except threading.BrokenBarrierError:
            pass
        return real_load(doc)

    monkeypatch.setattr(app_helpers.yaml, 'safe_load', sync_load)
    real_replace = os.replace
    replaced = []

    def counted_replace(src, dst):
        replaced.append(dst)
        return real_replace(src, dst)

    monkeypatch.setattr(os, 'replace', counted_replace)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(
            lambda pair: update(pair[0], {pair[1]: True}),
            [('onebot', 'probe_a'), ('database', 'probe_b')]))

    assert results == [True, True]
    doc = real_load(cfg.read_text(encoding='utf-8'))
    assert doc['onebot'].get('probe_a') is True, '并发写把 onebot 段按旧内容写回了'
    assert doc['database'].get('probe_b') is True, '并发写把 database 段按旧内容写回了'
    assert len(replaced) == 2, '没有用同目录临时文件 + os.replace 原子落盘'
    assert not list(tmp_path.glob('.config.yaml.*')), '临时文件没清理干净'


# ── 2. 登录失败限速检查与记账原子化 ─────────────────────────────

def test_concurrent_bad_logins_only_first_five_reach_password_check(env):
    """同 IP 20 个并发错误密码登录：只有前 5 个进密码校验，其余 429。"""
    n = 20
    barrier = threading.Barrier(n)

    def attempt(_):
        client = env['app'].test_client()
        barrier.wait(timeout=10)
        r = client.post('/api/login', json={'username': 'nobody', 'password': 'wrong'})
        return r.status_code

    with ThreadPoolExecutor(max_workers=n) as pool:
        statuses = list(pool.map(attempt, range(n)))

    assert statuses.count(401) == n - 15, f'并发绕过了登录限速: {statuses}'
    assert statuses.count(429) == 15, f'超限请求没有被 429 拦住: {statuses}'


# ── 3. 同账号并发登录不返回已失效凭据 ───────────────────────────

def test_concurrent_login_never_returns_overwritten_token(env, monkeypatch):
    """两次同账号登录只有一个成功；先写入的 token 不能以成功响应返回。"""
    barrier = threading.Barrier(2)
    real_checkpw = auth.bcrypt.checkpw

    def sync_checkpw(pw, stored):
        try:
            barrier.wait(timeout=10)
        except threading.BrokenBarrierError:
            pass
        return real_checkpw(pw, stored)

    monkeypatch.setattr(auth.bcrypt, 'checkpw', sync_checkpw)

    def login():
        client = env['app'].test_client()
        r = client.post('/api/login', json={'username': 'admin', 'password': 'admin123'})
        body = r.get_json() or {}
        return r.status_code, (body.get('data') or {}).get('token'), body.get('code')

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: login(), range(2)))

    good = [r for r in results if r[0] == 200]
    stale = [r for r in results if r[0] != 200]
    assert len(good) == 1 and len(stale) == 1, f'两次登录都报了成功: {results}'
    assert stale[0][2] != 0, f'被覆盖的登录仍返回 code=0: {stale[0]}'

    verifier = env['app'].test_client()
    ok = verifier.get('/api/me', headers={'Authorization': 'Bearer ' + good[0][1]})
    assert ok.status_code == 200, '唯一成功的 token 反而不可用'
    if stale[0][1]:
        bad = verifier.get('/api/me', headers={'Authorization': 'Bearer ' + stale[0][1]})
        assert bad.status_code in (401, 444), '被覆盖的 token 仍然有效'
    else:
        assert stale[0][2] == 409, '冲突响应必须明确报错而不是给出 token'


def test_concurrent_login_atomic_claim_always_exactly_one_wins(env, monkeypatch):
    """两请求在写库前 Barrier 对齐，20 轮每轮恰好一个 200、一个 409。

    不依赖时间窗或线程调度运气：两请求都在 SELECT（拿到期望 token_hash）之后、
    CAS 写库之前的 bcrypt.checkpw 处对齐，期望值必然相同；DB 的 compare-and-swap
    保证只有一个 UPDATE 命中，另一个 rowcount=0 判冲突返回 409。
    """
    barrier_box = [threading.Barrier(2)]
    box_lock = threading.Lock()
    real_checkpw = auth.bcrypt.checkpw

    def sync_checkpw(pw, stored):
        with box_lock:
            barrier = barrier_box[0]
        try:
            barrier.wait(timeout=10)
        except threading.BrokenBarrierError:
            pass
        return real_checkpw(pw, stored)

    monkeypatch.setattr(auth.bcrypt, 'checkpw', sync_checkpw)

    def login():
        client = env['app'].test_client()
        r = client.post('/api/login', json={'username': 'admin', 'password': 'admin123'})
        body = r.get_json() or {}
        return r.status_code, body.get('code'), (body.get('data') or {}).get('token')

    for round_no in range(20):
        with box_lock:
            barrier_box[0] = threading.Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: login(), range(2)))

        assert sorted(r[0] for r in results) == [200, 409], \
            f'第 {round_no + 1} 轮原子抢占失效: {results}'
        winner = next(r for r in results if r[0] == 200)
        loser = next(r for r in results if r[0] == 409)
        assert winner[1] == 0 and winner[2], f'胜者没拿到有效 token: {winner}'
        assert loser[1] != 0 and loser[2] is None, f'败者拿到了成功/token: {loser}'

        me = env['app'].test_client().get(
            '/api/me', headers={'Authorization': 'Bearer ' + winner[2]})
        assert me.status_code == 200, \
            f'第 {round_no + 1} 轮胜者 token 立刻失效: {me.status_code}'


# ── 4. 同 IP 多轮握手各自确认 ───────────────────────────────────

def test_two_handshakes_from_same_ip_both_confirm():
    """同一 IP 连续两次握手的 master 不能被后者覆盖，两份都能 confirm。"""
    with st._lock:
        st._pending.clear()
        st._sessions.clear()
    try:
        m1 = st.issue_master('203.0.113.7')
        m2 = st.issue_master('203.0.113.7')
        p1 = st._split_even(m1, st._DEFAULT_TOKENS)
        p2 = st._split_even(m2, st._DEFAULT_TOKENS)
        sid1 = st.confirm('203.0.113.7', p1)
        sid2 = st.confirm('203.0.113.7', p2)

        assert sid1 is None or sid2 is None or sid1 != sid2
        assert sid1 and sid2, '第二份 master 覆盖了第一份，第一轮握手被作废'
        assert st.validate(sid1, p1), '第一轮的令牌集没有生效'
        assert st.validate(sid2, p2), '第二轮的令牌集没有生效'
        assert st.confirm('203.0.113.7', p1) is None, '主令牌不再是一次性'
    finally:
        with st._lock:
            st._pending.clear()
            st._sessions.clear()


# ── 5. 插件备份不撞名、同插件更新串行 ──────────────────────────

def test_concurrent_plugin_updates_keep_backup_and_plugin_dirs_intact(
        tmp_path, monkeypatch):
    """同一秒两次更新：备份路径不重名，回滚后插件目录没有嵌套残件。"""
    plugins = tmp_path / 'plugins'
    target = plugins / 'demo'
    target.mkdir(parents=True)
    (target / 'main.py').write_text('old', encoding='utf-8')
    monkeypatch.setattr(plugin_market, 'time', SimpleNamespace(time=lambda: 1000))

    p1 = plugin_market._unique_backup_dir(str(target))
    p2 = plugin_market._unique_backup_dir(str(target))
    assert p1 != p2, '秒级时间戳生成了同一个备份目录'

    class Loader:
        plugins_dat_dir = str(tmp_path / 'dat')

        def read_plugin_yaml(self, name):
            return {'github': {'repo': 'o/r', 'branch': 'main', 'path': '/'}}

        def unload_plugin(self, name):
            pass

        def split_installed_files(self, name):
            pass

        def load_plugin(self, name, install_path=None):
            return True

        def register_commands(self, name):
            pass

    def fake_download(repo, branch, sub_path, dest):
        os.makedirs(dest, exist_ok=True)
        with open(os.path.join(dest, 'main.py'), 'w', encoding='utf-8') as f:
            f.write('new')
        time.sleep(0.01)
        return True, ''

    app = Flask('r10_plugin')
    auth_decorator = _pass_auth()
    ctx = SimpleNamespace(
        app=app, framework=SimpleNamespace(plugin_loader=Loader(), config={}),
        db=None, plugins_dir=str(plugins), require_auth=auth_decorator,
        require_super=auth_decorator, audit_log=lambda *a, **k: None,
        _data_dir=lambda: str(tmp_path / 'data'),
        _read_market_sources_custom=lambda: [],
        _save_market_sources_custom=lambda sources: None,
        _DEFAULT_MARKET={}, _MIRROR_MARKETS=[],
        _github_url_candidates=lambda url: [url],
        _fetch_market_source=lambda url: {},
        _market_installed_set=lambda: set(),
        _download_and_extract_plugin=fake_download)
    plugin_market.register(ctx)

    barrier = threading.Barrier(2)

    def update(_):
        client = app.test_client()
        barrier.wait(timeout=10)
        r = client.post('/api/plugins/demo/update', json={})
        return r.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(update, range(2)))

    assert statuses == [200, 200], f'并发更新有请求失败: {statuses}'
    assert not list(plugins.glob('demo.bak.*')), '备份目录残留在插件目录里'
    assert sorted(p.name for p in target.iterdir()) == ['main.py'], \
        '目录嵌套/残件：回滚或第二次备份把插件目录写坏了'


# ── 6. 源码更新串行 + 原子替换 ──────────────────────────────────

def test_concurrent_framework_updates_are_serialized_and_tree_is_consistent(
        tmp_path, monkeypatch):
    """并发更新两个版本不会交错写框架目录，同一时刻只有一个更新在下载。"""
    root = tmp_path / 'root'
    (root / 'framework').mkdir(parents=True)
    (root / 'framework' / 'marker.txt').write_text('old', encoding='utf-8')
    (root / 'VERSION').write_text('v0', encoding='utf-8')  # 临时 root，不碰真实 VERSION

    app = Flask('r10_fw')
    auth_decorator = _pass_auth()
    state = {'active': 0, 'max_active': 0}
    state_lock = threading.Lock()
    barrier = threading.Barrier(2)

    def fake_download(urls):
        with state_lock:
            state['active'] += 1
            state['max_active'] = max(state['max_active'], state['active'])
        try:
            barrier.wait(timeout=1)
        except threading.BrokenBarrierError:
            pass
        tag = 'v1' if 'v1' in urls[0] else 'v2'
        fd, path = tempfile.mkstemp(prefix='r10_fw_', suffix='.zip')
        os.close(fd)
        with zipfile.ZipFile(path, 'w') as zf:
            zf.writestr(f'zcbot-{tag}/framework/marker.txt', tag)
            zf.writestr(f'zcbot-{tag}/VERSION', tag)
        with state_lock:
            state['active'] -= 1
        return path

    ctx = SimpleNamespace(
        app=app, framework=SimpleNamespace(config={}), require_auth=auth_decorator,
        require_super=auth_decorator, audit_log=lambda *a, **k: None,
        _project_root=lambda: str(root),
        _get_framework_local_version=lambda: 'v0',
        _install_new_requirements=lambda: None,
        _parse_version_tuple=lambda v: tuple(int(x) for x in v.lstrip('v').split('.')),
        _latest_release_tag=lambda repo: 'v1',
        _download_zip_file=fake_download,
        _github_url_candidates=lambda url: [url])
    framework_update.register(ctx)

    def update(version):
        client = app.test_client()
        r = client.post('/api/framework/update', json={'version': version})
        return r.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(update, ['v1', 'v2']))

    assert statuses == [200, 200], f'并发更新有请求失败: {statuses}'
    assert state['max_active'] == 1, '两个源码更新同时进入了写盘流程'
    marker = (root / 'framework' / 'marker.txt').read_text(encoding='utf-8')
    assert marker in ('v1', 'v2'), f'框架目录写成了混合版本: {marker}'
    assert (root / 'VERSION').read_text(encoding='utf-8') == marker, \
        'VERSION 与源码不一致'
    assert not list(root.glob('.zcbot_update_*')), '暂存目录残留在项目根目录'


# ── 7. 终端输出按线程隔离 ───────────────────────────────────────

def test_terminal_exec_does_not_mix_concurrent_or_background_output(
        tmp_path, monkeypatch):
    """并发请求各拿各的输出，后台线程 print 不进命令响应。"""
    app = Flask('r10_ops')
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
    from framework.api import framework_ops
    framework_ops.register(ctx)

    barrier = threading.Barrier(2)

    def handler(args):
        print('MARKER_' + args.strip(), flush=True)
        try:
            barrier.wait(timeout=10)
        except threading.BrokenBarrierError:
            pass

    monkeypatch.setattr(terminal_commands, 'get', lambda name: handler)

    def run(marker):
        client = app.test_client()
        r = client.post('/api/terminal/exec', json={'command': 'echo ' + marker})
        return r.get_json()['data']['output']

    with ThreadPoolExecutor(max_workers=2) as pool:
        out_a, out_b = list(pool.map(run, ['A', 'B']))

    assert 'MARKER_A' in out_a and 'MARKER_B' not in out_a, f'A 响应串写: {out_a!r}'
    assert 'MARKER_B' in out_b and 'MARKER_A' not in out_b, f'B 响应串写: {out_b!r}'

    started = threading.Event()
    done = threading.Event()

    def noisy():
        started.wait(timeout=5)
        print('BACKGROUND_NOISE', flush=True)
        done.set()

    thread = threading.Thread(target=noisy, daemon=True)
    thread.start()
    with capture_stdout() as buf:
        started.set()
        assert done.wait(timeout=5), '后台线程没有打印'
        print('OWN_OUTPUT', flush=True)
    output = buf.getvalue()
    assert 'OWN_OUTPUT' in output
    assert 'BACKGROUND_NOISE' not in output, '后台线程输出混进了本次命令结果'


# ── 8. 登录失败 IP 表有硬上限 ───────────────────────────────────

def test_login_failure_table_is_bounded_and_window_still_counts(env):
    """大量唯一失败 IP 后表长有上界，窗口内计数不受淘汰影响。"""
    failures = env['app']._login_failures
    now = time.time()
    for i in range(5000):
        failures[f'198.51.100.{i // 250}.{i % 250}'] = [now]
    failures['127.0.0.1'] = [now + 0.01] * 4

    client = env['app'].test_client()
    first = client.post('/api/login', json={'username': 'nobody', 'password': 'wrong'})
    assert first.status_code == 401, first.get_data(as_text=True)[:200]
    second = client.post('/api/login', json={'username': 'nobody', 'password': 'wrong'})
    assert second.status_code == 429, '淘汰后窗口内计数失真，第五次之后仍放行'

    assert len(failures) <= 4096, f'失败 IP 表无界增长: {len(failures)}'
    assert '127.0.0.1' in failures, '淘汰把仍在窗口内的活跃 IP 清掉了'
