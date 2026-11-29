"""回归测试：round_27 两条 P1 修复（全员禁言动作面分流、异步任务在途上限）。"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from framework.ctx import PluginContext
from framework.ctx import base as ctx_base
from framework.ctx.messaging import PluginMessagingMixin
from framework.messaging.protocol import ActionProxy


class _Caller:
    """只有 call/acall 的协议中立调用器。"""

    def __init__(self):
        self.calls = []

    def call(self, action, bot=None, **params):
        self.calls.append((action, bot, params))
        return {'ok': True}

    async def acall(self, action, bot=None, **params):
        self.calls.append((action, bot, params))
        return {'ok': True}


class _ActCtx(PluginMessagingMixin):
    """只提供 actions 的最小 ctx。"""

    def __init__(self, act):
        self._act = act

    @property
    def actions(self):
        return self._act


def test_mute_all_through_action_proxy_forwards_kwargs_without_type_error():
    """ActionProxy 动态签名是 (bot=None, **params)，位置传参会与 bot= 冲突。"""
    caller = _Caller()
    ctx = _ActCtx(ActionProxy(caller, default_bot='bot-r27'))

    assert ctx.mute_all(123, enable=True) == {'ok': True}
    assert ctx.mute_all(456, enable=False) == {'ok': True}

    assert caller.calls == [
        ('set_group_whole_ban', 'bot-r27', {'group_id': 123, 'enable': True}),
        ('set_group_whole_ban', 'bot-r27', {'group_id': 456, 'enable': False}),
    ], caller.calls


def test_mute_all_keeps_positional_call_on_typed_api():
    """类型化 onebot_api 有固定签名，分流后仍按位置调用，参数落点不变。"""

    class TypedApi:
        def __init__(self):
            self.calls = []

        def set_group_whole_ban(self, group_id, enable=True, bot=None):
            self.calls.append((group_id, enable, bot))
            return {'ok': True}

    api = TypedApi()
    ctx = _ActCtx(api)

    assert ctx.mute_all(789, enable=False) == {'ok': True}
    assert api.calls == [(789, False, None)], api.calls


class _FW:
    """PluginContext 所需的最小框架桩。"""

    def __init__(self):
        self.db = None
        self.services = None


def test_run_async_rejects_submissions_past_global_inflight_cap(monkeypatch):
    """在途名额耗尽后必须拒绝提交，而不是继续往无界工作队列里堆。

    用独占线程池与信号量替掉模块级单例：全量套件里大量用例会停机并调用
    `shutdown_async_executor()`，共享池被关后这条用例会随机红（不是产品缺陷）。
    """
    cap = 32
    executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix='test-r27')
    monkeypatch.setattr(ctx_base, '_async_executor', executor)
    monkeypatch.setattr(ctx_base, '_MAX_ASYNC_TASKS', cap)
    monkeypatch.setattr(ctx_base, '_async_slots', threading.BoundedSemaphore(cap))
    try:
        ctx = PluginContext('plugin-r27', _FW())
        gate = threading.Event()
        accepted = []
        rejected = 0
        for _ in range(cap + 16):
            try:
                accepted.append(ctx.run_async(gate.wait, 30))
            except RuntimeError:
                rejected += 1

        try:
            assert rejected > 0, '超过在途上限后仍然接受提交（无界排队）'
            assert len(accepted) <= cap, accepted
        finally:
            gate.set()
            for fut in accepted:
                fut.result(timeout=5)

        # 任务结束后名额归还；重试以避开 done callback 与 result() 之间的微小竞态。
        deadline = time.monotonic() + 5
        while True:
            try:
                assert ctx.run_async(lambda: 42).result(timeout=5) == 42
                break
            except RuntimeError:
                assert time.monotonic() < deadline, '任务结束后在途名额未归还'
                time.sleep(0.01)
    finally:
        executor.shutdown(wait=True, cancel_futures=True)
