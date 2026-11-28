"""AsyncStatsWriter 回归测试（oc-loop round 05）。"""
import asyncio
import threading

from framework.core.stats_writer import AsyncStatsWriter


class _FakeDB:
    def execute_many(self, sql, rows):
        return len(rows)

    def transaction(self):
        db = self

        class _Tx:
            def __enter__(self):
                return db

            def __exit__(self, exc_type, exc, tb):
                return False

        return _Tx()


class _FakeFramework:
    def __init__(self):
        self.db = _FakeDB()
        self.config = {}
        self._db_executor = None

    def multi_platform_namespace(self):
        return False


def test_stop_waits_inflight_batch_and_exposes_write_failures():
    async def run():
        fw = _FakeFramework()
        w = AsyncStatsWriter(fw, flush_interval=0.01)

        started = threading.Event()
        release = threading.Event()
        done = threading.Event()

        def blocking_write():
            started.set()
            release.wait(timeout=5)
            done.set()
            return 1

        # 直接注入一个在途批次，模拟 stop() 取消 _run 时 shield gather 尚未完成
        inflight = asyncio.get_running_loop().run_in_executor(None, blocking_write)
        w._inflight = asyncio.gather(inflight, return_exceptions=True)

        stop_task = asyncio.create_task(w.stop())
        await asyncio.sleep(0.05)
        assert started.is_set()
        assert not stop_task.done()

        release.set()
        await asyncio.wait_for(stop_task, timeout=2.0)
        assert done.is_set()
        assert w.stats()['write_failures'] == 0

    asyncio.run(run())
