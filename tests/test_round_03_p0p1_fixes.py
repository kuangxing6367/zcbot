"""第 3 轮 P0/P1 修复回归：账本读取、MySQL 命名锁/直连超时、LIMIT 绑定。

每个用例都针对一个具体故障路径；修复前会失败（整表返回 / 无授权执行 /
连接不关闭 / 超时参数缺失）。
"""
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pytest

from framework.database import init_db, sql_sim
from framework.database import migrations as M
from framework.database.db import Database

_APPLIED = []
_LEDGER_SQL = "SELECT * FROM schema_migrations ORDER BY version"


def _add(db):
    _APPLIED.append('add')
    db.execute("CREATE TABLE IF NOT EXISTS t_r03 (id INTEGER)")


def _drop(db):
    _APPLIED.append('drop')
    db.execute("DROP TABLE IF EXISTS t_r03")


def _registry():
    return [
        M.Migration(901, 'r03.add', _add, '建探针表'),
        M.Migration(902, 'r03.drop', _drop, '删探针表',
                    level=M.LEVEL_DESTRUCTIVE),
    ]


def _new_db(tmp_path):
    return Database({'type': 'sqlite', 'path': str(tmp_path / 'round03.db')})


def _established_db(tmp_path):
    """先只跑 additive，使账本存在且 destructive 仍是 pending。"""
    db = _new_db(tmp_path)
    _APPLIED.clear()
    report = M.run_pending(db, _registry()[:1])
    assert report['ok'] is True, report
    db.execute("CREATE TABLE IF NOT EXISTS t_r03 (id INTEGER)")
    return db


def _blocked_without_drop(report, blocked_version=902):
    assert report['ok'] is False, report
    assert report['first_run'] is False, report
    assert any(b['version'] == blocked_version for b in report['blocked']), report
    assert 'drop' not in _APPLIED, _APPLIED


# ── P0：账本读取失败不能被当成首次接管 ───────────────────────

def test_ledger_query_error_blocks_destructive(tmp_path, monkeypatch):
    db = _established_db(tmp_path)
    real_query = db.query

    def broken_query(sql, params=None):
        if str(sql).startswith(_LEDGER_SQL):
            raise RuntimeError('模拟 MySQL 读超时')
        return real_query(sql, params)

    monkeypatch.setattr(db, 'query', broken_query)
    _APPLIED.clear()
    report = M.run_pending(db, _registry())
    _blocked_without_drop(report, blocked_version=0)
    assert '账本读取失败' in report['blocked'][0]['reason'], report
    assert db.table_exists('t_r03') is True


def test_ledger_all_dirty_rows_block_destructive(tmp_path, monkeypatch):
    db = _established_db(tmp_path)
    real_query = db.query

    def dirty_query(sql, params=None):
        if str(sql).startswith(_LEDGER_SQL):
            return [{'version': 'not-an-int', 'name': 'r03.add'}]
        return real_query(sql, params)

    monkeypatch.setattr(db, 'query', dirty_query)
    _APPLIED.clear()
    report = M.run_pending(db, _registry())
    _blocked_without_drop(report, blocked_version=0)
    assert '账本读取失败' in report['blocked'][0]['reason'], report
    assert db.table_exists('t_r03') is True


def test_ledger_becomes_nonempty_after_lock_revokes_first_run(tmp_path, monkeypatch):
    """锁前读到空账本、锁内重读非空：首次接管授权必须撤销。"""
    db = _established_db(tmp_path)
    real_query = db.query
    calls = []

    def stale_then_fresh(sql, params=None):
        if str(sql).startswith(_LEDGER_SQL):
            calls.append(1)
            if len(calls) == 1:
                return []
        return real_query(sql, params)

    monkeypatch.setattr(db, 'query', stale_then_fresh)
    _APPLIED.clear()
    report = M.run_pending(db, _registry())
    _blocked_without_drop(report)
    assert len(calls) >= 2, calls
    assert db.table_exists('t_r03') is True


# ── P1：MySQL 命名锁异常路径不能泄漏连接/游标 ────────────────

class _FakeCursor:
    def __init__(self, fail_at='', lock_result=(1,)):
        self.fail_at = fail_at
        self.lock_result = lock_result
        self.closed = 0
        self.released = 0

    def execute(self, sql, params=None):
        if self.fail_at == 'execute':
            raise RuntimeError('模拟无 GET_LOCK 权限')
        if 'RELEASE_LOCK' in sql:
            self.released += 1
        return 1

    def fetchone(self):
        if self.fail_at == 'fetchone':
            raise RuntimeError('模拟连接中断')
        return self.lock_result

    def close(self):
        self.closed += 1


class _FakeConn:
    def __init__(self, cur=None, fail_cursor=False):
        self.cur = cur
        self.fail_cursor = fail_cursor
        self.closed = 0

    def cursor(self):
        if self.fail_cursor:
            raise RuntimeError('模拟 cursor() 失败')
        return self.cur

    def close(self):
        self.closed += 1


def _lock_db(conn):
    fake = types.SimpleNamespace(conn=conn)
    fake.connect = lambda **kwargs: conn
    return types.SimpleNamespace(config={'host': '127.0.0.1', 'port': 3306},
                                 _pymysql=fake)


@pytest.mark.parametrize('fail_at', ['cursor', 'execute', 'fetchone'])
def test_mysql_lock_error_paths_close_conn_and_cursor(fail_at):
    cur = _FakeCursor(fail_at=fail_at)
    conn = _FakeConn(cur=cur, fail_cursor=(fail_at == 'cursor'))
    handle, ok, note = M._mysql_lock(_lock_db(conn))
    assert handle is None, note
    assert ok is True, note
    assert conn.closed == 1, f'{fail_at}: 连接被泄漏'
    if fail_at != 'cursor':
        assert cur.closed == 1, f'{fail_at}: 游标被泄漏'


def test_mysql_lock_timeout_closes_conn_and_cursor():
    cur = _FakeCursor(lock_result=(0,))
    conn = _FakeConn(cur=cur)
    handle, ok, note = M._mysql_lock(_lock_db(conn))
    assert handle is None and ok is False and '超时' in note, note
    assert conn.closed == 1 and cur.closed == 1


# ── P1：MySQL 初始化直连必须带超时 ──────────────────────────

class _TimeoutCursor:
    def execute(self, sql, params=None):
        raise TimeoutError('模拟握手后无响应')

    def close(self):
        pass


class _TimeoutConn:
    def __init__(self):
        self.closed = 0

    def cursor(self):
        return _TimeoutCursor()

    def close(self):
        self.closed += 1


def test_init_mysql_direct_connect_passes_bounded_timeouts():
    conn = _TimeoutConn()
    pymysql = types.SimpleNamespace(calls=[], connect=None)

    def connect(**kwargs):
        pymysql.calls.append(kwargs)
        return conn

    pymysql.connect = connect
    db = types.SimpleNamespace(
        config={'host': '127.0.0.1', 'port': 3306, 'user': 'root',
                'password': '', 'database': 'zcbot'},
        _pymysql=pymysql, _connect_timeout=5.0,
        _read_timeout=6.0, _write_timeout=7.0)

    with pytest.raises(TimeoutError):
        init_db._init_mysql(db, seed_credentials=False)

    kwargs = pymysql.calls[0]
    assert kwargs['connect_timeout'] == 5.0, kwargs
    assert kwargs['read_timeout'] == 6.0, kwargs
    assert kwargs['write_timeout'] == 7.0, kwargs
    assert conn.closed == 1, '初始化失败时连接必须关闭'


# ── P1：LIMIT 绑定参数解析失败不能退化成整表 ────────────────

def _sim_with_rows(tmp_path):
    eng = sql_sim.SqlSimEngine(
        {'type': 'debug', 'fallback_dir': str(tmp_path)})
    eng.execute("CREATE TABLE t (id INT)")
    for i in range(5):
        eng.execute("INSERT INTO t VALUES (%s)", (i,))
    return eng


@pytest.mark.parametrize('bad', [None, '', object()])
def test_invalid_limit_param_returns_no_rows(tmp_path, bad):
    eng = _sim_with_rows(tmp_path)
    rows = eng.query("SELECT * FROM t LIMIT %s", (bad,))
    assert rows == [], f'LIMIT={bad!r} 不能静默返回整表: {rows}'


def test_negative_limit_param_returns_no_rows(tmp_path):
    eng = _sim_with_rows(tmp_path)
    rows = eng.query("SELECT * FROM t LIMIT %s", (-1,))
    assert rows == [], f'负 LIMIT 不能变成 rows[0:-1]: {rows}'
