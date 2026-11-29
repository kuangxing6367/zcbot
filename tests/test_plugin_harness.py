"""PluginHarness / check_plugin 的行为测试。

用真实临时目录写插件，不复用 tests/plugin_test 的 pytest 夹具，借此也验证 harness
本身不依赖 pytest 环境。每个用例都断言具体结果，功能缺失时会失败。
"""
import os
import sys
import threading

from framework.plugin_dev.harness import PluginHarness, check_plugin

NORMAL_PLUGIN = """
from framework.plugin import command, on_message


@command('/echo', description='回显')
def echo_cmd(event, match):
    return 'cmd-ok'


@on_message
def on_msg(event):
    return 'msg-ok'
"""


def _plugin(tmp_path, source, name='demo'):
    d = tmp_path / name
    d.mkdir()
    (d / 'main.py').write_text(source, encoding='utf-8')
    return str(d)


def test_normal_plugin_lists_handlers_and_commands(tmp_path):
    """装饰器写法：命令与消息 handler 都要被正确列出，且可直接调用。"""
    d = _plugin(tmp_path, NORMAL_PLUGIN, 'normal')

    with PluginHarness(d) as h:
        assert h.errors == []
        assert sorted(fn.__name__ for fn in h.handlers()) == ['echo_cmd', 'on_msg']
        assert [p for p, _ in h.commands()] == ['/echo']
        assert [fn.__name__ for fn in h.handlers('on')] == ['on_msg']
        assert h.call('command', None, None) == 'cmd-ok'

    result = check_plugin(d)
    assert result.ok is True
    assert result.handlers['command'] == ['echo_cmd']
    assert result.handlers['on'] == ['on_msg']
    assert result.errors == []
    assert result.name == 'normal'
    assert result.path == os.path.abspath(d)


def test_register_ctx_style_is_supported(tmp_path):
    """真实加载器的 register(ctx) 直写路径也必须被 harness 支持。"""
    d = _plugin(tmp_path, """
def register(ctx):
    ctx.command('/direct', handler=lambda event, match: 'direct-ok')
    ctx.on('member.join', handler=lambda event: 'join-ok')
""", 'direct')

    with PluginHarness(d) as h:
        assert [p for p, _ in h.commands()] == ['/direct']
        assert len(h.handlers('on')) == 1
        assert h.call('command', None, None) == 'direct-ok'
        assert h.call('on', None) == 'join-ok'


def test_import_exception_goes_to_errors(tmp_path):
    """import 期 raise 不能冒到调用方，必须落到 errors 并让 ok 为 False。"""
    d = _plugin(tmp_path, "raise RuntimeError('boom')\n", 'boom')

    result = check_plugin(d)
    assert result.ok is False
    assert result.errors
    assert 'RuntimeError' in result.errors[0]
    assert 'boom' in result.errors[0]

    with PluginHarness(d) as h:
        assert h.errors
        assert h.handlers() == []


def test_syntax_error_is_captured(tmp_path):
    """语法错误也是导入失败的一种，同样只进 errors。"""
    d = _plugin(tmp_path, 'def broken(:\n', 'bad_syntax')

    result = check_plugin(d)
    assert result.ok is False
    assert any('SyntaxError' in e for e in result.errors)


def test_db_close_is_warning_only(tmp_path):
    """import 期关库只记 warning，不判失败，也不真的关闭连接。"""
    d = _plugin(tmp_path, """
from framework.database.db import Database

db = Database({'type': 'sqlite', 'path': ':memory:'})
db.close()
db.shutdown()
""", 'dbclose')

    result = check_plugin(d)
    assert result.ok is True
    assert result.errors == []
    assert any('close()' in w for w in result.warnings)
    assert any('shutdown()' in w for w in result.warnings)


def test_non_daemon_thread_is_warning_and_not_started(tmp_path):
    """非守护线程记 warning，且被定向 patch 拦下，没有真的起线程。"""
    d = _plugin(tmp_path, """
import threading

t = threading.Thread(target=lambda: None, name='plugin_worker')
t.start()
""", 'threaded')

    before = threading.active_count()
    result = check_plugin(d)
    assert threading.active_count() == before
    assert result.ok is True
    assert result.errors == []
    assert any('非守护线程' in w for w in result.warnings)


def test_daemon_thread_does_not_warn(tmp_path):
    """守护线程是允许的，不能误报。"""
    d = _plugin(tmp_path, """
import threading

t = threading.Thread(target=lambda: None, name='daemon_worker', daemon=True)
t.start()
""", 'daemon')

    # 清单合规时不产生「缺 plugin.yaml」warning，保持本用例原本的断言强度。
    (tmp_path / 'daemon' / 'plugin.yaml').write_text(
        'id: "daemon"\nname: "Daemon"\nversion: "0.1.0"\n'
        'description: "daemon"\nauthor: "tester"\n', encoding='utf-8')

    result = check_plugin(d)
    assert result.ok is True
    assert result.warnings == []


def test_socket_bind_is_warning_only(tmp_path):
    """import 期绑定端口只记 warning，不判失败。"""
    d = _plugin(tmp_path, """
import socket

s = socket.socket()
s.bind(('127.0.0.1', 0))
""", 'sockbind')

    result = check_plugin(d)
    assert result.ok is True
    assert result.errors == []
    assert any('socket' in w for w in result.warnings)


def test_repeated_harness_on_same_dir_has_no_pollution(tmp_path):
    """连续两次加载同一目录，第二次不能把第一次的登记再重放一遍。"""
    d = _plugin(tmp_path, NORMAL_PLUGIN, 'repeat')

    with PluginHarness(d, name='repeat') as first:
        assert len(first.commands()) == 1
        assert len(first.handlers()) == 2

    with PluginHarness(d, name='repeat') as second:
        assert len(second.commands()) == 1
        assert len(second.handlers()) == 2
        assert sorted(fn.__name__ for fn in second.handlers()) == ['echo_cmd', 'on_msg']


def test_different_plugins_do_not_share_handlers(tmp_path):
    """空插件看不到前一个插件的 handler。"""
    a = _plugin(tmp_path, NORMAL_PLUGIN, 'plugina')
    b = _plugin(tmp_path, 'def register(ctx):\n    pass\n', 'pluginb')

    with PluginHarness(a, name='plugina') as first:
        assert first.handlers()

    with PluginHarness(b, name='pluginb') as second:
        assert second.handlers() == []
        assert second.commands() == []


def test_sys_modules_and_path_fully_restored(tmp_path):
    """退出后主模块、短名子模块与临时 sys.path 都不残留。"""
    d = _plugin(tmp_path, '', 'cleanmod')
    helper = 'zcbot_harness_helper_probe'
    (tmp_path / 'cleanmod' / (helper + '.py')).write_text('VALUE = 7\n', encoding='utf-8')
    (tmp_path / 'cleanmod' / 'main.py').write_text(
        'import %s\nfrom framework.plugin import command\n'
        '@command("/x")\ndef x(event, match):\n    return %s.VALUE\n' % (helper, helper),
        encoding='utf-8')

    with PluginHarness(d, name='cleanmod') as h:
        assert 'plugin_cleanmod' in sys.modules
        assert helper in sys.modules
        assert d in sys.path
        assert h.call('command', None, None) == 7

    assert 'plugin_cleanmod' not in sys.modules
    assert helper not in sys.modules
    assert d not in sys.path

    from framework.plugin import has_pending
    assert has_pending('plugin_cleanmod') is False
