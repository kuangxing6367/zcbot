"""回归测试：round_25 审计的两条 P1 修复（插件上下文错误处理）。

- register_api 远程注册失败不能再吞成代表「等待挂载」的 False。
- 身份/黑名单查询失败不能再只记 DEBUG 并把失败伪装成「否 / member」。
"""
import logging

import pytest

from framework.ctx import PluginContext


class _FW:
    """PluginContext 所需的最小框架桩。"""

    def __init__(self, db=None, remote_routes=None):
        self.db = db
        self.services = None
        self._remote_routes = remote_routes


def _warning_text(caplog):
    return '\n'.join(r.getMessage() for r in caplog.records
                     if r.levelno >= logging.WARNING)


def test_register_api_remote_failure_raises_instead_of_returning_pending_false(caplog):
    """远程注册失败必须显式抛出，不能返回文档定义为「等待启用」的 False。"""
    class FailingRegistry:
        def register_route(self, path, methods, handler, auth=True, plugin=None):
            raise RuntimeError('IPC route.register failed')

    ctx = PluginContext('plugin-a', _FW(remote_routes=FailingRegistry()))

    with caplog.at_level(logging.ERROR, logger='zcbot'):
        with pytest.raises(RuntimeError, match=r'IPC route\.register failed'):
            ctx.register_api('/api/plugin-a/stats', lambda params: {},
                             methods=['GET'])

    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert any('远程 API 路由注册失败' in m and '/api/plugin-a/stats' in m
               for m in errors), errors
    assert not any('等待 Web 启用' in m for m in errors), errors


def test_identity_query_failure_warns_and_get_user_role_fails_closed(caplog):
    """DB 异常要产生默认可见的 WARNING，且 get_user_role 不能静默放行成 member。"""
    class FailingDB:
        def query_one(self, sql, params=None):
            raise OSError('db connection lost')

    ctx = PluginContext('plugin-b', _FW(db=FailingDB()))

    with caplog.at_level(logging.WARNING, logger='zcbot'):
        assert ctx.is_blacklisted(1001) is False  # 返回值保持兼容
        role = ctx.get_user_role(2002, 1001)

    assert role == 'blacklist', '身份查询失败时不能放行成 member'
    text = _warning_text(caplog)
    assert 'is_blacklisted' in text and 'plugin-b' in text and '1001' in text, text
    assert 'get_user_role' in text and '2002' in text, text
