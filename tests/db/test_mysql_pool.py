"""连接池与断线恢复。

只在真库上有意义的三条语义：池借出/归还、close() 不关池、shutdown() 后可重建。
另加「连接被服务器端杀掉后自动重连」——生产里最常见的故障形态
（wait_timeout 到期、DBA kill、网络抖动），却一直没有真实用例。
"""
import threading
import time

import pytest

from framework.database.db import Database


def test_pool_status_shape(db):
    st = db.pool_status
    assert isinstance(st, dict) and st, f'pool_status 返回为空: {st}'
    text = repr(st).lower()
    assert ('max' in text) or ('size' in text), f'缺少池容量字段: {st}'


def test_close_does_not_destroy_pool(db, fresh_table):
    """close() 只释放本线程连接，池本身要继续可用。"""
    db.execute(f'CREATE TABLE `{fresh_table}` (id INT PRIMARY KEY) ENGINE=InnoDB')
    db.close()
    assert db.scalar('SELECT 1') == 1, 'close() 之后同一实例不可用了'


def test_shutdown_then_reuse_rebuilds_pool(isolated_db):
    """shutdown() 真关池；再查询应惰性重建，而不是永久不可用。"""
    assert isolated_db.scalar('SELECT 1') == 1
    isolated_db.shutdown()
    assert isolated_db.scalar('SELECT 1') == 1, 'shutdown() 之后无法重建池'


def test_reconnect_after_server_side_kill(isolated_db, db_cfg):
    """连接被服务器端杀掉后，下一次查询要能自动重连而不是直接抛。"""
    cid = isolated_db.scalar('SELECT CONNECTION_ID()')
    assert cid
    killer = Database(dict(db_cfg))
    try:
        killer.execute(f'KILL {int(cid)}')
    finally:
        killer.shutdown()

    ok = False
    last = None
    for _ in range(12):
        try:
            assert isolated_db.scalar('SELECT 1') == 1
            ok = True
            break
        except Exception as exc:
            last = exc
            time.sleep(0.5)
    assert ok, f'连接被杀后没有自动重连: {last!r}'


def test_concurrent_queries_share_pool(db, fresh_table):
    """8 个线程并发读写、池上限 4：不能报池耗尽，也不能丢行。"""
    db.execute(f'CREATE TABLE `{fresh_table}` (id INT PRIMARY KEY AUTO_INCREMENT, v INT) ENGINE=InnoDB')
    errors = []

    def work(n):
        try:
            for i in range(5):
                db.insert(f'INSERT INTO `{fresh_table}` (v) VALUES (%s)', (n * 10 + i,))
                db.count(f'SELECT COUNT(*) AS n FROM `{fresh_table}`')
        except Exception as exc:
            errors.append(f'{n}: {exc!r}')

    threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(90)
    assert not errors, f'并发访问出错: {errors[:3]}'
    assert db.count(f'SELECT COUNT(*) AS n FROM `{fresh_table}`') == 40


def test_each_thread_gets_own_connection(db):
    """线程本地连接不能串线：各线程的 CONNECTION_ID 必须不同。"""
    n = 4
    seen = []
    lock = threading.Lock()

    def grab():
        cid = db.scalar('SELECT CONNECTION_ID()')
        with lock:
            seen.append(cid)

    ts = [threading.Thread(target=grab) for _ in range(n)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    assert len(seen) == n
    assert len(set(seen)) == n, f'多个线程共用了一个连接: {seen}'


def test_pool_not_exhausted_by_leaked_cursor(db, fresh_table):
    """连续多次 query 不应把池里的连接耗光（游标/连接必须归还）。"""
    db.execute(f'CREATE TABLE `{fresh_table}` (id INT PRIMARY KEY) ENGINE=InnoDB')
    for _ in range(60):
        db.query(f'SELECT * FROM `{fresh_table}`')
    assert db.scalar('SELECT 1') == 1


@pytest.mark.parametrize('rounds', [3])
def test_repeated_close_and_reuse(db, rounds):
    """close() 反复调用不应累积故障。"""
    for _ in range(rounds):
        db.close()
        assert db.scalar('SELECT 1') == 1
