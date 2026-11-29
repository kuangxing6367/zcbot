"""第 14 轮 P1 修复回归：群开关缓存并发刷新、register 期间被卸载、热重载复活禁用插件。

每条用例在修复前都会失败；只使用内存桩，不碰 VERSION / 真实 DB。
"""
import os
import sys
import threading
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from framework.loader.base import PluginLoader
from framework.loader.lifecycle import PluginLifecycleMixin
from framework.loader.runtime import PluginRuntimeMixin
from framework.loader.ui import PluginGroupSettingsMixin

# ── 1. 刷新读旧行 + 整体替换不能吞掉并行开关写入 ────────────────────────

def test_group_cache_refresh_does_not_swallow_concurrent_toggle():
    """刷新在 db.query 阻塞时另一线程写入开关；旧代码整体替换会恢复成旧值。"""
    class _Db:
        def __init__(self):
            self.rows = {(1, 'p'): 1}
            self.refresh_entered = threading.Event()
            self.release_refresh = threading.Event()
            self.write_done = threading.Event()
            self.block_refresh = False

        def query(self, sql, params=None):
            # 先拍旧快照再阻塞：模拟刷新线程已经读到旧行
            snapshot = [
                {'group_id': g, 'plugin_name': p, 'enabled': e}
                for (g, p), e in self.rows.items()
            ]
            if self.block_refresh:
                self.refresh_entered.set()
                assert self.release_refresh.wait(5), '刷新查询未被释放'
                self.block_refresh = False
            return snapshot

        def execute(self, sql, params=None):
            gid, name, enabled = params[0], params[1], params[2]
            self.rows[(gid, name)] = enabled
            self.write_done.set()

    class _Holder(PluginGroupSettingsMixin):
        def __init__(self, db):
            self.db = db
            self._group_plugin_cache = {}
            self._group_plugin_cache_time = 0
            self._group_cache_ttl = 30

    db = _Db()
    holder = _Holder(db)
    db.block_refresh = True

    def _refresh():
        holder._refresh_group_plugin_cache()

    t_refresh = threading.Thread(target=_refresh)
    t_refresh.start()
    assert db.refresh_entered.wait(5), '刷新没有进入查询'

    def _write():
        holder.set_group_plugin_enabled('p', 1, False)

    t_write = threading.Thread(target=_write)
    t_write.start()
    # 旧代码写入立刻完成；修复后写入会被专用锁挡住直到刷新结束
    db.write_done.wait(1.0)
    db.release_refresh.set()

    t_refresh.join(5)
    t_write.join(5)
    assert not t_refresh.is_alive() and not t_write.is_alive(), '刷新/写入线程未退出'
    assert holder.is_plugin_enabled_for_group_cached('p', 1) is False, (
        '并发开关写入被刷新缓存吞掉')


# ── 2. register 阻塞期间被卸载，不得把命令/任务/on_loaded 写回 ──────────

def test_register_commands_aborts_when_plugin_unloaded_midway():
    """register_func 阻塞时另一线程 unload；旧代码随后回写幽灵命令与任务。"""
    sync_calls = []
    hook_calls = []
    register_entered = threading.Event()
    release_register = threading.Event()
    unloaded = threading.Event()

    class _Db:
        def execute(self, sql, params=None):
            pass

    class _Framework:
        def __init__(self):
            self.db = _Db()
            self.scheduler = None
            self.router = types.SimpleNamespace(_invalidate_cache=lambda: None)
            self.event_bus = types.SimpleNamespace(unsubscribe_plugin=lambda name: None)
            self.hooks = types.SimpleNamespace(clear_plugin=lambda name: None)

        def unregister_raw_message_handlers(self, name):
            pass

    class _Holder(PluginLifecycleMixin):
        def __init__(self):
            self.framework = _Framework()
            self.db = self.framework.db
            self.plugins_dir = '/tmp/plugins'
            self._lock = threading.Lock()
            self._loaded_plugins = {}
            self._failed_mtimes = {}
            self._plugin_mtimes = {}
            self._missing_deps = {}
            self._conflict_deps = {}
            self._isolated_plugins = set()
            self.clear_override_webui = lambda name: None
            self._release_plugin_api_routes = lambda name: None
            self._purge_plugin_modules = lambda name, path: None
            self._sync_commands = lambda name, cmds: sync_calls.append(('commands', name))
            self._sync_tasks = lambda name, tasks: sync_calls.append(('tasks', name))
            self._sync_dashboard_cards = lambda name, cards: sync_calls.append(('cards', name))

    holder = _Holder()
    module = types.ModuleType('test_round14_ghost_unload')
    module.on_loaded = lambda ctx: hook_calls.append(1)

    def register_func(ctx):
        register_entered.set()
        assert release_register.wait(5), 'register 未被释放'
        ctx._commands.append({
            'plugin_name': 'ghost', 'pattern': '/ghost', 'alias': None,
            'description': None, 'priority': 50, 'handler_name': 'h_ghost',
            'is_dynamic': 0, 'require_level': '', 'require_perm': '',
        })
        ctx._tasks.append({
            'plugin_name': 'ghost', 'cron_expression': '* * * * *',
            'handler_name': 't_ghost', 'description': '',
        })

    holder._loaded_plugins['ghost'] = {
        'module': module,
        'register_func': register_func,
        'meta': {},
        'priority': 50,
    }

    results = []

    def _run_register():
        results.append(PluginLoader.register_commands(holder, 'ghost'))

    t_reg = threading.Thread(target=_run_register)
    t_reg.start()
    assert register_entered.wait(5), 'register_func 未进入'

    def _run_unload():
        holder.unload_plugin('ghost')
        unloaded.set()

    t_un = threading.Thread(target=_run_unload)
    t_un.start()
    assert unloaded.wait(5), 'unload 未完成'
    release_register.set()
    t_reg.join(5)
    t_un.join(5)
    assert not t_reg.is_alive() and not t_un.is_alive(), 'register/unload 线程未退出'
    assert results == [False], f'卸载后 register 不应返回成功: {results}'
    assert sync_calls == [], f'卸载后仍回写命令/任务: {sync_calls}'
    assert hook_calls == [], f'卸载后仍触发 on_loaded: {hook_calls}'


# ── 3. 热重载 unload→load 之间被禁用，不得复活插件 ──────────────────────

def test_reload_does_not_revive_plugin_disabled_between_unload_and_load():
    """unload 之后 load 之前 Web 把 is_active 写成 0；旧代码照样 load+register。"""
    calls = []
    state = {'is_active': 1}

    class _Db:
        def query_one(self, sql, params=None):
            return {'is_active': state['is_active']}

        def execute(self, sql, params=None):
            calls.append(('db', sql))

    class _Holder(PluginRuntimeMixin):
        def __init__(self):
            self.framework = types.SimpleNamespace(
                router=types.SimpleNamespace(_invalidate_cache=lambda: None))
            self._lock = threading.Lock()
            self._plugin_mtimes = {'p': 100.0}
            self._failed_mtimes = {'p': 90.0}
            self.db = _Db()
            self.is_plugin_active_in_db = types.MethodType(
                PluginLoader.is_plugin_active_in_db, self
            )

        def unload_plugin(self, name):
            calls.append(('unload', name))
            # 模拟 Web /toggle 在 unload 与 load 之间禁用插件
            state['is_active'] = 0

        def load_plugin(self, name):
            calls.append(('load', name))
            return True

        def register_commands(self, name):
            calls.append(('register', name))
            return True

    holder = _Holder()
    assert holder._reload_plugin('p') is False
    assert ('load', 'p') not in calls, f'已禁用插件被热重载重新加载: {calls}'
    assert ('register', 'p') not in calls, f'已禁用插件命令被重新注册: {calls}'
    assert 'p' not in holder._plugin_mtimes, '禁用后残留 mtime 快照'
    assert 'p' not in holder._failed_mtimes, '禁用后残留自愈快照'
