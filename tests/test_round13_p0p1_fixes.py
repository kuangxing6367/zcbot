"""第 13 轮 P1 修复回归：命令同步读覆盖失败、扫描 allowlist 标量、
_conf_schema.json 非对象、列探测失败被永久缓存。

每条用例在修复前都会失败；只写 tmp_path，不碰 VERSION / 真实配置 / 真实 DB。
"""
from __future__ import annotations

import os
import sys
import threading
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from framework.loader import lifecycle
from framework.loader import source_scan as ss
from framework.loader.base import PluginLoader
from framework.loader.config import PluginConfigMixin
from framework.loader.lifecycle import PluginLifecycleMixin


def _cmd():
    return {
        'plugin_name': 'p1', 'pattern': '/ping', 'alias': None,
        'description': None, 'priority': 50, 'handler_name': 'h_ping',
        'is_dynamic': 0, 'require_level': '', 'require_perm': 'p1.ban',
    }


# ── 1. 读用户覆盖失败后不得继续 UPSERT ────────────────────────────────

def test_sync_commands_skips_write_when_override_query_fails():
    """SELECT 覆盖抛异常时继续执行 UPSERT，会把用户 alias/is_active 静默重置。"""
    writes = []

    class _DB:
        def query(self, sql, params=None):
            raise RuntimeError('transient db error')

        def execute_many(self, sql, params):
            writes.append(('many', sql))

        def execute(self, sql, params=None):
            writes.append(('one', sql))

    class _Holder:
        def __init__(self):
            self.db = _DB()

        def _commands_has_require_perm(self):
            return True

    PluginLoader._sync_commands(_Holder(), 'p1', [_cmd()])
    assert writes == [], f'读覆盖失败仍写库: {writes}'


# ── 2. allowlist 标量不得打断整批加载 ─────────────────────────────────

def test_should_scan_tolerates_scalar_allowlist():
    """allowlist 配成数字/布尔不能抛 TypeError。"""
    cfg = {'plugins': {'source_scan': {'allowlist': 1}}}
    assert ss.should_scan('anything', cfg) is True
    cfg['plugins']['source_scan']['allowlist'] = True
    assert ss.should_scan('anything', cfg) is True


def _scan_holder(tmp_path):
    """只装配 scan_plugin 前后会碰到的属性，失败终态走通用 except。"""
    class _Loader(PluginLifecycleMixin):
        def __init__(self):
            self.framework = types.SimpleNamespace(config={})
            self.plugins_dir = str(tmp_path)
            self.plugins_dat_dir = str(tmp_path)
            self._lock = threading.Lock()
            self._loaded_plugins = {}
            self._failed_mtimes = {}
            self._plugin_mtimes = {}
            self.check_requires = lambda *a, **k: []
            self.clear_dep_error = lambda *a, **k: None
            self.read_plugin_yaml = lambda *a, **k: {}
            self.check_dependencies = lambda *a, **k: {
                'missing': [], 'conflicts': []}
            self._record_dep_status = lambda *a, **k: None
            self._clear_plugin_bytecode_cache = lambda *a, **k: None
            self._purge_plugin_modules = lambda *a, **k: None
            self._release_plugin_api_routes = lambda *a, **k: None
            self._snapshot_mtime = lambda *a, **k: 0.0
            self.db = types.SimpleNamespace(execute=lambda *a, **k: None)

            def _stop(*a, **k):
                raise RuntimeError('stop after scan')

            self._ensure_plugin_package = _stop

    return _Loader()


def test_load_plugin_does_not_propagate_scan_exception(tmp_path, monkeypatch):
    """扫描阶段的异常必须被单插件隔离，不能穿透 load_plugin 中断 load_all。"""
    def _boom(*a, **k):
        raise TypeError("'int' object is not iterable")

    monkeypatch.setattr(lifecycle, 'scan_plugin', _boom)
    loader = _scan_holder(tmp_path)
    assert loader.load_plugin('x') is False
    assert 'x' not in loader._loaded_plugins


# ── 3. _conf_schema.json 非对象不得留下半加载状态 ──────────────────────

def test_read_config_schema_returns_dict_for_non_object_json(tmp_path):
    """合法但非对象的 JSON 不能把 list 原样交给 init_plugin_configs。"""
    dat = tmp_path / 'plugins_dat'
    (dat / 'p1').mkdir(parents=True)
    (dat / 'p1' / '_conf_schema.json').write_text('[1, 2]', encoding='utf-8')

    class _Holder(PluginConfigMixin):
        def __init__(self):
            self.plugins_dat_dir = str(dat)
            self.plugins_dir = str(tmp_path / 'plugins')
            self.db = types.SimpleNamespace(query=lambda *a, **k: [])

    schema = _Holder().read_config_schema('p1')
    assert isinstance(schema, dict), f'非对象 schema 未被收敛: {schema!r}'


class _RecCtx:
    instances = {}

    def __init__(self, name, fw):
        self._plugin_name = name
        self._framework = fw
        _RecCtx.instances[name] = self

    def command(self, **kw):
        pass

    def on(self, *a, **k):
        pass

    def __getattr__(self, name):
        return lambda *a, **k: None


def _make_loader(tmp_path, monkeypatch):
    import framework.ctx as ctx_pkg
    from framework.loader.base import PluginLoader

    monkeypatch.setattr(ctx_pkg, 'PluginContext', _RecCtx)
    _RecCtx.instances.clear()
    plugins_dir = tmp_path / 'plugins'
    dat_dir = tmp_path / 'plugins_dat'
    plugins_dir.mkdir()
    dat_dir.mkdir()
    fw = types.SimpleNamespace(
        db=types.SimpleNamespace(
            execute=lambda *a, **k: None,
            query=lambda *a, **k: [],
            query_one=lambda *a, **k: None,
        ),
        config={'plugin': {}, 'plugins': {'source_scan': {}}},
        router=types.SimpleNamespace(_invalidate_cache=lambda: None),
        scheduler=None,
        messaging=None,
        event_bus=types.SimpleNamespace(
            unsubscribe_plugin=lambda n: None,
            unsubscribe=lambda *a, **k: None,
        ),
    )
    fw.register_raw_message_handler = lambda *a, **k: None
    loader = PluginLoader(str(plugins_dir), fw, plugins_dat_dir=str(dat_dir))
    loader.check_dependencies = lambda name: {'missing': [], 'conflicts': []}
    loader._record_dep_status = lambda *a, **k: None
    return loader, plugins_dir, dat_dir


@pytest.fixture(autouse=True)
def _clean_pending():
    yield
    from framework.plugin import _PENDING
    for key in [k for k in _PENDING if 'r13_bad_schema' in k]:
        _PENDING.pop(key, None)


def test_load_plugin_bad_schema_json_returns_true_and_is_loaded(
        tmp_path, monkeypatch):
    """坏 schema 不能让已成功的模块加载回滚，也不能返回 False 却仍在已加载表。"""
    loader, plugins_dir, dat_dir = _make_loader(tmp_path, monkeypatch)
    d = plugins_dir / 'r13_bad_schema'
    d.mkdir()
    (d / 'main.py').write_text(
        'from framework.plugin import command\n'
        "@command('ping')\n"
        'def ping(event, match):\n'
        '    return "pong"\n',
        encoding='utf-8')
    (dat_dir / 'r13_bad_schema').mkdir()
    (dat_dir / 'r13_bad_schema' / '_conf_schema.json').write_text(
        '[1, 2]', encoding='utf-8')

    assert loader.load_plugin('r13_bad_schema') is True
    assert 'r13_bad_schema' in loader._loaded_plugins


# ── 4. 列探测失败不得被永久缓存 ────────────────────────────────────────

def test_require_perm_probe_failure_is_not_cached():
    """首次探测抛错不能缓存 False，否则权限列从此不再写入。"""
    probes = iter([RuntimeError('transient'), True])
    sqls = []

    class _DB:
        def query(self, sql, params=None):
            return []

        def execute_many(self, sql, params):
            sqls.append(sql)

        def execute(self, sql, params=None):
            sqls.append(sql)

        def table_has_column(self, table, column):
            result = next(probes)
            if isinstance(result, Exception):
                raise result
            return result

    class _Holder:
        def __init__(self):
            self.db = _DB()

        def _commands_has_require_perm(self):
            return PluginLoader._commands_has_require_perm(self)

    holder = _Holder()
    PluginLoader._sync_commands(holder, 'p1', [_cmd()])
    PluginLoader._sync_commands(holder, 'p1', [_cmd()])
    assert any('require_perm' in sql for sql in sqls), \
        f'探测失败被缓存，权限列未写入: {sqls}'
