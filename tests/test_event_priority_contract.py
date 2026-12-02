"""插件事件/扩展点优先级契约。

对齐 ALLinSSL 的稳定排序规则：
- 不同优先级：数值小的先执行；
- 同优先级：按插件标识稳定排序，不再退化成加载/注册顺序；
- after 类扩展点：逆序收尾（洋葱模型）。
"""
import asyncio

from framework.ctx import PluginContext
from framework.hooks import HookRegistry
from framework.messaging.event_bus import EventBus


def test_event_bus_priority_then_plugin_name():
    bus = EventBus()
    order = []

    def h(tag):
        def handler(payload):
            order.append(tag)
            return True
        return handler

    bus.subscribe('evt', 'z_plugin', h('z'), priority=50)
    bus.subscribe('evt', 'a_plugin', h('a'), priority=50)
    bus.subscribe('evt', 'early', h('early'), priority=10)

    asyncio.run(bus.aemit('evt', {}))
    assert order == ['early', 'a', 'z']


def test_event_bus_resubscribe_updates_priority():
    bus = EventBus()
    order = []

    def h(tag):
        def handler(payload):
            order.append(tag)
            return True
        return handler

    hz = h('z')
    bus.subscribe('evt', 'z_plugin', hz, priority=90)
    bus.subscribe('evt', 'a_plugin', h('a'), priority=50)
    bus.subscribe('evt', 'z_plugin', hz, priority=10)   # 同 handler 重新订阅

    asyncio.run(bus.aemit('evt', {}))
    assert order == ['z', 'a'], '重复订阅应更新优先级而不是新增一条'


def test_ctx_on_inherits_plugin_priority():
    class FW:
        def __init__(self):
            self.event_bus = EventBus()
            self.db = None
            self.services = None

    fw = FW()
    high = PluginContext('z_high', fw)
    low = PluginContext('a_low', fw)
    high._plugin_priority = 10
    low._plugin_priority = 50
    order = []

    high.on('evt', lambda p: order.append('high') or True)
    low.on('evt', lambda p: order.append('low') or True)

    asyncio.run(fw.event_bus.aemit('evt', {}))
    assert order == ['high', 'low']


def test_hook_same_priority_uses_name_not_registration_order():
    reg = HookRegistry()
    order = []

    def mk(tag):
        def h(*a, **k):
            order.append(tag)
            return True
        return h

    reg.register('x.before', 'z_plugin:event.before', mk('z'), priority=50)
    reg.register('x.before', 'a_plugin:event.before', mk('a'), priority=50)

    asyncio.run(reg.trigger_async('x.before'))
    assert order == ['a', 'z']


def test_after_hook_runs_reverse_order():
    reg = HookRegistry()
    order = []

    def mk(tag):
        def h(*a, **k):
            order.append(tag)
            return True
        return h

    reg.register('message.after_send', 'a_plugin:message.after_send', mk('a'), priority=50)
    reg.register('message.after_send', 'b_plugin:message.after_send', mk('b'), priority=50)

    asyncio.run(reg.trigger_async('message.after_send'))
    assert order == ['b', 'a'], 'after 类扩展点应按 before 的逆序收尾'
