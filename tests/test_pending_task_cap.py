"""逃逸出 worker 的通知型任务有在途上限。

after_message_sent 与非短路扩展点的 async handler 共用 _pending_tasks 和统一上限；
超限时只丢弃通知，不影响消息本身。告警按 60s 节流，首次立即报。
"""
import asyncio
import logging
import threading
import time

import pytest

from framework.core.dispatch import FrameworkDispatchMixin
from framework.hooks import HookPoints, HookRegistry

_WARN = '在途通知任务已达上限'


class _GateEventBus:
    def __init__(self, gate):
        self.gate = gate
        self.calls = 0

    async def aemit(self, point, payload):
        self.calls += 1
        await self.gate.wait()


def _dispatch_fw(gate):
    fw = FrameworkDispatchMixin()
    fw.loop = asyncio.get_running_loop()
    fw.event_bus = _GateEventBus(gate)
    fw._pending_tasks = set()
    fw._pending_cap_dropped = 0
    fw._last_pending_warn = 0.0
    return fw


def _sent(fw):
    fw._on_message_sent('default', 'send_msg', {}, {'retcode': 0})


@pytest.fixture
def bg_loop():
    """供 trigger_sync 的 run_coroutine_threadsafe 使用（主测试线程不能阻塞自身 loop）。"""
    loop = asyncio.new_event_loop()
    ready = threading.Event()

    def run():
        asyncio.set_event_loop(loop)
        # 由 loop 自己置位，避免 run_forever 之前的窗口里 loop.is_running() 为 False
        loop.call_soon(ready.set)
        loop.run_forever()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert ready.wait(5)
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=5)
    loop.close()


async def test_pending_cap_blocks_new_tasks_and_warns_once(monkeypatch, caplog):
    """在途数达到上限后不再创建任务，告警只打一次（60s 节流）。"""
    monkeypatch.setattr('framework.core.dispatch.PENDING_TASK_CAP', 2)
    gate = asyncio.Event()
    fw = _dispatch_fw(gate)

    with caplog.at_level(logging.WARNING, logger='zcbot'):
        for _ in range(5):
            _sent(fw)
    await asyncio.sleep(0)  # 让已创建的任务真正进入 aemit

    warns = [r for r in caplog.records if _WARN in r.getMessage()]
    assert len(warns) == 1, [r.getMessage() for r in caplog.records]
    assert 'after_message_sent' in warns[0].getMessage()
    assert '当前 2' in warns[0].getMessage()
    assert len(fw._pending_tasks) == 2
    assert fw.event_bus.calls == 2

    gate.set()
    await asyncio.gather(*tuple(fw._pending_tasks))


async def test_completed_tasks_release_pending_slots(monkeypatch):
    """任务完成后在途数回落，后续通知能正常创建。"""
    monkeypatch.setattr('framework.core.dispatch.PENDING_TASK_CAP', 1)
    gate = asyncio.Event()
    fw = _dispatch_fw(gate)

    _sent(fw)
    assert len(fw._pending_tasks) == 1
    _sent(fw)  # 满额：只丢通知
    assert len(fw._pending_tasks) == 1

    gate.set()
    await asyncio.gather(*tuple(fw._pending_tasks))
    assert fw._pending_tasks == set()

    _sent(fw)
    assert len(fw._pending_tasks) == 1
    await asyncio.gather(*tuple(fw._pending_tasks))


async def test_failed_task_still_releases_pending_slot(monkeypatch, caplog):
    """任务抛异常时 done callback 仍 discard，后续通知不受影响。"""
    monkeypatch.setattr('framework.core.dispatch.PENDING_TASK_CAP', 1)
    fw = _dispatch_fw(asyncio.Event())

    class _BoomEventBus:
        async def aemit(self, point, payload):
            raise RuntimeError('boom')

    fw.event_bus = _BoomEventBus()
    _sent(fw)
    assert len(fw._pending_tasks) == 1

    with caplog.at_level(logging.ERROR, logger='zcbot'):
        results = await asyncio.gather(*tuple(fw._pending_tasks), return_exceptions=True)
    assert any(isinstance(r, RuntimeError) for r in results)
    await asyncio.sleep(0)  # 让 done callback 全部落地
    assert fw._pending_tasks == set()

    gate = asyncio.Event()
    gate.set()
    fw.event_bus = _GateEventBus(gate)
    _sent(fw)
    assert len(fw._pending_tasks) == 1
    await asyncio.gather(*tuple(fw._pending_tasks))


def test_short_circuit_async_hook_still_vetoes_under_cap(monkeypatch, bg_loop):
    """短路点的 async handler 仍同步等待结果并一票否决，不进在途集合。"""
    monkeypatch.setattr('framework.core.dispatch.PENDING_TASK_CAP', 1)
    fw = type('FW', (), {})()
    fw.loop = bg_loop
    fw._pending_tasks = set()
    hooks = HookRegistry(fw)
    seen = []

    async def veto(*args):
        seen.append('veto')
        return False

    async def later(*args):
        seen.append('later')
        return True

    hooks.register(HookPoints.EVENT_BEFORE_DISPATCH, 't:veto', veto, priority=10)
    hooks.register(HookPoints.EVENT_BEFORE_DISPATCH, 't:later', later, priority=20)

    results = hooks.trigger_sync(HookPoints.EVENT_BEFORE_DISPATCH, {'id': 1})

    assert results == [False]
    assert seen == ['veto']
    assert fw._pending_tasks == set()


def test_non_short_async_hook_uses_same_cap_and_releases(monkeypatch, bg_loop, caplog):
    """非短路 async handler 走统一登记入口，超限告警并丢弃通知。"""
    monkeypatch.setattr('framework.core.dispatch.PENDING_TASK_CAP', 1)
    release = threading.Event()
    started = threading.Event()
    fw = type('FW', (), {})()
    fw.loop = bg_loop
    fw._pending_tasks = set()
    hooks = HookRegistry(fw)

    async def slow(*args):
        started.set()
        await asyncio.to_thread(release.wait, 5)

    hooks.register(HookPoints.ACTION_AFTER, 't:slow', slow)
    with caplog.at_level(logging.WARNING, logger='zcbot'):
        assert hooks.trigger_sync(HookPoints.ACTION_AFTER, 'a') == [None]
        assert started.wait(5)
        assert len(fw._pending_tasks) == 1
        assert hooks.trigger_sync(HookPoints.ACTION_AFTER, 'b') == [None]

    warns = [r for r in caplog.records if _WARN in r.getMessage()]
    assert len(warns) == 1, [r.getMessage() for r in caplog.records]
    assert 'action.after' in warns[0].getMessage()

    release.set()
    deadline = time.monotonic() + 5
    while fw._pending_tasks and time.monotonic() < deadline:
        time.sleep(0.01)
    assert fw._pending_tasks == set()
