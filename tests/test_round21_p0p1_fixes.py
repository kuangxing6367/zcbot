"""第 21 轮 P0/P1 回归测试。

1. Event.role 查询失败时 fail-closed，不采纳上报的 sender.role（越权）。
2. 命令/关键词明细查询失败时保留上一份完好路由表，签名不在失败时落盘。
3. EventBus.subscriber_names 按 (plugin_name, handler) 元组解包快照。
4. 命名空间开启但 uuid 解析失败时不退回裸号（跨适配器身份串号）。
"""
import asyncio
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import framework.blackbox as bb
from framework.messaging.adapter_registry import AdapterRegistry, namespace_identity
from framework.messaging.event import (
    Event,
    invalidate_group_role_cache,
    invalidate_user_role_cache,
)
from framework.messaging.event_bus import EventBus
from framework.messaging.router import MessageRouter


def test_role_query_failure_discards_reported_owner_role():
    """角色查询抛异常时不能把上报的 owner 当成已核实身份。"""

    class _FailingDb:
        def query_one(self, *args, **kwargs):
            raise RuntimeError('数据库连接断开')

    class _Fw:
        db = _FailingDb()

        def multi_platform_namespace(self):
            return False

    invalidate_user_role_cache()
    invalidate_group_role_cache()
    ev = Event({'type': 'message', 'message_type': 'private', 'user_id': 990077,
                 'message': 'x', 'sender': {'role': 'owner'}}, '')
    ev._framework = _Fw()
    assert ev.role == 'member', '查询失败不能采纳上报的 owner 身份'
    assert ev.is_admin is False, '上报 owner 不能在查询失败时获得管理权限'


def test_rebuild_keeps_old_routes_when_command_query_fails(tmp_path):
    """命令明细查询失败时不能交换空路由表，也不能把签名记为成功。"""
    from framework.database.db import Database
    from framework.database.init_db import auto_init_database
    from framework.database.schema import _auto_create_tables

    db = Database({"type": "sqlite", "path": str(tmp_path / "round21_router.db")})
    auto_init_database(db)
    _auto_create_tables(db)
    db.execute(
        "INSERT INTO commands (plugin_name, pattern, handler, priority, "
        "is_dynamic, is_active, created_at) VALUES (%s, %s, %s, 50, 0, 1, %s)",
        ("echo", "/echo", "handle_echo", "2026-01-01 00:00:00"))

    class _Loader:
        def get_loaded_plugins(self):
            return {"echo": {"priority": 50}}

        def get_plugin_module(self, name):
            return object() if name == "echo" else None

        def _refresh_group_plugin_cache(self):
            pass

    class _Fw:
        def __init__(self):
            self.db = db
            self.plugin_loader = _Loader()

    router = MessageRouter(_Fw())
    router._rebuild_routes()
    assert [c.pattern for c in router._routes["echo"].commands] == ["/echo"]

    # 让签名变化，模拟"有人改了命令"触发重建；否则签名命中会直接跳过重建。
    db.execute(
        "INSERT INTO commands (plugin_name, pattern, handler, priority, "
        "is_dynamic, is_active, created_at) VALUES (%s, %s, %s, 50, 0, 1, %s)",
        ("echo", "/echo2", "handle_echo2", "2026-01-02 00:00:00"))

    original_query = db.query
    detail_attempts = []

    def failing_query(sql, *args, **kwargs):
        if "FROM commands" in sql and "COUNT(" not in sql:
            detail_attempts.append(sql)
            raise RuntimeError("commands 表被锁")
        return original_query(sql, *args, **kwargs)

    db.query = failing_query
    try:
        router._rebuild_routes()
        assert [c.pattern for c in router._routes["echo"].commands] == ["/echo"], (
            "命令查询失败后旧命令必须从路由表中保留")

        detail_attempts.clear()
        router._rebuild_routes()
        assert detail_attempts, "失败后签名不应落盘，第二次刷新仍须尝试重建"
        assert [c.pattern for c in router._routes["echo"].commands] == ["/echo"]
    finally:
        db.query = original_query


def test_rebuild_keeps_old_keyword_rules_when_keyword_query_fails(tmp_path):
    """关键词明细查询失败时不能把旧规则清成空。"""
    from framework.database.db import Database
    from framework.database.init_db import auto_init_database
    from framework.database.schema import _auto_create_tables

    db = Database({"type": "sqlite", "path": str(tmp_path / "round21_keyword.db")})
    auto_init_database(db)
    _auto_create_tables(db)

    class _Loader:
        def get_loaded_plugins(self):
            return {}

        def get_plugin_module(self, name):
            return None

        def _refresh_group_plugin_cache(self):
            pass

    class _Fw:
        def __init__(self):
            self.db = db
            self.plugin_loader = _Loader()

    router = MessageRouter(_Fw())
    router._keyword_rules = ['old-rule']

    original_query = db.query
    keyword_attempts = []

    def failing_query(sql, *args, **kwargs):
        if "FROM dynamic_commands" in sql:
            keyword_attempts.append(sql)
            raise RuntimeError("dynamic_commands 表被锁")
        return original_query(sql, *args, **kwargs)

    db.query = failing_query
    try:
        router._rebuild_routes()
        assert router._keyword_rules == ['old-rule'], (
            "关键词查询失败不能把旧规则覆盖成空")

        keyword_attempts.clear()
        router._rebuild_routes()
        assert keyword_attempts, "关键词查询失败后签名不应落盘，第二次刷新仍须尝试"
    finally:
        db.query = original_query


def test_subscriber_names_returns_distinct_plugin_names():
    """订阅快照元素是二元组，subscriber_names 必须按形状解包并去重保序。"""
    bus = EventBus()
    bus.subscribe('message', 'alpha', lambda p: None)
    bus.subscribe('message', 'beta', lambda p: None)
    bus.subscribe('message', 'alpha', lambda p: None)
    assert bus.subscriber_names('message') == ['alpha', 'beta']


def test_broadcast_blackbox_records_subscriber_names():
    """未命中命令的广播记录里 subscribers 必须列出真实订阅插件。"""
    class _Fw:
        def __init__(self):
            self.db = None
            self.event_bus = EventBus()

    fw = _Fw()
    fw.event_bus.subscribe('message', 'alpha', lambda p: None)
    router = MessageRouter(fw)

    was_enabled = bb.blackbox.enabled
    bb.configure(enabled=True)
    bb.clear()
    try:
        asyncio.run(router._broadcast_message_event(object(), 'x'))
        frames = [f for f in bb.get_frames() if f['stage'] == 'broadcast']
        assert frames, 'broadcast 阶段必须留下黑匣子帧'
        assert 'alpha' in frames[-1]['subs'], '黑匣子必须记录订阅者名单'
    finally:
        bb.configure(enabled=was_enabled)
        bb.clear()


def test_namespace_identity_does_not_fall_back_to_bare_id_when_uuid_unavailable():
    """命名空间开启但 uuid 解析失败时不能退回裸号，且跨适配器仍要隔离。"""
    class _FailingDb:
        def query_one(self, *args, **kwargs):
            raise RuntimeError('drive 表不可读')

        def execute(self, *args, **kwargs):
            raise RuntimeError('drive 表不可写')

    reg = AdapterRegistry(_FailingDb())
    assert reg.ensure('qq_official') == '', '登记失败应返回空 uuid'
    result = namespace_identity(reg, 'qq_official', True, 12345)
    assert result != 12345, '命名空间开启但 uuid 不可用时不能退回裸号'
    assert 'qq_official' in str(result)
    assert result != namespace_identity(reg, 'onebot', True, 12345), (
        '相同裸号在不同适配器下必须得到不同身份')
