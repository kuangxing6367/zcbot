"""round 16 P1 回归：卸载竞态、requires 级联、schema 源码兜底遮蔽 DB 兜底。"""
import json
import os
import threading
import types

import framework.loader.lifecycle as life_mod
from framework.loader.config import PluginConfigMixin
from framework.loader.graph import PluginGraphMixin


class _GraphStub(PluginGraphMixin):
    def __init__(self, plugins_dir):
        self.plugins_dir = plugins_dir
        self._loaded_plugins = {}
        self._lock = threading.Lock()
        self._declared_meta_cache = {}
        self._dep_errors = {}
        self._graph_lock = threading.Lock()


class _SchemaStub(PluginConfigMixin):
    def __init__(self, plugins_dir, rows):
        self.plugins_dir = plugins_dir
        self.plugins_dat_dir = str(plugins_dir) + '_dat'
        self.db = types.SimpleNamespace(query=lambda *a, **k: rows)


def test_unload_aborts_when_reloaded_during_hook(tmp_path, monkeypatch):
    """卸载钩子期间同名插件被重新加载时，旧实例不能继续拆除新实例。"""
    loader = _GraphStub(str(tmp_path))
    plugin_dir = tmp_path / 'plug'
    plugin_dir.mkdir()
    (plugin_dir / 'main.py').write_text('def register(ctx): pass\n', encoding='utf-8')

    # 构造一个最小可卸载的加载器：继承真实 mixin，桩掉重依赖
    class _Loader(life_mod.PluginLifecycleMixin, _GraphStub):
        def __init__(self):
            _GraphStub.__init__(self, str(tmp_path))
            self.framework = types.SimpleNamespace(
                scheduler=None,
                event_bus=types.SimpleNamespace(unsubscribe_plugin=lambda n: None),
                unregister_raw_message_handlers=lambda n: None,
                hooks=types.SimpleNamespace(clear_plugin=lambda n: None),
                router=types.SimpleNamespace(_invalidate_cache=lambda: None),
            )
            self._failed_mtimes = {}
            self._plugin_mtimes = {}
            self._missing_deps = {}
            self._conflict_deps = {}
            self._isolated_plugins = set()
            self.db = types.SimpleNamespace(execute=lambda *a, **k: None,
                                            query=lambda *a, **k: [])

        def _call_unload_hooks(self, name, module):
            # 模拟 hook 阻塞期间另一线程 enable 了新实例
            self._loaded_plugins[name] = {'module': types.SimpleNamespace(), 'path': str(plugin_dir)}

        def _release_plugin_api_routes(self, name):
            pass

        def _purge_plugin_modules(self, name, path):
            raise AssertionError('不应拆除新实例的模块')

        def clear_override_webui(self, name):
            pass

    loader = _Loader()
    loader._loaded_plugins['plug'] = {
        'module': types.SimpleNamespace(), 'path': str(plugin_dir),
    }
    loader.unload_plugin('plug')
    assert 'plug' in loader._loaded_plugins, '新实例应保留'


def test_unload_cascades_dependents(tmp_path, monkeypatch):
    """卸载 A 时，requires A 的 B 应被级联卸载。"""
    loader = _GraphStub(str(tmp_path))
    (tmp_path / 'a').mkdir()
    (tmp_path / 'b').mkdir()
    (tmp_path / 'a' / 'main.py').write_text(
        "__plugin_meta__ = {'name': 'a'}\n", encoding='utf-8')
    (tmp_path / 'b' / 'main.py').write_text(
        "__plugin_meta__ = {'name': 'b', 'requires': ['a']}\n", encoding='utf-8')
    loader._loaded_plugins['a'] = {'path': str(tmp_path / 'a')}
    loader._loaded_plugins['b'] = {'path': str(tmp_path / 'b')}

    unloaded = []

    class _CascadeLoader(life_mod.PluginLifecycleMixin, _GraphStub):
        def __init__(self):
            _GraphStub.__init__(self, str(tmp_path))
            self.framework = types.SimpleNamespace(
                scheduler=None,
                event_bus=types.SimpleNamespace(unsubscribe_plugin=lambda n: None),
                unregister_raw_message_handlers=lambda n: None,
                hooks=types.SimpleNamespace(clear_plugin=lambda n: None),
                router=types.SimpleNamespace(_invalidate_cache=lambda: None),
            )
            self._failed_mtimes = {}
            self._plugin_mtimes = {}
            self._missing_deps = {}
            self._conflict_deps = {}
            self._isolated_plugins = set()
            self.db = types.SimpleNamespace(execute=lambda *a, **k: None,
                                            query=lambda *a, **k: [])

        def _call_unload_hooks(self, name, module):
            pass

        def _release_plugin_api_routes(self, name):
            pass

        def _purge_plugin_modules(self, name, path):
            pass

        def clear_override_webui(self, name):
            pass

    cascade = _CascadeLoader()
    cascade._loaded_plugins['a'] = {
        'module': types.SimpleNamespace(), 'path': str(tmp_path / 'a')}
    cascade._loaded_plugins['b'] = {
        'module': types.SimpleNamespace(), 'path': str(tmp_path / 'b')}

    # 记录卸载顺序：级联时 a 先、b 后
    original = life_mod.PluginLifecycleMixin.unload_plugin

    def recording(self, name):
        unloaded.append(name)
        return original(self, name)

    monkeypatch.setattr(life_mod.PluginLifecycleMixin, 'unload_plugin', recording)
    cascade.unload_plugin('a')
    assert set(unloaded) >= {'a', 'b'}, unloaded


def test_schema_merges_db_keys_with_source_keys(tmp_path):
    """源码只有一个 get_config('a') 时，DB 已有的 b 键不能被当成废弃键删掉。"""
    plugin_dir = tmp_path / 'plug'
    plugin_dir.mkdir()
    (plugin_dir / 'main.py').write_text(
        "def f(ctx):\n    return ctx.get_config('a', 'x')\n", encoding='utf-8')
    rows = [
        {'config_key': 'a', 'config_value': '"x"'},
        {'config_key': 'b', 'config_value': '"keep-me"'},
    ]
    schema = _SchemaStub(str(tmp_path), rows).read_config_schema('plug')
    assert 'a' in schema and 'b' in schema, schema
    assert schema['b']['default'] == 'keep-me'
