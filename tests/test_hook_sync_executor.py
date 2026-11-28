"""trigger_sync 的非短路同步 handler 不能卡住事件循环。

缺陷：非短路点的同步 handler 在 trigger_sync 里内联执行，插件写 time.sleep
或同步阻塞 IO 时，事件循环上的命令、Web 响应、消息 worker 一起停摆。
"""
import asyncio
import concurrent.futures
import threading
import time

import pytest

from framework.hooks import HookPoints, HookRegistry


@pytest.fixture
def hook_registry():
    """自带线程池，避开全量测试里 Framework.stop() 关闭的全局池。"""
    framework = type('FW', (), {})()
    framework.loop = None
    framework._db_executor = concurrent.futures.ThreadPoolExecutor(
        max_workers=2, thread_name_prefix='zchook-test')
    registry = HookRegistry(framework)
    yield registry
    framework._db_executor.shutdown(wait=True)


def test_non_short_sync_handler_does_not_block_event_loop(hook_registry):
    """非短路同步 handler 阻塞 1 秒时，事件循环仍应继续推进。"""
    hooks = hook_registry
    entered = threading.Event()

    def blocking_handler(*args):
        entered.set()
        time.sleep(1.0)
        return 'late'

    hooks.register(HookPoints.ACTION_AFTER, 'evil:blocking', blocking_handler)

    async def scenario():
        loop = asyncio.get_running_loop()
        ticks = 0
        stop = False

        async def ticker():
            nonlocal ticks
            while not stop:
                ticks += 1
                await asyncio.sleep(0.01)

        tick_task = asyncio.create_task(ticker())
        await asyncio.sleep(0)
        start = loop.time()
        results = hooks.trigger_sync(HookPoints.ACTION_AFTER, 'a', 'b', {})
        trigger_elapsed = loop.time() - start
        # handler 仍在线程池里睡 1 秒，这段时间循环必须还能跑 ticker
        await asyncio.sleep(0.2)
        mid_elapsed = loop.time() - start
        mid_ticks = ticks
        stop = True
        await tick_task
        await asyncio.sleep(0.85)  # 等线程池里的 handler 收尾，不跨测试残留
        return trigger_elapsed, mid_elapsed, mid_ticks, results

    trigger_elapsed, mid_elapsed, mid_ticks, results = asyncio.run(scenario())

    assert entered.is_set()
    assert trigger_elapsed < 0.5, f'trigger_sync 被阻塞了 {trigger_elapsed:.3f}s'
    assert mid_elapsed < 0.6, f'事件循环被阻塞了 {mid_elapsed:.3f}s'
    assert mid_ticks >= 5, f'handler 执行期间循环只推进了 {mid_ticks} 拍'
    assert results == [None], results


def test_non_short_sync_handler_exception_does_not_stop_later_handlers(hook_registry):
    """非短路同步 handler 抛异常要被隔离，后续 handler 照常跑。"""
    hooks = hook_registry
    seen = []
    fail_threads = []

    def boom(*args):
        fail_threads.append(threading.current_thread().name)
        raise RuntimeError('boom')

    def later(*args):
        seen.append('later')

    hooks.register(HookPoints.ACTION_AFTER, 'evil:boom', boom, priority=10)
    hooks.register(HookPoints.ACTION_AFTER, 'core:later', later, priority=20)

    async def scenario():
        results = hooks.trigger_sync(HookPoints.ACTION_AFTER, 'a', 'b', {})
        await asyncio.sleep(0.05)  # 给线程池里的异常 handler 一点时间
        return results

    results = asyncio.run(scenario())

    assert seen == ['later'], seen
    assert len(results) == 2, results
    assert fail_threads and fail_threads[0] != threading.current_thread().name, (
        f'同步 handler 仍在调用线程内执行: {fail_threads}'
    )


def test_short_circuit_sync_handler_false_still_vetoes(hook_registry):
    """短路点的同步 handler 仍要串等结果，返回 False 终止链。"""
    hooks = hook_registry
    seen = []

    def guard(event):
        seen.append('guard')
        return False

    def later(event):
        seen.append('later')

    hooks.register(HookPoints.EVENT_BEFORE_DISPATCH, 'evil:guard', guard, priority=10)
    hooks.register(HookPoints.EVENT_BEFORE_DISPATCH, 'core:later', later, priority=20)

    results = hooks.trigger_sync(HookPoints.EVENT_BEFORE_DISPATCH, {'id': 1})

    assert seen == ['guard'], seen
    assert results == [False], results


def test_non_short_sync_handler_timeout_becomes_none_without_blocking_next(hook_registry, caplog):
    """超时只记 WARNING 并按 None 处理，不能挡住后面的 handler。"""
    hooks = hook_registry
    hooks._SYNC_HOOK_TIMEOUT = 0.05
    seen = []

    def slow(event):
        time.sleep(0.4)

    def later(event):
        seen.append('later')

    hooks.register(HookPoints.ACTION_AFTER, 'evil:slow', slow, priority=10)
    hooks.register(HookPoints.ACTION_AFTER, 'core:later', later, priority=20)

    results = hooks.trigger_sync(HookPoints.ACTION_AFTER, 'a')

    assert seen == ['later'], seen
    assert results == [None, None], results
    assert any(r.levelname == 'WARNING' and '超时' in r.message for r in caplog.records)
