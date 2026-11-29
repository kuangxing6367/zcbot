"""第 20 轮 P0/P1 回归测试。

1. http.before_request 的串行 async guard 崩溃时，registry 以 False 表达否决；
   Web 层必须认这个表示并返回拒绝响应，否则鉴权崩溃后请求被静默放行。
2. check_config 是启动前只读门禁，必须与启动路径一样先做 ${VAR} 环境变量替换，
   否则合法的占位符会被误判为类型错误、门禁以退出码 2 拦住正确配置。
"""
import asyncio
import os
import sys
import threading
from unittest.mock import MagicMock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from framework.api.webapp import create_web_app
from framework.hooks import HookPriority, HookRegistry


def _running_loop():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(
        target=lambda: (asyncio.set_event_loop(loop), loop.run_forever()), daemon=True)
    thread.start()
    return loop, thread


class _WebStubFramework:
    """够 create_web_app 装配的最小框架桩，额外带运行中的 loop 与真实 hook 注册表。"""

    def __init__(self, loop):
        self.config = {
            'web': {'host': '127.0.0.1', 'port': 0, 'session_timeout': 3600},
            'security': {
                'level': 'off',
                'silent_auth': False,
                'human_check': {'enabled': False},
                'trusted_proxies': ['127.0.0.1'],
            },
            'database': {'type': 'sqlite'},
            'github_proxy': '',
        }
        self.config_path = 'config.yaml'
        self.db = MagicMock()
        self.db.query.return_value = []
        self.db.query_one.return_value = None
        self.plugin_loader = MagicMock()
        self.plugin_loader.plugins_dir = 'plugins'
        self.plugin_loader.get_loaded_plugins.return_value = {}
        self.plugin_loader.get_override_webui.return_value = None
        self.plugin_loader.get_plugin_webuis.return_value = []
        self.plugin_loader.get_plugin_webui_path.return_value = None
        self.services = MagicMock()
        self.services.get.return_value = None
        self.loop = loop
        self.hooks = HookRegistry(self)


def test_http_before_request_guard_crash_denies_request_and_skips_later_hooks():
    loop, thread = _running_loop()
    fw = _WebStubFramework(loop)
    hits = []

    async def broken_guard(req):
        raise RuntimeError('远程鉴权服务不可用')

    fw.hooks.register('http.before_request', 'p20:guard', broken_guard,
                      priority=HookPriority.GUARD)
    fw.hooks.register('http.before_request', 'p20:after',
                      lambda req: hits.append(1), priority=HookPriority.LATE)
    try:
        client = create_web_app(fw).test_client()
        resp = client.get('/api/version')
        assert resp.status_code == 403, (
            'guard 崩溃产生的 False 否决必须被 Web 层识别并拒绝请求')
        assert hits == [], '否决后同一扩展点的后置 handler 不应运行'
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)


def test_check_config_expands_env_placeholder(tmp_path, monkeypatch):
    monkeypatch.setenv('ZCBOT_ROUND20_TEST_PORT', '3306')
    cfg = tmp_path / 'config.yaml'
    cfg.write_text('database:\n  port: ${ZCBOT_ROUND20_TEST_PORT}\n', encoding='utf-8')

    from framework.config import check_config

    assert check_config(str(cfg)) == 0, (
        '合法 ${VAR} 占位符经环境变量替换后应通过只读预检')
