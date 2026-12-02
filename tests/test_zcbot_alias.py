"""zcbot 顶层包必须是 framework 的完全别名。"""
import importlib
import sys

import framework


def test_import_zcbot_returns_framework_module():
    zcbot = importlib.import_module('zcbot')
    assert zcbot is framework
    assert sys.modules['zcbot'] is framework


def test_submodule_alias_shares_instance():
    zcbot_ctx = importlib.import_module('zcbot.ctx')
    framework_ctx = importlib.import_module('framework.ctx')
    assert zcbot_ctx is framework_ctx
    assert sys.modules['zcbot.ctx'] is framework_ctx


def test_nested_submodule_alias_shares_instance():
    zcbot_events = importlib.import_module('zcbot.ctx.events')
    framework_events = importlib.import_module('framework.ctx.events')
    assert zcbot_events is framework_events


def test_from_import_works():
    from zcbot.plugin import command

    from zcbot import ctx
    assert ctx is importlib.import_module('framework.ctx')
    assert command is importlib.import_module('framework.plugin').command
