"""image_renderer 对外服务的契约测试。

服务是现有渲染函数的一层薄壳：参数要原样透传、后端失败要抛异常、
协程版要离开事件循环；后端初始化失败也不能阻止服务注册。
"""
import asyncio
import importlib.util
import os
import threading

import pytest

_MAIN_PY = os.path.abspath(
    os.path.join(os.path.dirname(__file__), '..', 'core_plugins', 'image_renderer', 'main.py')
)
_CARD = b'\x89PNG\r\n\x1a\ncards'
_TEXT = b'\x89PNG\r\n\x1a\ntexts'
_LIST = b'\x89PNG\r\n\x1a\nlists'


@pytest.fixture
def main():
    spec = importlib.util.spec_from_file_location('zcbot_ir_service_test', _MAIN_PY)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_sync_methods_pass_args_through_and_return_bytes(main, monkeypatch):
    monkeypatch.setattr(main, '_require_backend', lambda: None)
    calls = []

    def fake_card(title, content, *, width=600, padding=30, options=None):
        calls.append(('card', title, content, width, padding, options))
        return _CARD

    def fake_text(text, *, width=500, padding=20, options=None):
        calls.append(('text', text, width, padding, options))
        return _TEXT

    def fake_list(title, items, *, width=600, padding=30, options=None):
        calls.append(('list', title, items, width, padding, options))
        return _LIST

    monkeypatch.setattr(main, '_render_card_image', fake_card)
    monkeypatch.setattr(main, '_render_text_image', fake_text)
    monkeypatch.setattr(main, '_render_list_image', fake_list)

    svc = main.ImageRendererService()
    assert svc.render_card('T', 'C', width=123, padding=7, options={'k': 1}) == _CARD
    assert svc.render_text('T', width=321, padding=3, options={'k': 2}) == _TEXT
    assert svc.render_list('T', ['a'], width=222, padding=5, options={'k': 3}) == _LIST
    assert calls == [
        ('card', 'T', 'C', 123, 7, {'k': 1}),
        ('text', 'T', 321, 3, {'k': 2}),
        ('list', 'T', ['a'], 222, 5, {'k': 3}),
    ]


def test_sync_methods_raise_with_remediation_when_backend_unavailable(main, monkeypatch):
    def _boom():
        raise RuntimeError('图片渲染后端不可用：请安装字体或把 image_renderer.backend 改回 pil')

    monkeypatch.setattr(main, '_require_backend', _boom)
    # 渲染函数本身正常返回字节，服务仍必须自己检查后端并抛错。
    for name in ('_render_card_image', '_render_text_image', '_render_list_image'):
        monkeypatch.setattr(main, name, lambda *args, **kwargs: _CARD)

    svc = main.ImageRendererService()
    calls = (
        lambda: svc.render_card('T', 'C'),
        lambda: svc.render_text('T'),
        lambda: svc.render_list('T', ['a']),
    )
    for call in calls:
        with pytest.raises(RuntimeError) as exc:
            call()
        msg = str(exc.value)
        assert msg
        assert 'pil' in msg and '字体' in msg


def test_async_methods_render_off_event_loop(main, monkeypatch):
    monkeypatch.setattr(main, '_require_backend', lambda: None)
    seen = []

    def fake_card(title, content, *, width=600, padding=30, options=None):
        seen.append(threading.current_thread())
        return _CARD

    def fake_text(text, *, width=500, padding=20, options=None):
        seen.append(threading.current_thread())
        return _TEXT

    def fake_list(title, items, *, width=600, padding=30, options=None):
        seen.append(threading.current_thread())
        return _LIST

    monkeypatch.setattr(main, '_render_card_image', fake_card)
    monkeypatch.setattr(main, '_render_text_image', fake_text)
    monkeypatch.setattr(main, '_render_list_image', fake_list)

    svc = main.ImageRendererService()
    for name in ('arender_card', 'arender_text', 'arender_list'):
        assert asyncio.iscoroutinefunction(getattr(type(svc), name))
    # 同步版结果作为基线，协程版结果必须与之一致。
    assert (svc.render_card('T', 'C'), svc.render_text('T'),
            svc.render_list('T', ['a'])) == (_CARD, _TEXT, _LIST)
    seen.clear()
    main_thread = threading.current_thread()

    async def _run():
        return (
            await svc.arender_card('T', 'C', width=123, padding=7, options={'k': 1}),
            await svc.arender_text('T', width=321, padding=3, options={'k': 2}),
            await svc.arender_list('T', ['a'], width=222, padding=5, options={'k': 3}),
        )

    assert asyncio.run(_run()) == (_CARD, _TEXT, _LIST)
    assert len(seen) == 3
    assert all(t is not main_thread for t in seen)


class _FakeServices:
    def __init__(self):
        self._services = {}

    def register(self, name, service):
        self._services[name] = service

    def get(self, name, default=None):
        return self._services.get(name, default)

    def remove(self, name):
        self._services.pop(name, None)


class _FakeFramework:
    def __init__(self):
        self.services = _FakeServices()


class _FakeCtx:
    def __init__(self):
        self._framework = _FakeFramework()
        self.apis = []
        self.commands = []
        self.logs = []

    def register_api(self, path, view, **kwargs):
        self.apis.append(path)

    def command(self, name, handler, **kwargs):
        self.commands.append(name)

    def log(self, message, **kwargs):
        self.logs.append(message)


def test_register_exposes_service_even_when_backend_init_fails(main, monkeypatch):
    failures = []

    def _fail(*args, **kwargs):
        failures.append(True)
        raise RuntimeError('模拟后端解析失败')

    monkeypatch.setattr(main, '_resolve_backend', _fail)
    ctx = _FakeCtx()
    main.register(ctx)

    assert failures  # 确实走了 _init_context 的后端失败分支
    svc = ctx._framework.services.get('image_renderer')
    assert svc is not None
    assert svc.name == 'image_renderer'
    for name in ('backend_status', 'render_card', 'render_text', 'render_list',
                 'arender_card', 'arender_text', 'arender_list'):
        assert callable(getattr(svc, name, None))
    assert isinstance(svc.backend_status(), dict)
    assert ctx.apis == ['/api/plugins/image_renderer/status']
    assert ctx.commands == ['/render_card', '/render_text']


def test_status_view_hides_asset_prompt_outside_image_section(main, monkeypatch):
    def fake_status():
        return {
            'backend': 'pil', 'asset_consent': 'ask', 'native_loaded': False,
            'error': 'boom',
            'assets': {'pending_consent': True, 'error': 'missing',
                       'manual_hint': 'hint', 'download_size_mb': 9},
        }

    monkeypatch.setattr(main, 'backend_status', fake_status)
    plain = main._status_view({})
    assert plain['data']['error'] is None
    assert plain['data']['assets']['pending_consent'] is False
    assert plain['data']['assets']['manual_hint'] is None

    image = main._status_view({'section': 'image'})
    assert image['data']['error'] == 'boom'
    assert image['data']['assets']['pending_consent'] is True
    assert image['data']['assets']['download_size_mb'] == 9


def test_on_unload_removes_registered_service(main, monkeypatch):
    monkeypatch.setattr(main, '_resolve_backend', lambda *args, **kwargs: None)
    ctx = _FakeCtx()
    main.register(ctx)
    assert ctx._framework.services.get('image_renderer') is not None

    main.on_unload()
    assert ctx._framework.services.get('image_renderer') is None
