"""adapter_for_source 来源归属稳定性回归。

背景：高并发/积压突发时，来源连接（如 OneBot 的 bot_1）在积压消息真正被处理前
可能已经断开或正在重连，在线列表里查不到该来源，ctx.actions 随即抛
RuntimeError「事件来源 [bot_1] 没有可用适配器，拒绝回落到全局 API」。
修复原则：
  - 在线匹配仍优先；
  - 连接抖动时用「已知历史来源 / 已记录归属」兜底，仍限定同一适配器，不跨协议端；
  - 从未归属过的来源依旧返回 None（拒绝串线语义不变）。
"""
import threading

from framework.messaging.protocol import ProtocolAdapter, ServiceRegistry


class _FakeAdapter(ProtocolAdapter):
    def __init__(self, adapter_id='fake_a', bots=None, known=None, bot_name=''):
        self.adapter_id = adapter_id
        self.bot_name = bot_name
        self._bots = list(bots or [])
        self._known = None if known is None else list(known)

    async def handle_event(self, raw_event, bot_name):
        return None

    async def call_api(self, action, bot=None, **params):
        return {'status': 'ok'}

    def get_connected_bots(self):
        return list(self._bots)

    def get_known_bots(self):
        if self._known is None:
            return super().get_known_bots()
        return list(self._known)

    def start(self):
        pass

    async def stop(self):
        pass


def _adapter(adapter_id='fake_a', bots=None, known=None, bot_name=''):
    return _FakeAdapter(adapter_id=adapter_id, bots=bots, known=known, bot_name=bot_name)


def test_online_match_and_owner_fallback_after_disconnect():
    reg = ServiceRegistry()
    a = _adapter('fake_a', bots=['bot_1'])
    reg.register('protocol_adapter', a)

    assert reg.adapter_for_source('bot_1') is a

    # 连接抖动：在线列表空了，但来源归属已记录，仍应解析到同一适配器
    a._bots = []
    assert reg.adapter_for_source('bot_1') is a


def test_known_bots_covers_first_event_after_disconnect():
    """首个事件在连接断开后才被处理（owner 缓存尚未记录），靠历史名单兜底。"""
    reg = ServiceRegistry()
    a = _adapter('fake_a', bots=[], known=['bot_1'])
    reg.register('protocol_adapter', a)
    assert reg.adapter_for_source('bot_1') is a


def test_unknown_source_still_none_no_cross_talk():
    reg = ServiceRegistry()
    a = _adapter('fake_a', bots=['bot_1'])
    reg.register('protocol_adapter', a)

    assert reg.adapter_for_source('nope') is None
    assert reg.adapter_for_source(None) is None
    assert reg.adapter_for_source('') is None
    # 另一个适配器的来源不会误落到 a
    b = _adapter('fake_b', bots=['bot_2'])
    reg.register('protocol_adapter_2', b)
    assert reg.adapter_for_source('bot_2') is b


def test_multi_adapter_owner_fallback_stays_in_own_adapter():
    reg = ServiceRegistry()
    a = _adapter('fake_a', bots=['bot_a'])
    b = _adapter('fake_b', bots=['bot_b'])
    reg.register('protocol_adapter', a)
    reg.register('protocol_adapter_2', b)

    assert reg.adapter_for_source('bot_a') is a
    assert reg.adapter_for_source('bot_b') is b

    # 两端同时抖动（完全断线）时，仍各自回到自己的适配器，不互相串线
    a._bots = []
    b._bots = []
    assert reg.adapter_for_source('bot_a') is a
    assert reg.adapter_for_source('bot_b') is b


def test_owner_cache_invalidated_on_remove_and_replace():
    reg = ServiceRegistry()
    a = _adapter('fake_a', bots=['bot_1'])
    reg.register('protocol_adapter', a)
    assert reg.adapter_for_source('bot_1') is a

    reg.remove('protocol_adapter')
    assert reg.adapter_for_source('bot_1') is None

    # 同 adapter_id 换成新实例：旧归属缓存失效
    a2 = _adapter('fake_a', bots=['bot_1'])
    reg.register('protocol_adapter', a2)
    assert reg.adapter_for_source('bot_1') is a2
    a2._bots = []
    # 新实例的归属是它自己，而不是已被替换的旧实例
    assert reg.adapter_for_source('bot_1') is a2


def test_bot_name_attribute_match():
    reg = ServiceRegistry()
    a = _adapter('fake_a', bots=[], bot_name='fixed_bot')
    reg.register('protocol_adapter', a)
    assert reg.adapter_for_source('fixed_bot') is a


def test_register_adapter_extra_instance_and_multi_instance_ids():
    from adapt.onebot11.main import OneBotAdapter

    reg = ServiceRegistry()
    a = _adapter('fake_a', bots=['bot_a'])
    b = _adapter('onebot:2', bots=['bot_1'])
    reg.register('protocol_adapter', a)
    reg.register_adapter(b)

    # 额外实例不占服务键，但能被来源路由命中
    assert reg.get('adapter:onebot:2') is None
    assert reg.adapter_for_source('bot_1') is b
    assert reg.adapter_for_source('bot_a') is a

    # 多实例 _connection_id 必须唯一
    fw = type('FW', (), {'config': {'onebot': {}}, 'build_ssl_context': lambda self: None})()
    i0 = OneBotAdapter(fw, config={'listen_host': '127.0.0.1', 'listen_port': 0}, instance_index=0)
    i1 = OneBotAdapter(fw, config={'listen_host': '127.0.0.1', 'listen_port': 0}, instance_index=1)
    assert i0._connection_id() == 'onebot'
    assert i1._connection_id() == 'onebot:2'
    assert i0._connection_id() != i1._connection_id()


def test_onebot_ws_server_known_bots_history():
    from adapt.onebot11.main import _MAX_KNOWN_BOTS, OneBotWebSocketServer

    srv = OneBotWebSocketServer({'listen_host': '127.0.0.1', 'listen_port': 0}, None, None)
    assert srv.get_connected_bots() == []
    assert srv.get_known_bots() == []

    srv._remember_bot('bot_1')
    # 未在线，但历史名可查
    assert srv.get_connected_bots() == []
    assert srv.get_known_bots() == ['bot_1']

    # 在线名也包含在已知列表（同一来源不重复）
    with srv._lock:
        srv._connections['bot_2'] = object()
    assert srv.get_known_bots() == ['bot_1', 'bot_2']
    assert set(srv.get_connected_bots()) == {'bot_2'}

    # 容量上限：超限后保留最近的，不会无限增长
    for i in range(_MAX_KNOWN_BOTS + 50):
        srv._remember_bot(f'flood_{i}')
    known = srv.get_known_bots()
    assert len(known) <= _MAX_KNOWN_BOTS + 1
    assert 'flood_1049' in known
    assert 'bot_1' not in known


def test_ctx_actions_resolves_source_after_disconnect_but_rejects_unknown():
    """ctx.actions 在来源短暂离线后仍解析到原适配器；未知来源继续显式失败。"""
    from framework.ctx.base import PluginContext
    from framework.runtime import current_source_var

    reg = ServiceRegistry()
    a = _adapter('onebot', bots=['bot_1'])
    reg.register('protocol_adapter', a)

    class _FW:
        db = object()
        services = reg
        config = {}

    ctx = PluginContext('demo', _FW())

    token = current_source_var.set('bot_1')
    try:
        assert ctx.actions is not None
    finally:
        current_source_var.reset(token)

    # 连接断开（积压消息延迟处理）后仍能解析到原适配器，不再抛「没有可用适配器」
    a._bots = []
    token = current_source_var.set('bot_1')
    try:
        assert ctx.actions is not None
    finally:
        current_source_var.reset(token)

    # 从未归属过的来源仍严格拒绝，不回落全局
    token = current_source_var.set('stranger')
    try:
        raised = False
        try:
            _ = ctx.actions
        except RuntimeError:
            raised = True
        assert raised, '未知来源必须拒绝'
    finally:
        current_source_var.reset(token)


def test_api_caller_unknown_bot_does_not_fall_back():
    """显式来源找不到同名连接时不得回落到其它连接（防多账号串线）。"""
    from adapt.onebot11.main import ApiCaller

    caller = ApiCaller()
    c1 = caller.register_connection('bot_1')
    c1.set_ws(object())
    c2 = caller.register_connection('bot_2')
    c2.set_ws(object())
    assert caller.get_connection('bot_1') is c1
    assert caller.get_connection('bot_2') is c2
    assert caller.get_connection('bot_x') is None
    # 未指定来源：保持旧的任意可用连接行为
    assert caller.get_connection() in (c1, c2)
    assert caller.get_connection(None) in (c1, c2)


def test_concurrent_register_remove_and_lookup_no_error():
    reg = ServiceRegistry()
    a = _adapter('fake_a', bots=['bot_1'])
    reg.register('protocol_adapter', a)
    errors = []

    def reader():
        try:
            for _ in range(2000):
                reg.adapter_for_source('bot_1')
                reg.adapter_for_source('nope')
                reg.protocol_adapters()
        except Exception as e:
            errors.append(e)

    def writer():
        try:
            for i in range(200):
                reg.register(f'temp_{i % 5}', _adapter(f'fake_x{i % 3}', bots=['bot_x']))
                reg.remove(f'temp_{i % 5}')
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=reader) for _ in range(4)]
    threads.append(threading.Thread(target=writer))
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors, errors
    assert reg.adapter_for_source('bot_1') is a
