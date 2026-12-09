"""round 19 P1 回归：hook 超时保护、配置递归环、坏配置副本上限。"""
import asyncio
import os
import threading
import time
import types

from framework.config import _MAX_BROKEN_COPIES, _env_replace, _make_broken_copy
from framework.hooks import HookRegistry


def test_trigger_async_sync_handler_does_not_block_loop(monkeypatch):
    """同步 handler 阻塞时，事件循环仍能推进其它 task。"""
    from concurrent.futures import ThreadPoolExecutor

    reg = HookRegistry()
    ex = ThreadPoolExecutor(max_workers=2)
    monkeypatch.setattr(HookRegistry, '_SYNC_HOOK_TIMEOUT', 0.15)
    reg._framework = types.SimpleNamespace(_db_executor=ex)

    def blocking():
        time.sleep(0.3)
        return 'done'

    # 用低层 API 注册到指定扩展点（避免依赖全局 registry）
    import framework.hooks as hooks_mod

    saved = getattr(hooks_mod, '_registry', None)
    hooks_mod._registry = reg
    try:
        reg.register('event.before_dispatch', 'blocking', blocking, priority=0, serial=True)

        async def run():
            ticked = []

            async def tick():
                ticked.append(1)

            task = asyncio.create_task(reg.trigger_async('event.before_dispatch'))
            await asyncio.sleep(0.05)
            await asyncio.gather(tick())
            result = await task
            return ticked, result

        ticked, result = asyncio.run(run())
        assert ticked, '阻塞 handler 期间事件循环未能推进其它 task'
        assert result == [False], result  # 短路点超时 fail-closed
    finally:
        hooks_mod._registry = saved
        ex.shutdown(wait=True)


def test_trigger_sync_guard_timeout_cancels_future(monkeypatch):
    """短路 async guard 超时后 future 应被取消，不在途堆积。"""
    reg = HookRegistry()
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    reg._framework = types.SimpleNamespace(loop=loop, _db_executor=None)
    monkeypatch.setattr(HookRegistry, '_SYNC_HOOK_TIMEOUT', 0.05)

    cancelled = []

    async def stuck():
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.append(1)
            raise

    import framework.hooks as hooks_mod

    saved = getattr(hooks_mod, '_registry', None)
    hooks_mod._registry = reg
    try:
        reg.register('event.before_dispatch', 'stuck', stuck, priority=0, serial=True)
        result = reg.trigger_sync('event.before_dispatch')
        assert result == [False], result
        time.sleep(0.1)
        assert cancelled, '超时后 guard future 未被取消'
    finally:
        hooks_mod._registry = saved
        loop.call_soon_threadsafe(loop.stop)
        thread.join(3)


def test_env_replace_self_reference_no_recursion():
    """YAML 自引用别名不能让 _env_replace 抛裸 RecursionError。"""
    cyclic = []
    cyclic.append(cyclic)
    data = {'a': cyclic, 'b': '${ZCBOT_TEST_MISSING_ENV:-fallback}'}
    out = _env_replace(data)
    assert out['a'][0] is cyclic, '自引用应指向原容器，递归已被阻断'
    assert out['b'] == 'fallback'


def test_broken_copies_are_bounded(tmp_path, monkeypatch):
    """坏配置副本数不得超过上限。"""
    import framework.config as cfg_mod

    monkeypatch.setattr(cfg_mod, '_MAX_BROKEN_COPIES', 3)
    src = tmp_path / 'config.yaml'
    src.write_text('bad: [\n', encoding='utf-8')

    for i in range(8):
        cfg_mod._make_broken_copy(str(src))
        time.sleep(0.01)

    copies = list(tmp_path.glob('config.yaml.broken.*'))
    assert len(copies) <= 3, f'副本数超限: {len(copies)}'


def test_trigger_async_survives_executor_shutdown():
    """共享 executor 已 shutdown 时同步 handler 仍要执行，不能被静默丢弃。"""
    from concurrent.futures import ThreadPoolExecutor

    from framework.hooks import HookPoints

    reg = HookRegistry()
    ex = ThreadPoolExecutor(max_workers=2)
    reg._framework = types.SimpleNamespace(_db_executor=ex)
    got = []

    def record(event):
        got.append(event)

    reg.register(HookPoints.EVENT_BEFORE_DISPATCH, 'media:record', record)
    ex.shutdown(wait=True)
    asyncio.run(reg.trigger_async(HookPoints.EVENT_BEFORE_DISPATCH, {'id': 1}, 'bot-a'))
    assert got == [{'id': 1}], got
