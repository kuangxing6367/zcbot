"""适配器实例管理 API 离线测试。

验证 GET 列表/可用类型、POST 新增、PUT 热重载、DELETE 停止的最小闭环。
用 Flask test_client + 假 ctx，不碰真实数据库/网络。
"""
import functools
import os
import sys

import pytest

pytest.importorskip('flask')
from flask import Flask, request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import framework.api.adapters as adapters_api
from adapt.base import AdapterSpec
from adapt.manager import AdapterManager
from framework.messaging.protocol import ProtocolAdapter


class FakeAdapter(ProtocolAdapter):
    def __init__(self, framework, config=None):
        self.framework = framework
        self.config = dict(config or {})
        self.api_caller = object()
        self.calls = []

    def get_connection_info(self):
        return {'id': 'fake', 'name': '假'}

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


class _MF:
    name = 'fake'
    display_name = '假'
    description = ''
    version = '1.0.0'

    def to_dict(self):
        return {'name': 'fake', 'display_name': '假', 'config_schema': []}


class _Reg:
    def load_factory(self, type_):
        return FakeAdapter

    def get(self, type_):
        return _MF()

    def all(self):
        return {'fake': _MF()}

    def reload_module(self, type_):
        return FakeAdapter


def _make_ctx(store, manager_holder, audits):
    import types

    app = Flask(__name__)

    def _auth(fn):
        @functools.wraps(fn)
        def view(*a, **kw):
            request.admin = {'id': 1, 'username': 't', 'role': 'super'}
            return fn(*a, **kw)
        return view

    class FW:
        def __init__(self, holder):
            self._holder = holder
            self.config = {'adapters': list(store['specs'])}

        @property
        def adapter_manager(self):
            return self._holder['mgr']

        @adapter_manager.setter
        def adapter_manager(self, v):
            self._holder['mgr'] = v

    fw = FW(manager_holder)

    def _read(section):
        if section == 'adapters':
            return list(store['specs'])  # 返回列表副本
        return {}

    def _write(section, value):
        if section == 'adapters':
            store['specs'] = list(value)
            fw.config['adapters'] = list(value)
            return True
        return False

    return types.SimpleNamespace(
        app=app,
        framework=fw,
        db=None,
        require_auth=_auth,
        require_super=_auth,
        audit_log=lambda *a, **kw: audits.append(a),
        _read_yaml_section=_read,
        _update_yaml_section=_write,
    )


def _mgr(fw_holder):
    mgr = AdapterManager(fw_holder['fw'], registry=_Reg())
    fw_holder['mgr'] = mgr
    return mgr


def test_get_adapters_empty_is_noop():
    store = {'specs': []}
    holder = {'mgr': None}
    ctx = _make_ctx(store, holder, [])
    adapters_api.register(ctx)
    client = ctx.app.test_client()

    r = client.get('/api/adapters')
    body = r.get_json()
    assert r.status_code == 200 and body['code'] == 0
    assert body['data']['total'] == 0
    assert body['data']['instances'] == []
    assert 'onebot11' in [x['name'] for x in body['data']['available']]


def test_create_and_get_adapter():
    store = {'specs': []}
    holder = {'mgr': None}
    ctx = _make_ctx(store, holder, [])
    # 预置带假 registry 的管理器：API 复用它而非新建真实 registry
    holder['mgr'] = AdapterManager(ctx.framework, registry=_Reg())
    adapters_api.register(ctx)
    client = ctx.app.test_client()

    r = client.post('/api/adapters', json={'type': 'fake', 'listen_port': 6831})
    body = r.get_json()
    assert r.status_code == 200 and body['code'] == 0, body
    assert body['data']['status'] == 'running'
    assert store['specs'][0]['id'] == 'fake-1'
    assert holder['mgr'].get('fake-1') is not None

    r = client.get('/api/adapters')
    body = r.get_json()
    assert body['data']['total'] == 1
    assert body['data']['instances'][0]['id'] == 'fake-1'


def test_create_rejects_duplicate_id():
    store = {'specs': [{'id': 'a', 'type': 'fake'}]}
    holder = {'mgr': None}
    ctx = _make_ctx(store, holder, [])
    adapters_api.register(ctx)
    client = ctx.app.test_client()

    r = client.post('/api/adapters', json={'id': 'a', 'type': 'fake'})
    assert r.status_code == 409


def test_reload_code_and_delete():
    store = {'specs': [{'id': 'a', 'type': 'fake'}]}
    holder = {'mgr': None}
    ctx = _make_ctx(store, holder, [])
    adapters_api.register(ctx)
    client = ctx.app.test_client()

    # 先加载实例
    spec = AdapterSpec(id='a', type='fake')
    mgr = AdapterManager(ctx.framework, registry=_Reg())
    holder['mgr'] = mgr
    mgr._specs['a'] = spec
    import asyncio
    asyncio.run(mgr.load(spec))

    r = client.put('/api/adapters/a', json={'code': True})
    body = r.get_json()
    assert r.status_code == 200 and body['code'] == 0, body
    assert body['data']['status'] == 'running'

    r = client.delete('/api/adapters/a')
    assert r.status_code == 200 and r.get_json()['code'] == 0
    assert store['specs'] == []
    assert holder['mgr'].get('a') is None


def test_reload_unknown_returns_404():
    store = {'specs': []}
    holder = {'mgr': None}
    ctx = _make_ctx(store, holder, [])
    adapters_api.register(ctx)
    client = ctx.app.test_client()
    r = client.put('/api/adapters/nope', json={})
    assert r.status_code == 404


def test_reload_merges_config_without_nesting():
    """PUT 改配置后不能多出一层 `config`。

    回归用例：早前实现用 `spec.__dict__` 合并，里面带一个 config 子字典，
    from_dict 把它当配置键塞回去 —— 每次 PUT 多套一层，旧值还留在里面。
    """
    store = {'specs': [{'id': 'a', 'type': 'fake',
                        'listen_port': 6830, 'access_token': 'tok'}]}
    holder = {'mgr': None}
    ctx = _make_ctx(store, holder, [])
    adapters_api.register(ctx)
    client = ctx.app.test_client()

    spec = AdapterSpec(id='a', type='fake',
                       config={'listen_port': 6830, 'access_token': 'tok'})
    mgr = AdapterManager(ctx.framework, registry=_Reg())
    holder['mgr'] = mgr
    mgr._specs['a'] = spec
    import asyncio
    asyncio.run(mgr.load(spec))

    r = client.put('/api/adapters/a', json={'listen_port': 6831})
    assert r.status_code == 200 and r.get_json()['code'] == 0

    assert mgr._specs['a'].config == {'listen_port': 6831, 'access_token': 'tok'}

    # 再改一次：旧键仍然保留，且依旧没有嵌套
    r = client.put('/api/adapters/a', json={'config': {'listen_port': 6832}})
    assert r.status_code == 200 and r.get_json()['code'] == 0
    assert mgr._specs['a'].config == {'listen_port': 6832, 'access_token': 'tok'}


def test_reload_ignores_identity_change():
    """payload 里的 id / type 一律忽略，避免 _specs 留下孤立旧键。"""
    store = {'specs': [{'id': 'a', 'type': 'fake'}]}
    holder = {'mgr': None}
    ctx = _make_ctx(store, holder, [])
    adapters_api.register(ctx)
    client = ctx.app.test_client()

    spec = AdapterSpec(id='a', type='fake')
    mgr = AdapterManager(ctx.framework, registry=_Reg())
    holder['mgr'] = mgr
    mgr._specs['a'] = spec
    import asyncio
    asyncio.run(mgr.load(spec))

    client.put('/api/adapters/a', json={'id': 'b', 'type': 'other'})
    assert 'a' in mgr._specs
    assert 'b' not in mgr._specs
    assert mgr._specs['a'].type == 'fake'


def test_create_flattens_nested_config():
    """POST 接受 {type, config:{...}} 也接受扁平，落盘一律扁平。"""
    store = {'specs': []}
    holder = {'mgr': None}
    ctx = _make_ctx(store, holder, [])
    holder['mgr'] = AdapterManager(ctx.framework, registry=_Reg())
    adapters_api.register(ctx)
    client = ctx.app.test_client()

    r = client.post('/api/adapters',
                    json={'type': 'fake', 'config': {'listen_port': 7001}})
    assert r.status_code == 200 and r.get_json()['code'] == 0
    assert store['specs'][0]['listen_port'] == 7001
    assert 'config' not in store['specs'][0]
    assert holder['mgr']._specs['fake-1'].config == {'listen_port': 7001}


if __name__ == '__main__':
    raise SystemExit(pytest.main([__file__, '-q']))
