"""连接池 × 事务 × 异常 的组合路径：回滚归还、close() 隔离、池满等待。"""
import threading
import time

import pytest
from _dsn import db_config

from framework.database.db import Database

TABLE = 'zc_pooltx_matrix'


@pytest.fixture
def pool_table(raw_db):
    with raw_db.cursor() as cur:
        cur.execute(f'DROP TABLE IF EXISTS `{TABLE}`')
        cur.execute(
            f'CREATE TABLE `{TABLE}` (id INT PRIMARY KEY AUTO_INCREMENT, v INT) ENGINE=InnoDB')
    yield TABLE
    with raw_db.cursor() as cur:
        cur.execute(f'DROP TABLE IF EXISTS `{TABLE}`')


def test_rollback_returns_pinned_connection_to_pool(isolated_db, pool_table):
    """事务里抛异常回滚后，那条连接必须回到池里且还能继续跑查询。"""
    # 借出一条连接时状态里必须看得见，否则池耗尽在监控上完全隐形。
    held = isolated_db.get_connection()
    try:
        assert isolated_db.pool_status['checked_out'] == 1, isolated_db.pool_status
    finally:
        held.close()
    assert isolated_db.pool_status['checked_out'] == 0
    with pytest.raises(RuntimeError):
        with isolated_db.transaction():
            isolated_db.insert(f'INSERT INTO `{TABLE}` (v) VALUES (%s)', (1,))
            raise RuntimeError('boom')
    assert isolated_db.pool_status['checked_out'] == 0, '回滚后连接没有归还池'
    assert isolated_db.scalar('SELECT 1') == 1
    isolated_db.insert(f'INSERT INTO `{TABLE}` (v) VALUES (%s)', (2,))
    assert isolated_db.count(f'SELECT COUNT(*) AS n FROM `{TABLE}`') == 1


def test_close_in_transaction_does_not_break_other_threads(db_cfg, pool_table):
    """1.28.16 的路径：事务中 close() 不能影响别的线程手里的连接。"""
    db = Database(db_cfg)
    errors = []
    try:
        with db.transaction():
            db.insert(f'INSERT INTO `{TABLE}` (v) VALUES (%s)', (10,))
            db.close()

            def other_thread():
                try:
                    for _ in range(30):
                        assert db.scalar('SELECT 1') == 1
                except Exception as exc:
                    errors.append(repr(exc))

            worker = threading.Thread(target=other_thread)
            worker.start()
            worker.join(30)
        assert not errors, f'close() 影响了其它线程: {errors[:3]}'
        assert db.count(f'SELECT COUNT(*) AS n FROM `{TABLE}`') == 1
        assert db.pool_status['checked_out'] == 0
    finally:
        db.shutdown()


def test_pool_exhaustion_waits_instead_of_unrecognized_error(db_cfg, pool_table):
    """max_cached=1 / pool_size=1：池满时借连接要等，不能立刻抛不可识别的错。"""
    cfg = dict(db_cfg)
    cfg.update(pool_size=1, min_cached=0, max_cached=1, pool_wait_timeout=3)
    tight = Database(cfg)
    started = threading.Event()
    result = {}

    def borrower():
        started.set()
        begin = time.monotonic()
        try:
            result['value'] = tight.scalar('SELECT 1')
        except Exception as exc:
            result['error'] = repr(exc)
        result['elapsed'] = time.monotonic() - begin

    try:
        held = tight.get_connection()
        thread = threading.Thread(target=borrower)
        thread.start()
        assert started.wait(10)
        time.sleep(0.3)  # 确保 borrow 已经进入池满等待，再归还连接
        held.close()
        thread.join(15)
        assert not thread.is_alive(), '借连接线程没有在等待超时前结束'
        assert 'error' not in result, f'池满时抛了错: {result}'
        assert result['value'] == 1
        assert result['elapsed'] >= 0.2, f'没有发生等待，耗时 {result["elapsed"]}'
        assert tight.pool_status['max'] == 1
    finally:
        tight.shutdown()
