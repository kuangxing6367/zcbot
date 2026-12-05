"""adapt/ 适配器目录完整性：8 个清单可发现、工厂可构造、旧路径别名可用。"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from adapt.registry import AdapterRegistry

EXPECTED = {'onebot11', 'qq_official', 'ws_client', 'http_inject',
            'telegram', 'discord', 'kook', 'matrix'}


def test_all_manifests_discovered():
    found = AdapterRegistry().discover()
    assert EXPECTED <= set(found), set(found)
    for t in EXPECTED:
        mf = found[t]
        assert mf.name == t
        assert mf.import_path.startswith('adapt.')
        assert mf.attr and isinstance(mf.attr, str)


def test_all_factories_resolve():
    reg = AdapterRegistry()
    reg.discover()
    for t in EXPECTED:
        factory = reg.load_factory(t)
        assert callable(factory), t


def test_legacy_paths_alias_to_implementations():
    """旧 core_plugins/<name>/main.py 必须指向 adapt 实现（同一模块对象）。"""
    pairs = {
        'core_plugins.onebot_adapter.main': 'adapt.onebot11.main',
        'core_plugins.qq_official.main': 'adapt.qqofficial.main',
        'core_plugins.ws_client.main': 'adapt.wsclient.main',
        'core_plugins.http_inject.main': 'adapt.httpinject.main',
        'core_plugins.telegram.main': 'adapt.telegram.main',
        'core_plugins.discord.main': 'adapt.discord.main',
        'core_plugins.kook.main': 'adapt.kook.main',
        'core_plugins.matrix.main': 'adapt.matrix.main',
    }
    for legacy, impl in pairs.items():
        mod = __import__(legacy, fromlist=['x'])
        # sys.modules 别名后，旧路径导入到的就是实现模块
        assert mod.__name__ == impl, f'{legacy} -> {mod.__name__}'
        assert hasattr(mod, '__plugin_meta__'), legacy


if __name__ == '__main__':
    import pytest
    raise SystemExit(pytest.main([__file__, '-q']))
