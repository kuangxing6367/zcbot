"""回归测试：round_28 审计的一条 P0 + 两条 P1 修复（framework/ctx）。

- get_user_role 的身份查询部分失败不能被后置命中的 owner/admin 覆盖。
- call_async 忽略 Future 时协程异常必须留 ERROR 日志。
- ctx.on 必须能逐个退订，避免运行期动态订阅无界增长。
"""
import asyncio
import logging
import threading

from framework.ctx import PluginContext
from framework.messaging.event_bus import EventBus


class _FW:
    """PluginContext 所需的最小框架桩。"""

    def __init__(self, db=None, loop=None, event_bus=None):
        self.db = db
        self.services = None
        self.loop = loop
        self.event_bus = event_bus


def test_get_user_role_failed_blacklist_check_not_overshadowed_by_owner(caplog):
    """前置 blacklist 查询失败 + 后置 owner 命中时必须 fail-closed 返回 blacklist。"""
    class PartialFailureDB:
        def query_one(self, sql, params=None):
            if 'SELECT is_blacklist FROM users' in sql:
                raise OSError('db connection lost')
            if 'SELECT role FROM group_members' in sql:
                return {'role': 'owner'}
            return None

    ctx = PluginContext('plugin-r28', _FW(db=PartialFailureDB()))

    # 本用例只关心 fail-closed 与告警可见。全量套件里 root 上的日志合并器
    # 会把同类 WARNING 合并掉（单跑没有前置重复所以能过），caplog 就收不到
    # 本用例的日志。挂一个独立 handler 并临时关闭 propagate，绕开合并器。
    zlog = logging.getLogger('zcbot')
    captured = []

    class _Capture(logging.Handler):
        def emit(self, record):
            captured.append(record.getMessage())

    handler = _Capture()
    old_propagate = zlog.propagate
    old_level = zlog.level
    zlog.addHandler(handler)
    zlog.propagate = False
    zlog.setLevel(logging.WARNING)
    try:
        assert ctx.get_user_role(2002, 1001) == 'blacklist'
        text = '\n'.join(captured)
        assert 'get_user_role' in text and '2002' in text, text
    finally:
        zlog.removeHandler(handler)
        zlog.propagate = old_propagate
        zlog.setLevel(old_level)


def test_call_async_logs_exception_when_future_is_ignored(caplog):
    """忽略返回的 Future 时协程异常必须落 ERROR 日志，不能静默丢失。"""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        ctx = PluginContext('plugin-r28', _FW(loop=loop))
        done = threading.Event()

        async def boom():
            raise RuntimeError('boom-in-background')

        with caplog.at_level(logging.ERROR, logger='zcbot'):
            fut = ctx.call_async(boom())
            # 业务侧按公开契约忽略结果；这里只等任务结束触发回调。
            fut.add_done_callback(lambda _f: done.set())
            assert done.wait(timeout=5), '后台协程未完成'
        errors = [r.getMessage() for r in caplog.records
                  if r.levelno >= logging.ERROR]
        assert any('boom-in-background' in m for m in errors), errors
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)
        loop.close()


async def test_off_unsubscribes_one_handler_without_affecting_others():
    """动态订阅必须能逐个撤销：off 掉一个闭包后其余订阅者照常触发。"""
    bus = EventBus()
    ctx = PluginContext('plugin-r28', _FW(event_bus=bus))
    calls = []

    async def h1(payload):
        calls.append('h1')

    async def h2(payload):
        calls.append('h2')

    async def h3(payload):
        calls.append('h3')

    ctx.on('tick', h1)
    ctx.on('tick', h2)
    ctx.on('tick', h3)
    assert bus.subscribers_of('tick') == 3

    ctx.off('tick', h2)
    assert bus.subscribers_of('tick') == 2

    await ctx.aemit('tick', {})
    assert sorted(calls) == ['h1', 'h3'], calls
