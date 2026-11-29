"""第 15 轮 P0/P1 修复回归：卸载钩子限时、内存估算限流、WebUI 路径校验、共享池准入与总时限。

每条用例在修复前都会失败；只使用内存桩 / 临时目录，不碰 VERSION / 真实 DB。
"""
import os
import sys
import tempfile
import threading
import time
import types
from contextlib import ExitStack
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import framework.loader.lifecycle as lifecycle
import framework.loader.ui as ui
from framework.loader.runtime import _estimate_module_size

# ── P0：阻塞的 on_unload 不得卡死调用方（心跳线程） ──────────────────────

def test_unload_hook_timeout_keeps_call_path_alive():
    """on_unload 永久阻塞；限时返回后第二个钩子仍被调用，入口还能继续工作。"""
    release = threading.Event()
    called = []
    module = types.ModuleType('round15_blocking_unload')

    def blocking_on_unload():
        called.append('on_unload')
        release.wait(10)

    module.on_unload = blocking_on_unload
    module.unregister = lambda: called.append('unregister')

    with mock.patch.object(lifecycle, '_UNLOAD_HOOK_TIMEOUT', 0.2, create=True):
        finished = threading.Event()

        def _call():
            lifecycle.PluginLifecycleMixin._call_unload_hooks(None, 'p', module)
            finished.set()

        t = threading.Thread(target=_call, daemon=True)
        try:
            t.start()
            assert finished.wait(2.0), '卸载钩子阻塞了调用线程（心跳线程将被永久卡住）'
        finally:
            release.set()
            t.join(2)
    assert called == ['on_unload', 'unregister'], f'钩子顺序/覆盖不对: {called}'

    # 限时返回后同一入口必须还能处理下一轮，心跳循环不中断
    module2 = types.ModuleType('round15_normal_unload')
    module2.on_unload = lambda: called.append('on_unload_2')
    lifecycle.PluginLifecycleMixin._call_unload_hooks(None, 'p', module2)
    assert 'on_unload_2' in called, '超时后入口未能继续服务后续卸载'


# ── P1：内存估算不得先 list() 全量物化容器 ───────────────────────────────

def test_estimate_module_size_only_walks_capped_items():
    """大 list / dict 只遍历前 max_items 个，不随容器规模线性物化。"""
    class CountingList(list):
        def __init__(self, items):
            super().__init__(items)
            self.consumed = 0

        def __iter__(self):
            for item in super().__iter__():
                self.consumed += 1
                yield item

    class CountingDict(dict):
        def __init__(self, mapping):
            super().__init__(mapping)
            self.consumed = 0

        def values(self):
            for value in super().values():
                self.consumed += 1
                yield value

    n = 20_000
    big_list = CountingList(range(n))
    big_dict = CountingDict({i: i for i in range(n)})
    module = types.ModuleType('round15_big_module')
    module.BIG_LIST = big_list
    module.BIG_DICT = big_dict

    _estimate_module_size(module)

    assert big_list.consumed <= 4097, (
        f'list 被全量物化: 遍历 {big_list.consumed} 个元素（上限 4096）')
    assert big_dict.consumed <= 4097, (
        f'dict.values 被全量物化: 遍历 {big_dict.consumed} 个元素（上限 4096）')


# ── P1：WebUI 路径不得拼出 plugins 目录之外 ──────────────────────────────

def test_get_plugin_webui_path_rejects_traversal():
    """..、绝对路径、分隔符一律返回 None；合法插件名仍可解析。"""
    with tempfile.TemporaryDirectory() as root:
        plugins = os.path.join(root, 'plugins')
        good = os.path.join(plugins, 'good_plugin-1', 'web')
        os.makedirs(good)
        outside = os.path.join(root, 'outside')
        os.makedirs(os.path.join(outside, 'web'))
        # 让 '..' 与 '..\\outside' 在旧代码下确实能命中一个已存在的 web 目录
        os.makedirs(os.path.join(root, 'web'))

        class _Loader(ui.PluginWebuiMixin):
            def __init__(self, plugins_dir):
                self.plugins_dir = plugins_dir

        loader = _Loader(plugins)
        assert loader.get_plugin_webui_path('good_plugin-1') == good
        for bad in (
            '..',
            os.path.join('..', 'outside'),
            outside,          # Windows 下盘符绝对路径会丢弃 plugins_dir
            'a/b',
            'a\\b',
            '',
            '.',
        ):
            assert loader.get_plugin_webui_path(bad) is None, f'未拒绝非法插件名: {bad!r}'


# ── P1：共享线程池准入有上限、批次等待有总时限 ───────────────────────────

class _CountingExecutor:
    def __init__(self, inner):
        self.inner = inner
        self.calls = 0

    def submit(self, fn, *args):
        self.calls += 1
        return self.inner.submit(fn, *args)


def _patch_budget(stack, counter):
    stack.enter_context(mock.patch.object(ui, '_cards_executor', counter))
    stack.enter_context(mock.patch.object(
        ui, '_pending_slots', threading.BoundedSemaphore(16), create=True))
    stack.enter_context(mock.patch.object(ui, '_BATCH_TIMEOUT', 0.3, create=True))
    stack.enter_context(mock.patch.object(ui, '_MAX_PENDING_TASKS', 16, create=True))


def _run_with_watchdog(call, release):
    """在守护线程里跑批次调用；超过 3 秒判定为未被总时限约束。"""
    outcome = {}

    def _runner():
        outcome['result'] = call()

    t = threading.Thread(target=_runner, daemon=True)
    t0 = time.monotonic()
    t.start()
    try:
        t.join(3.0)
        elapsed = time.monotonic() - t0
        alive = t.is_alive()
    finally:
        release.set()
    assert not alive, f'批次调用未在总时限内返回（{elapsed:.2f}s）'
    return outcome['result'], elapsed


def test_dashboard_cards_batch_is_time_bounded_and_capped():
    """20 个阻塞卡片：提交数受限，整批耗时只受一个总时限约束。"""
    from concurrent.futures import ThreadPoolExecutor

    release = threading.Event()

    def handler():
        release.wait(10)
        return {"value": "ok"}

    cards = [{'handler': handler, 'title': f'c{i}', 'priority': i} for i in range(20)]
    real = ThreadPoolExecutor(max_workers=4)
    counter = _CountingExecutor(real)
    try:
        with ExitStack() as stack:
            _patch_budget(stack, counter)
            holder = type('_Holder', (ui.PluginUiExtensionsMixin,), {})()
            holder._lock = threading.Lock()
            holder._loaded_plugins = {'p': {'dashboard_cards': cards}}
            result, elapsed = _run_with_watchdog(holder.get_dashboard_cards, release)
    finally:
        real.shutdown(wait=True)

    assert len(result) == 20, '超时卡片未全部返回占位结果'
    assert elapsed < 2.0, f'批次总耗时未被总时限约束: {elapsed:.2f}s'
    assert counter.calls <= 16, f'提交数无上界: {counter.calls} > 16'


def test_ui_extensions_batch_is_time_bounded_and_capped():
    """20 个阻塞扩展：提交数受限，整批耗时只受一个总时限约束。"""
    from concurrent.futures import ThreadPoolExecutor

    release = threading.Event()

    def handler(target_id):
        release.wait(10)
        return {"value": "ok"}

    exts = [
        {'key': f'k{i}', 'title': f'k{i}', 'type': 'text', 'handler': handler}
        for i in range(20)
    ]
    real = ThreadPoolExecutor(max_workers=4)
    counter = _CountingExecutor(real)
    try:
        with ExitStack() as stack:
            _patch_budget(stack, counter)
            holder = type('_Holder', (ui.PluginUiExtensionsMixin,), {})()
            holder._lock = threading.Lock()
            holder._loaded_plugins = {'p': {'group_extensions': exts}}
            result, elapsed = _run_with_watchdog(
                lambda: holder.call_ui_extensions('groups', 1), release)
    finally:
        real.shutdown(wait=True)

    assert len(result) == 20, '超时扩展未全部返回占位结果'
    assert elapsed < 2.0, f'批次总耗时未被总时限约束: {elapsed:.2f}s'
    assert counter.calls <= 16, f'提交数无上界: {counter.calls} > 16'


def test_extensions_batch_ids_are_capped():
    """批量接口对 ids 长度设上限，超限请求不触发任何 handler 调用。"""
    from flask import Flask

    import framework.api.dashboard as dashboard

    calls = []
    app = Flask(__name__)
    framework = types.SimpleNamespace(
        plugin_loader=types.SimpleNamespace(
            call_ui_extensions=lambda scope, gid: calls.append((scope, gid)) or {}
        ),
    )
    ctx = types.SimpleNamespace(
        app=app,
        framework=framework,
        db=types.SimpleNamespace(
            query_one=lambda *a, **k: None, query=lambda *a, **k: []),
        require_auth=lambda fn: fn,
        audit_log=lambda *a, **k: None,
        _get_framework_local_version=lambda: '0.0.0',
    )
    dashboard.register(ctx)

    limit = getattr(dashboard, '_MAX_EXTENSION_IDS', 50)
    resp = app.test_client().post(
        '/api/groups/extensions/data', json={'ids': list(range(1, limit + 5))})
    assert resp.status_code == 400, f'批量 ids 未限量: {resp.status_code}'
    assert calls == [], f'超限请求仍调用了插件扩展: {calls}'
