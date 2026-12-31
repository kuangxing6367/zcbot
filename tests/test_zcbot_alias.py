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


def test_python_dash_m_zcbot_does_not_crash():
    """`python -m zcbot` 走 runpy，别名 loader 必须能给出 code object。

    以前 `_ZcbotAliasLoader` 没有 get_code，直接在 runpy 里 AttributeError。
    """
    import os
    import subprocess

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ)
    env['ZCBOT_EASTER_EGG'] = '0'
    r = subprocess.run([sys.executable, '-m', 'zcbot'], cwd=root, env=env,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       text=True, timeout=60)
    assert r.returncode == 0, r.stdout
    assert 'usage: zb' in r.stdout or 'zb [' in r.stdout or 'COMMAND' in r.stdout
    assert 'AttributeError' not in r.stdout


def test_alias_loader_has_get_code():
    import importlib.util

    importlib.import_module("zcbot")

    spec = importlib.util.find_spec('zcbot.__main__')
    assert spec is not None and spec.loader is not None
    assert hasattr(spec.loader, 'get_code')
    code = spec.loader.get_code('zcbot.__main__')
    assert code is not None


def test_python_dash_m_framework_runs_cli():
    import os
    import subprocess

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ)
    env['ZCBOT_EASTER_EGG'] = '0'
    r = subprocess.run([sys.executable, '-m', 'framework'], cwd=root, env=env,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       text=True, timeout=60)
    assert r.returncode == 0, r.stdout
    assert 'COMMAND' in r.stdout or 'usage: zb' in r.stdout
