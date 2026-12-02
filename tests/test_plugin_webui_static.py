"""插件 WebUI 静态资源必须走专属路由，不能以 JSON 404 被 nosniff 拦截。"""
import os
from types import SimpleNamespace

import pytest

import framework.api.webui as webui_api

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB_DIR = os.path.join(ROOT, 'core_plugins', 'webuiplus', 'web')


def _client():
    flask = pytest.importorskip('flask')
    app = flask.Flask(__name__)
    fw = SimpleNamespace(
        plugin_loader=SimpleNamespace(
            get_plugin_webui_path=lambda name: WEB_DIR if name == 'webuiplus' else None))
    webui_api.register(SimpleNamespace(
        app=app, framework=fw, require_auth=lambda fn: fn, _project_root=ROOT))
    return app.test_client()


def test_static_route_serves_js_with_correct_mime():
    c = _client()
    r = c.get('/api/plugin_webui/webuiplus/static/js/app.js')
    assert r.status_code == 200
    assert 'javascript' in r.content_type.lower()
    assert r.get_data()


def test_static_route_rejects_traversal():
    c = _client()
    r = c.get('/api/plugin_webui/webuiplus/static/../main.py')
    assert r.status_code in (301, 302, 404)
