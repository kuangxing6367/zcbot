"""round_06 P0/P1 修复回归测试。

覆盖停机在途审计批、已出队事件排空、wait=True 取消回执，以及
resume 与 probe 之间的启动期卡顿误报竞态。
"""
import asyncio
import logging
import threading

from framework.core.audit_writer import AuditWriter
from framework.core.event_buffer import EventBuffer
from framework.core.loop_watchdog import LoopWatchdog


def test_stop_during_inflight_audit_flush_keeps_rows_and_counter():
    """取消落在 DB 写入途中时，已出队审计行必须落库且 written 增加。"""

    class SlowDB:
        def __init__(self):
            self.rows = []
            self.entered = threading.Event()
            self.release = threading.Event()

        def transaction(self):
            db = self

            class _Tx:
                def __enter__(self):
                    return db

                def __exit__(self, exc_type, exc, tb):
                    return False

            return _Tx()

        def execute_many(self, sql, rows):
            self.entered.set()
            if not self.release.wait(3.0):
                raise RuntimeError('DB 写入未被放行')
            self.rows.extend(list(rows))
            return len(rows)

    class FW:
        def __init__(self, db):
            self.db = db
            self.config = {'framework': {
                'audit': {'enabled': True, 'flush_interval': 0.01}}}
            self._db_executor = None

    async def run():
        db = SlowDB()
        w = AuditWriter(FW(db))
        w.record('command_exec', actor='user:1', target_type='command',
                 target_name='/echo')
        w.start()
        assert await asyncio.to_thread(db.entered.wait, 3.0), '后台 flush 未进入 DB'
        stop_task = asyncio.create_task(w.stop())
        await asyncio.sleep(0.02)     # 让 cancel 落在在途 DB await 上
        db.release.set()
        await asyncio.wait_for(stop_task, 3.0)
        assert len(db.rows) == 1, db.rows
        assert w.stats()['written'] == 1, w.stats()
        assert w.stats()['pending'] == 0, w.stats()
        assert w.stats()['write_failures'] == 0, w.stats()

    asyncio.run(run())


def test_wait_drained_waits_for_dequeued_l4_event(tmp_path):
    """事件已从 L4 出队但 worker 仍在 handler 中时，不得判定排空完成。"""
    cfg = {'maxsize': 2000,
           'buffer': {'l1_max_bytes': 512 * 1024, 'sqlite_enabled': True}}

    async def run():
        buf = EventBuffer(cfg, str(tmp_path))
        assert buf._l4_append({'seq': 7, 'raw': {}}, 64) is True
        event, done, source = await buf.get_async()
        assert source == 'l4' and event['seq'] == 7
        drain = asyncio.create_task(buf.wait_drained(1.0))
        await asyncio.sleep(0.05)
        assert drain.done() is False, '事件仍在途，wait_drained 提前返回 True'
        buf.task_done(source)
        assert await asyncio.wait_for(drain, 2.0) is True
        buf.close()

    asyncio.run(run())


def test_cancelled_worker_does_not_ack_wait_true_event(tmp_path):
    """worker 被取消时不能给 wait=True 调用方置 success 假回执。"""
    from framework.core.dispatch import FrameworkDispatchMixin

    class Stub(FrameworkDispatchMixin):
        _event_buffer = None
        _shard_queues = None
        _running = True

    async def run():
        cfg = {'maxsize': 2000,
               'buffer': {'l1_max_bytes': 512 * 1024, 'sqlite_enabled': False,
                          'l2_backend': 'off'}}
        buf = EventBuffer(cfg, str(tmp_path))
        stub = Stub()
        stub._event_buffer = buf
        done = asyncio.get_running_loop().create_future()
        assert await buf.put({'seq': 1}, done) is True
        started = asyncio.Event()

        async def slow_process(event):
            started.set()
            await asyncio.Event().wait()

        stub._process_event = slow_process
        worker = asyncio.create_task(stub._event_worker_loop(0))
        await asyncio.wait_for(started.wait(), 2.0)
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        assert not done.done(), '取消在途事件不能回执 success'
        buf.close()

    asyncio.run(run())


def test_resume_during_probe_timeout_does_not_report_startup_stall(caplog):
    """probe 超时后、进入卡顿判定前 resume，不得产生运行期卡顿 warning。"""
    wd = LoopWatchdog(interval=0.05, threshold=0.05, stall_wait=0.5)
    wd.suspend()
    sent = threading.Event()
    release = threading.Event()

    class FakeLoop:
        def call_soon_threadsafe(self, cb):
            sent.set()

            def later():
                release.wait(2.0)
                cb()

            threading.Thread(target=later, daemon=True).start()

    # 把 resume 精确卡在「probe 已超时、即将进入卡顿判定」的窗口里
    original_enter = wd._enter_stall
    at_enter = threading.Event()
    allow_enter = threading.Event()

    def hooked_enter(*args, **kwargs):
        at_enter.set()
        assert allow_enter.wait(2.0), '测试未放行卡顿判定'
        return original_enter(*args, **kwargs)

    wd._enter_stall = hooked_enter

    with caplog.at_level(logging.WARNING, logger='zcbot'):
        caplog.clear()
        probe = threading.Thread(target=wd._probe, args=(FakeLoop(),),
                                 daemon=True)
        probe.start()
        assert sent.wait(2.0), 'probe 未投递打点'
        assert at_enter.wait(2.0), 'probe 未进入卡顿判定'
        wd.resume()
        allow_enter.set()
        release.set()
        probe.join(timeout=2.0)
        assert not probe.is_alive(), 'probe 未在限定时间内结束'

    warnings = [r.getMessage() for r in caplog.records
                if r.levelno >= logging.WARNING]
    assert not any('事件循环阻塞' in msg for msg in warnings), warnings
    stats = wd.stats()
    assert stats['stalls'] == 0, stats
    assert stats['max_lag_ms'] == 0, stats
