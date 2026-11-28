"""SQLite 迁移跨进程互斥回归测试（fix_06）。

覆盖：
  · 锁被占用时第二个获取者轮询等待，超时走「无锁执行」降级分支并打日志
  · 迁移体抛异常后 finally 释放锁，第二次能立刻拿到
  · 同一时刻只有一个持有者；锁文件落在隐藏子目录，不被文件浏览器当成可下载文件
"""
import logging
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pytest

from framework.database import migrations as M
from framework.database.db import Database


@pytest.fixture
def db(tmp_path):
    database = Database({'type': 'sqlite',
                         'path': str(tmp_path / 'migration_lock.db')})
    try:
        yield database
    finally:
        database.shutdown()


def _noop(_db):
    pass


def _boom(_db):
    raise RuntimeError('迁移中途异常')


class _RecordCollector(logging.Handler):
    """直接挂在模块 logger 上收集告警，绕过 root 上的日志合并过滤器。"""

    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def test_second_holder_waits_then_degrades_with_log(db, caplog):
    """占用锁后第二个获取者等待；0.1s 超时降级并显式打日志。"""
    first, ok, note = M._sqlite_lock(db, timeout=0)
    assert ok is True and first is not None and note == ''
    try:
        caplog.set_level(logging.WARNING, logger='zcbot')
        t0 = time.monotonic()
        second, ok2, note2 = M._sqlite_lock(db, timeout=0.1)
        elapsed = time.monotonic() - t0

        assert ok2 is True and second is None, '超时按降级风格返回无锁执行'
        assert '无锁执行' in note2
        assert elapsed >= 0.1, '第二个获取者确实等待到超时，而不是立刻放弃'
        assert any('无锁执行' in rec.getMessage() for rec in caplog.records), \
            '降级必须打日志，不能静默继续'
    finally:
        M._release_sqlite_lock(first)


def test_lock_released_when_migration_raises(db):
    """迁移中途抛异常，finally 释放文件锁；第二次获取立刻成功。"""
    registry = [M.Migration(1, 'lock.boom', _boom)]
    report = M.run_pending(db, registry, lock_timeout=0.2)

    assert report['ok'] is False
    assert [f['version'] for f in report['failed']] == [1]

    t0 = time.monotonic()
    handle, ok, note = M._sqlite_lock(db, timeout=0)
    assert ok is True and handle is not None and note == ''
    assert time.monotonic() - t0 < 0.1, '异常后锁已释放，不应再等待'
    M._release_sqlite_lock(handle)


def test_only_one_holder_and_lock_file_is_hidden(db):
    """同进程两个句柄模拟两个持有者；锁文件不在可下载文件暴露的目录里。"""
    first, ok, note = M._sqlite_lock(db, timeout=0)
    assert ok is True and first is not None and note == ''
    try:
        lock_path = M._sqlite_lock_path(db)
        db_dir = os.path.dirname(os.path.abspath(db._db_path))
        assert os.path.dirname(lock_path) != db_dir, '锁文件不能与数据库文件同目录直接暴露'
        assert os.path.basename(os.path.dirname(lock_path)).startswith('.'), \
            '锁文件所在目录必须是隐藏目录，文件浏览器会跳过'
        assert os.path.isfile(lock_path)

        second, ok2, note2 = M._sqlite_lock(db, timeout=0)
        assert ok2 is True and second is None, '同一时刻只能有一个持有者'
        assert '无锁执行' in note2
    finally:
        M._release_sqlite_lock(first)

    third, ok3, note3 = M._sqlite_lock(db, timeout=0)
    assert ok3 is True and third is not None and note3 == '', '释放后可立刻再次持有'
    M._release_sqlite_lock(third)


def test_run_pending_degrades_when_lock_held(db):
    """迁移入口被占用时走降级分支：照常执行但明确告警。"""
    first, ok, note = M._sqlite_lock(db, timeout=0)
    assert ok is True and first is not None and note == ''

    collector = _RecordCollector()
    old_level = M.logger.level
    M.logger.addHandler(collector)
    M.logger.setLevel(logging.WARNING)
    try:
        report = M.run_pending(db, [M.Migration(1, 'lock.noop', _noop)],
                               lock_timeout=0.1)
    finally:
        M.logger.removeHandler(collector)
        M.logger.setLevel(old_level)
        M._release_sqlite_lock(first)

    assert report['ok'] is True
    assert [a['version'] for a in report['applied']] == [1]
    assert any('无锁执行' in msg for msg in collector.messages), \
        '降级必须打日志，不能静默继续'
