"""真库上的行锁语义：写可见性、死锁错误可识别、死锁不污染连接池。"""
import threading

import pytest
from _dsn import db_config

from framework.database.db import Database

TABLE = 'zc_lock_matrix'


@pytest.fixture
def lock_table(raw_db):
    with raw_db.cursor() as cur:
        cur.execute(f'DROP TABLE IF EXISTS `{TABLE}`')
        cur.execute(
            f'CREATE TABLE `{TABLE}` (id INT PRIMARY KEY, v INT NOT NULL) ENGINE=InnoDB')
        cur.execute(f'INSERT INTO `{TABLE}` (id, v) VALUES (1, 0), (2, 0)')
    yield TABLE
    with raw_db.cursor() as cur:
        cur.execute(f'DROP TABLE IF EXISTS `{TABLE}`')


def _raw_value(raw_db, rid):
    with raw_db.cursor() as cur:
        cur.execute(f'SELECT v FROM `{TABLE}` WHERE id = %s', (rid,))
        return cur.fetchone()['v']


def test_uncommitted_write_invisible_until_commit(isolated_db, raw_db, lock_table):
    """InnoDB READ COMMITTED：未提交的行不能被另一连接看到，提交后立即可见。"""
    with isolated_db.transaction():
        isolated_db.execute(
            f'UPDATE `{lock_table}` SET v = %s WHERE id = %s', (1, 1))
        assert _raw_value(raw_db, 1) == 0, '未提交的写入被另一连接看见'
    assert _raw_value(raw_db, 1) == 1, '提交后另一连接看不到新值'

    # 后写覆盖：另一连接提交的新值必须被读到。
    with raw_db.cursor() as cur:
        cur.execute(f'UPDATE `{lock_table}` SET v = %s WHERE id = %s', (2, 1))
    assert isolated_db.scalar(f'SELECT v FROM `{lock_table}` WHERE id = 1') == 2


def test_deadlock_error_surfaces_and_does_not_pollute_pool(db_cfg, lock_table):
    """两连接交叉加锁：框架必须抛出可识别的 1213，池里的连接仍能继续用。"""
    left = Database(db_cfg)
    right = Database(db_cfg)
    errors = {}
    left_ready = threading.Event()
    right_ready = threading.Event()

    def work(name, db, first, second, ready, wait_for):
        try:
            with db.transaction():
                # 锁等待上限压到 5s：即使死锁检测失效也不会把用例挂死。
                db.execute('SET SESSION innodb_lock_wait_timeout = 5')
                db.execute(
                    f'UPDATE `{lock_table}` SET v = %s WHERE id = %s',
                    (first, first))
                ready.set()
                assert wait_for.wait(15), '对端连接没有就位'
                db.execute(
                    f'UPDATE `{lock_table}` SET v = %s WHERE id = %s',
                    (second, second))
        except Exception as exc:
            errors[name] = exc

    threads = [
        threading.Thread(target=work, args=('left', left, 1, 2,
                                            left_ready, right_ready)),
        threading.Thread(target=work, args=('right', right, 2, 1,
                                            right_ready, left_ready)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(25)
    assert not any(t.is_alive() for t in threads), f'死锁用例超时: {errors}'

    deadlocks = [exc for exc in errors.values()
                 if getattr(exc, 'args', None) and exc.args[0] == 1213]
    assert deadlocks, f'死锁被吞掉或变成不可识别的错误: {errors}'
    assert 'deadlock' in str(deadlocks[0]).lower(), f'错误原文不对: {deadlocks[0]!r}'
    for db in (left, right):
        assert db.scalar('SELECT 1') == 1, '死锁之后池里的连接不可用'
        assert db.pool_status['checked_out'] == 0, '死锁连接没有归还连接池'
        db.shutdown()
