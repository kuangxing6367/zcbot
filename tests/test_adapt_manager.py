"""adapt/ 适配器层离线测试：清单发现、多实例隔离、热重载、启动接线。

全部用假适配器（不碰网络、不碰真实 Framework），只验证管理器编排逻辑。
直接运行：py -3 -m pytest tests/test_adapt_manager.py -q
"""
import asyncio
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from adapt.base import AdapterSpec, AdapterStatus
from adapt.manager import AdapterInstance, AdapterManager, bootstrap
from adapt.manifest import load_manifest
from adapt.registry import AdapterRegistry, adapt_root
from framework.messaging.protocol import ProtocolAdapter, ServiceRegistry


class FakeAdapter(ProtocolAdapter):
    """最小可用假适配器：只记录生命周期调用，不做任何 I/O。"""

    def __init__(self, framework, config=None):
        self.framework = framework
        self.config = dict(config or {})
        self.calls = []
        self.api_caller = object()

    def get_connection_info(self):
        # 故意返回固定 id：模拟真实适配器，验证管理器能覆写成实例 id
        return {'id': 'fake', 'name': '假适配器'}

    def start(self):
        self.calls.append('start')

    async def stop(self):
        self.calls.append('stop')

    async def handle_event(self, raw_event, bot_name):
        return None

    async def call_api(self, action, bot=None, **params):
        return {}

    def get_connected_bots(self):
        return [self.adapter_id]


class FakeFW:
    def __init__(self, config=None):
        self.config = config or {}
        self.services = ServiceRegistry()


def _fake_registry():
    """registry 替身：load_factory 恒返回 FakeAdapter，get 返回一个假 manifest。"""
    class _MF:
        name = 'fake'
        display_name = '假适配器'
        description = ''
        version = '1.0.0'

        def to_dict(self):
            return {'name': self.name, 'display_name': self.display_name}

    class _Reg:
        def __init__(self):
            self.reloaded = []

        def load_factory(self, type_):
            return FakeAdapter

        def get(self, type_):
            return _MF()

        def all(self):
            return {'fake': _MF()}

        def reload_module(self, type_):
            self.reloaded.append(type_)
            return FakeAdapter

    return _Reg()


# ── manifest / registry ───────────────────────────────────────
def test_onebot_manifest_discovered():
    mf = load_manifest(os.path.join(adapt_root(), 'onebot11'))
    assert mf is not None
    assert mf.name == 'onebot11'
    assert mf.entry == 'main:OneBotAdapter'
    assert mf.import_path == 'adapt.onebot11.main'
    assert mf.attr == 'OneBotAdapter'
    assert {m['id'] for m in mf.connection_modes} == {'reverse_ws', 'forward_ws'}
    assert 'forward_ws_url' in [f['key'] for f in mf.config_schema]


def test_registry_discovers_manifest_dirs():
    reg = AdapterRegistry()
    found = reg.discover()
    assert 'onebot11' in found
    assert found['onebot11'].name == 'onebot11'


def test_registry_load_factory_onebot():
    reg = AdapterRegistry()
    factory = reg.load_factory('onebot11')
    assert isinstance(factory, type)
    assert factory.__name__ == 'OneBotAdapter'


# ── spec 解析 ─────────────────────────────────────────────────
def test_spec_from_dict_defaults_and_aliases():
    spec = AdapterSpec.from_dict({'type': 'onebot11', 'enable': False,
                                  'listen_port': 6831}, index=2)
    assert spec.id == 'onebot11-3'
    assert spec.type == 'onebot11'
    assert spec.enabled is False
    assert spec.config == {'listen_port': 6831}


def test_specs_from_config_skips_invalid_and_missing():
    assert AdapterManager.specs_from_config({}) == []
    assert AdapterManager.specs_from_config({'adapters': 'not-a-list'}) == []
    specs = AdapterManager.specs_from_config({'adapters': [
        {'id': 'a', 'type': 'onebot11'},
        {'id': 'bad'},
        {'id': 'b', 'type': 'fake', 'enabled': True, 'token': 'x'},
    ]})
    assert [s.id for s in specs] == ['a', 'b']
    assert specs[1].config == {'token': 'x'}


def test_bootstrap_empty_config_is_noop():
    fw = FakeFW({'adapters': []})
    assert bootstrap(fw) is None
    assert bootstrap(FakeFW({})) is None


def test_bootstrap_with_specs_builds_manager():
    fw = FakeFW({'adapters': [{'id': 'a', 'type': 'fake'}]})
    mgr = bootstrap(fw)
    assert isinstance(mgr, AdapterManager)
    assert set(mgr._specs) == {'a'}


# ── 多实例 ────────────────────────────────────────────────────
def test_primary_fallback_when_legacy_absent():
    """旧层没注册 protocol_adapter 时，新层第一个实例接管单键。"""
    fw = FakeFW()
    mgr = AdapterManager(fw, [
        AdapterSpec(id='a', type='fake'),
        AdapterSpec(id='b', type='fake'),
    ], registry=_fake_registry())
    asyncio.run(mgr.load_all())
    assert fw.services.get('protocol_adapter') is mgr.adapter('a')
    assert fw.services.get('api_caller') is mgr.adapter('a').api_caller
    assert mgr._primary_id == 'a'


def test_primary_not_overwrite_legacy():
    """旧层已注册 protocol_adapter 时，新层不覆盖。"""
    fw = FakeFW()
    legacy = FakeAdapter(fw)
    fw.services.register('protocol_adapter', legacy)
    mgr = AdapterManager(fw, [AdapterSpec(id='a', type='fake')],
                         registry=_fake_registry())
    asyncio.run(mgr.load_all())
    assert fw.services.get('protocol_adapter') is legacy
    assert mgr._primary_id is None


def test_primary_switches_on_terminate():
    """停掉当前主实例后，单键切到下一个运行中的实例。"""
    fw = FakeFW()
    mgr = AdapterManager(fw, [
        AdapterSpec(id='a', type='fake'),
        AdapterSpec(id='b', type='fake'),
    ], registry=_fake_registry())
    asyncio.run(mgr.load_all())
    assert mgr._primary_id == 'a'
    asyncio.run(mgr.terminate('a'))
    assert mgr._primary_id == 'b'
    assert fw.services.get('protocol_adapter') is mgr.adapter('b')


def test_load_all_multiple_instances_isolated():
    fw = FakeFW()
    reg = _fake_registry()
    mgr = AdapterManager(fw, [
        AdapterSpec(id='a', type='fake'),
        AdapterSpec(id='b', type='fake'),
    ], registry=reg)

    async def _run():
        return await mgr.load_all()

    insts = asyncio.run(_run())
    assert {i.id for i in insts} == {'a', 'b'}
    # 服务按实例 id 注册，不抢 protocol_adapter 单键
    assert fw.services.has('adapter:a') and fw.services.has('adapter:b')
    assert fw.services.has('api_caller:a') and fw.services.has('api_caller:b')
    # 关键：_adapters 按实例 id 汇总，不因固定 get_connection_info()['id'] 覆盖
    assert set(fw.services.protocol_adapters()) == {'a', 'b'}
    # 每个实例都拿到自己的 id 与清单
    assert mgr.adapter('a').adapter_id == 'a'
    assert mgr.adapter('b').adapter_id == 'b'
    assert mgr.adapter('a').manifest.name == 'fake'


def test_terminate_one_keeps_other():
    fw = FakeFW()
    mgr = AdapterManager(fw, [
        AdapterSpec(id='a', type='fake'),
        AdapterSpec(id='b', type='fake'),
    ], registry=_fake_registry())
    asyncio.run(mgr.load_all())

    old_a = mgr.adapter('a')
    assert asyncio.run(mgr.terminate('a')) is True
    assert mgr.get('a') is None  # terminate 会移除实例
    assert mgr.get('b').status == AdapterStatus.RUNNING
    assert not fw.services.has('adapter:a')
    assert fw.services.has('adapter:b')
    assert 'stop' in old_a.calls  # 停止钩子确实调用过


def test_reload_rebuilds_same_id():
    fw = FakeFW()
    reg = _fake_registry()
    mgr = AdapterManager(fw, [AdapterSpec(id='a', type='fake')], registry=reg)
    old = asyncio.run(mgr.load(mgr._specs['a']))
    old_adapter = old.adapter

    new = asyncio.run(mgr.reload('a'))
    assert new.id == 'a'
    assert new.adapter is not old_adapter
    assert 'stop' in old_adapter.calls
    assert 'start' in new.adapter.calls
    assert mgr.get('a') is new


def test_reload_module_reloads_registry_then_instance():
    fw = FakeFW()
    reg = _fake_registry()
    mgr = AdapterManager(fw, [AdapterSpec(id='a', type='fake')], registry=reg)
    asyncio.run(mgr.load(mgr._specs['a']))

    asyncio.run(mgr.reload_module('a'))
    assert reg.reloaded == ['fake']


def test_load_failure_recorded_not_raised():
    fw = FakeFW()
    reg = _fake_registry()

    def _broken(_type):
        raise RuntimeError('factory broke')

    reg.load_factory = _broken
    mgr = AdapterManager(fw, [AdapterSpec(id='a', type='fake')], registry=reg)
    inst = asyncio.run(mgr.load(mgr._specs['a']))
    assert inst.status == AdapterStatus.ERROR
    assert 'factory broke' in inst.last_error
    assert isinstance(inst, AdapterInstance)


def test_disabled_spec_not_loaded():
    fw = FakeFW()
    mgr = AdapterManager(fw, [AdapterSpec(id='a', type='fake', enabled=False)],
                         registry=_fake_registry())
    assert asyncio.run(mgr.load_all()) == []
    assert mgr.stats()['total'] == 0


if __name__ == '__main__':
    raise SystemExit(pytest.main([__file__, '-q']))
