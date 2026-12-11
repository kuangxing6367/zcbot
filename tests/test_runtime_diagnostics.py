"""启动期诊断信息必须真实：分配器探测、官方插件自检、console 配置校验。

这三条都是「跑起来才发现」的问题，之前全被静默吞掉：
- 分配器探测调了不存在的 ``sys.getallocatorname()``，任何平台都只会打印 unknown；
- 官方插件 rust_accel 在 async 函数里直接 ``proc.wait()``，被自己的预检判定为阻塞；
- console 段从未进过配置 schema，写了错类型也不会有任何提示。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from framework import memory as mem


def test_malloc_mode_defaults_to_pymalloc(monkeypatch):
    monkeypatch.delenv('PYTHONMALLOC', raising=False)
    mode = mem.malloc_mode()
    assert mode != 'unknown', 'CPython 上不应再落回 unknown'
    assert mode == 'pymalloc'


def test_malloc_mode_follows_env(monkeypatch):
    monkeypatch.setenv('PYTHONMALLOC', 'malloc')
    assert mem.malloc_mode() == 'malloc'


def test_malloc_mode_echoes_unusual_env(monkeypatch):
    """未知取值原样回报，便于排查用户到底设了什么。"""
    monkeypatch.setenv('PYTHONMALLOC', 'somethingnew')
    assert mem.malloc_mode() == 'PYTHONMALLOC=somethingnew'


def test_malloc_hint_never_says_unknown(monkeypatch, caplog):
    """启动提示实际走 log_malloc_hint，断言输出里不含 unknown。"""
    import logging
    monkeypatch.delenv('PYTHONMALLOC', raising=False)
    caplog.set_level(logging.INFO, logger='zcbot')
    mem.log_malloc_hint(logging.getLogger('zcbot'))
    text = caplog.text
    assert '[内存] 当前分配器' in text
    assert 'unknown' not in text


def test_official_plugins_pass_preflight():
    """官方插件必须过自己的预检：同步阻塞/等待/退出写法一律不允许。"""
    from framework.loader import source_scan as ss
    scanned, issues = ss.scan_tree(os.path.join(ROOT, 'core_plugins'))
    assert scanned > 0
    detail = '\n'.join(f'{i.path}:{i.lineno} {i.message}' for i in issues)
    assert issues == [], f'官方插件存在预检命中项：\n{detail}'


def test_console_section_is_validated():
    """console 段进了 schema：类型写错要能被指出来，正常值不许误报。"""
    from framework import config as config_mod

    cfg = config_mod.load_config()
    assert config_mod.validate_config(cfg) == []

    cfg['console']['ws_terminal_port'] = 'abc'
    issues = config_mod.validate_config(cfg)
    assert any('console.ws_terminal_port' in item for item in issues)

    cfg = config_mod.load_config()
    cfg['console']['ws_terminal_host'] = 123
    issues = config_mod.validate_config(cfg)
    assert any('console.ws_terminal_host' in item for item in issues)
