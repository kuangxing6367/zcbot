"""AuditWriter 回归测试（oc-loop round 05）。"""
import asyncio
from collections import deque

from framework.core.audit_writer import AuditWriter


class _FakeDB:
    def __init__(self, fail_times=0):
        self.fail_times = fail_times
        self.calls = []
        self.rows = []

    def transaction(self):
        db = self

        class _Tx:
            def __enter__(self):
                return db

            def __exit__(self, exc_type, exc, tb):
                return False

        return _Tx()

    def execute_many(self, sql, rows):
        self.calls.append(list(rows))
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError('db down')
        self.rows.extend(list(rows))
        return len(rows)


class _FakeFramework:
    def __init__(self, db):
        self.db = db
        self.config = {'framework': {'audit': {'enabled': True, 'flush_interval': 0.01}}}
        self._db_executor = None


def test_flush_failure_requeues_rows_and_counts_write_failures():
    async def run():
        db = _FakeDB(fail_times=999)  # 整批与逐行全部失败，模拟 DB 不可用
        fw = _FakeFramework(db)
        w = AuditWriter(fw)
        w.record('command.execute', actor='user:1', target_type='command', target_name='/echo')
        w.record('command.execute', actor='user:2', target_type='command', target_name='/ping')
        assert len(w._pending) == 2

        await w._flush_once()  # 第一次失败：应回填队列供重试
        assert len(w._pending) == 2
        assert w.stats()['write_failures'] >= 1
        assert w._written == 0

        db.fail_times = 0
        await w._flush_once()  # 第二次成功：应写入同一批
        assert len(w._pending) == 0
        assert w._written == 2
        assert len(db.rows) == 2

    asyncio.run(run())
