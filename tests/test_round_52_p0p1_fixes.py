"""第 52 轮 P0/P1 修复的回归测试。

覆盖：
- P0 RemoteDatabase 嵌套事务 / 并发协程的 tx_id 隔离；
- P1 SQLite 事务连接的 busy_timeout；
- P1 事务内 DDL 提交后的 schema 快照失效；
- P1 宿主掉线期间事件批次的 bounded 重放与丢弃计数。
"""
import asyncio
import itertools
import sqlite3
import threading
import time

from framework.database.db import Database
from framework.ipc.core_services import _EventBatcher
from framework.ipc.protocol import IpcClosed
from framework.ipc.remote_db import RemoteDatabase
from framework.ipc.remote_tx import RemoteTxManager


class _RecordingClient:
    """记录所有 IPC 调用，并为 tx.begin 返回递增 tx_id。"""

    def __init__(self):
        self.calls = []
        self._seq = itertools.count(1)

    def call(self, method, params=None):
        self.calls.append((method, dict(params) if params else {}))
        if method == 'tx.begin':
            return f'tx{next(self._seq)}'
        return None

    def of(self, method):
        return [p for name, p in self.calls if name == method]


def test_remote_db_nested_transaction_keeps_outer_atomicity():
    """内层事务抛异常不得清空外层 tx_id、不得提前提交外层写入。"""
    client = _RecordingClient()
    db = RemoteDatabase(client)

    with db.transaction():
        db.insert('outer-1')
        try:
            with db.transaction():
                db.insert('inner')
                raise ValueError('内层失败')
        except ValueError:
            pass
        db.insert('outer-2')

    assert len(client.of('tx.begin')) == 1, client.calls          # 内层不得另开事务
    runs = client.of('tx.run')
    assert len(runs) == 3, runs                                  # 三次写入都在同一事务连接
    assert {p['tx_id'] for p in runs} == {'tx1'}, runs
    assert not client.of('db.insert'), client.calls              # 外层后续写入不得自动提交
    assert len(client.of('tx.commit')) == 1, client.calls
    assert client.of('tx.commit')[0]['tx_id'] == 'tx1'
    assert not client.of('tx.rollback'), client.calls

    # 事务退出后上下文必须清干净
    db.insert('after')
    assert client.calls[-1][0] == 'db.insert', client.calls


async def test_remote_db_concurrent_coroutines_keep_separate_tx_ids():
    """同一事件循环线程上两个协程各自的事务不得互相串扰。"""
    client = _RecordingClient()
    db = RemoteDatabase(client)

    async def worker(tag):
        with db.transaction():
            await asyncio.sleep(0)          # 两个协程都在 begin 之后交错
            db.insert(f'{tag}-write')
            await asyncio.sleep(0)

    await asyncio.gather(worker('a'), worker('b'))

    assert len(client.of('tx.begin')) == 2, client.calls
    runs = {p['sql']: p['tx_id'] for p in client.of('tx.run')}
    assert runs == {'a-write': 'tx1', 'b-write': 'tx2'}, runs
    assert {p['tx_id'] for p in client.of('tx.commit')} == {'tx1', 'tx2'}, client.calls


def test_remote_tx_sqlite_connection_uses_core_pragmas(tmp_path):
    """事务连接必须复用常规连接的 PRAGMA（尤其 busy_timeout=30000）。"""
    db = Database({'type': 'sqlite', 'path': str(tmp_path / 'pragmas.db')})
    try:
        mgr = RemoteTxManager(db)
        tx = mgr.begin()
        try:
            conn = mgr._tx_map[tx]['conn']
            got = {name: conn.execute(f'PRAGMA {name}').fetchone()[0]
                   for name in ('busy_timeout', 'journal_mode', 'synchronous',
                                'wal_autocheckpoint', 'journal_size_limit')}
            assert got == {
                'busy_timeout': 30000,
                'journal_mode': 'wal',
                'synchronous': 1,
                'wal_autocheckpoint': 2000,
                'journal_size_limit': 67108864,
            }, got
        finally:
            mgr.rollback(tx)
    finally:
        db.close()


def test_remote_tx_sqlite_write_waits_for_foreign_write_lock(tmp_path):
    """别的连接持写锁时，事务写入应等待并在锁释放后随事务一起提交。"""
    path = str(tmp_path / 'busy.db')
    db = Database({'type': 'sqlite', 'path': path})
    try:
        db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    finally:
        db.close()

    locker = sqlite3.connect(path, timeout=1)
    locker.execute('BEGIN IMMEDIATE')       # 持有写锁，直到 worker 已开始写入后释放
    locker.execute("INSERT INTO t (v) VALUES ('holder')")

    errors = []

    def write_in_tx():
        try:
            mgr = RemoteTxManager(db)
            tx = mgr.begin()
            mgr.run(tx, 'execute', sql="INSERT INTO t (v) VALUES ('waited')")
            mgr.commit(tx)
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=write_in_tx, daemon=True)
    worker.start()
    time.sleep(0.3)
    locker.commit()                         # 释放写锁且保留 holder 行
    locker.close()
    worker.join(timeout=10)

    assert not worker.is_alive(), '事务写入未在合理时间内完成'
    assert not errors, errors
    check = sqlite3.connect(path)
    try:
        values = {row[0] for row in check.execute("SELECT v FROM t")}
    finally:
        check.close()
    assert values == {'holder', 'waited'}, values


def test_remote_tx_commit_invalidates_schema_snapshot_after_ddl(tmp_path):
    """事务内 CREATE TABLE 提交后，核心的 table_exists 必须看到新表。"""
    db = Database({'type': 'sqlite', 'path': str(tmp_path / 'ddl.db')})
    try:
        assert db.table_exists('tx_created') is False   # 先预热旧快照
        mgr = RemoteTxManager(db)
        tx = mgr.begin()
        try:
            mgr.run(tx, 'execute',
                    sql="CREATE TABLE tx_created (id INTEGER PRIMARY KEY)")
            mgr.commit(tx)
        except Exception:
            mgr.rollback(tx)
            raise
        assert db.table_exists('tx_created') is True
    finally:
        db.close()


class _FlakyServer:
    """模拟宿主掉线：未连接时 asend_event_batch 抛 IpcClosed。"""

    def __init__(self):
        self.connected = False
        self.batches = []

    async def asend_event_batch(self, events):
        if not self.connected:
            raise IpcClosed('宿主未连接')
        self.batches.append(list(events))


async def test_event_batcher_replays_batches_in_order_after_reconnect():
    """掉线窗口内攒好的批次，重连后必须按原顺序补发，不能永久丢弃。"""
    srv = _FlakyServer()
    batcher = _EventBatcher(srv, max_batch=2, max_delay=0)

    for i in range(4):
        await batcher.push({'i': i})
    assert srv.batches == []                   # 断线期间全部暂存
    assert batcher.dropped_event_count == 0

    srv.connected = True
    await batcher.flush()
    flat = [e['i'] for b in srv.batches for e in b]
    assert flat == [0, 1, 2, 3], flat
    assert not batcher._replay, batcher._replay


async def test_event_batcher_replay_queue_is_bounded_and_counts_drops(monkeypatch):
    """长时间断连时重放队列有界，超出部分计入可观测的丢弃计数。"""
    monkeypatch.setattr(_EventBatcher, 'REPLAY_MAX_BATCHES', 3)
    srv = _FlakyServer()
    batcher = _EventBatcher(srv, max_batch=2, max_delay=0)

    for i in range(20):                       # 10 批，超过 3 批上限
        await batcher.push({'i': i})

    assert len(batcher._replay) == 3, len(batcher._replay)
    assert batcher.dropped_event_count == (10 - 3) * 2, batcher.dropped_event_count

    srv.connected = True
    await batcher.flush()
    flat = [e['i'] for b in srv.batches for e in b]
    assert flat == list(range(14, 20)), flat  # 溢出丢最旧，保留最近 3 批且顺序不变
