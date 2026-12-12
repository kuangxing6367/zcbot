"""``zb plugin check`` 自检沙箱：不能把能正常加载的插件判成「不可用」。

真机上插件拿得到 ``ctx._framework``（配置、服务表、插件目录）且在运行中的事件
循环里被调用；自检早期只给一个严格空壳 ctx，于是 21 个官方插件里 18 个被判
「register(ctx) 失败: AttributeError: _framework」——结论完全失真。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from framework.plugin_dev.harness import PluginHarness, check_plugin


def _write_plugin(tmp_path, name, body):
    plugin_dir = tmp_path / name
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / 'main.py').write_text(body, encoding='utf-8')
    return str(plugin_dir)


def test_framework_handle_is_available(tmp_path):
    """register 里取 config / 服务表 / 插件目录，都必须能用。"""
    path = _write_plugin(tmp_path, 'uses_fw', '''
def register(ctx):
    fw = ctx._framework
    cfg = fw.config.get('demo', {}) or {}
    fw.services.register('demo', object())
    assert isinstance(fw.plugin_loader.plugins_dat_dir, str)
    ctx.log('cfg=%r' % (cfg,))
''')
    result = check_plugin(path)
    assert result.ok, result.errors
    assert not any('_framework' in e for e in result.errors)


def test_data_dir_points_to_temp_and_is_created(tmp_path):
    """ctx.get_data_dir() 给真实可写目录，且不落在仓库里。"""
    path = _write_plugin(tmp_path, 'writes_file', '''
def register(ctx):
    d = ctx.get_data_dir()
    assert d and os.path.isdir(d), d
    with open(os.path.join(d, 'x.txt'), 'w', encoding='utf-8') as f:
        f.write('ok')
''')
    body_import = 'import os\n'
    main = os.path.join(path, 'main.py')
    with open(main, encoding='utf-8') as f:
        src = f.read()
    with open(main, 'w', encoding='utf-8') as f:
        f.write(body_import + src)

    result = check_plugin(path)
    assert result.ok, result.errors


def test_running_loop_is_provided(tmp_path):
    """真机在事件循环里调 register；自检必须同样给一个运行中的循环。"""
    path = _write_plugin(tmp_path, 'needs_loop', '''
import asyncio

def register(ctx):
    loop = asyncio.get_running_loop()
    loop.create_task(asyncio.sleep(0))
''')
    result = check_plugin(path)
    assert result.ok, result.errors


def test_unsupported_private_attr_is_warning_not_error(tmp_path):
    """自检没模拟的内部接口只降级为告警：这是自检边界，不是插件写错。"""
    path = _write_plugin(tmp_path, 'private_attr', '''
def register(ctx):
    ctx._some_private_api()
''')
    with PluginHarness(path) as h:
        assert h.errors == []
        assert h.sandbox_limited is True
        assert any('_some_private_api' in w for w in h.warnings)


def test_real_attribute_error_still_fails(tmp_path):
    """插件自己的 AttributeError 仍必须判错，不能被沙箱兜底吃掉。"""
    path = _write_plugin(tmp_path, 'broken', '''
def register(ctx):
    None.not_a_real_attribute
''')
    result = check_plugin(path)
    assert not result.ok
    assert any('register(ctx) 失败' in e for e in result.errors)


def test_official_plugins_are_usable():
    """官方插件不许再出现「自检说不可用、真机却能加载」的假阴性。"""
    root = os.path.join(ROOT, 'core_plugins')
    failed = []
    for name in sorted(os.listdir(root)):
        plugin_dir = os.path.join(root, name)
        if not os.path.isfile(os.path.join(plugin_dir, 'main.py')):
            continue
        result = check_plugin(plugin_dir)
        if not result.ok:
            failed.append(f'{name}: {result.errors}')
    assert failed == [], failed


def test_register_side_effects_are_blocked(tmp_path):
    """register 里的进程级动作不能在检查进程里真发生。

    llm_load 在载荷不一致时会在 register 里释放文件并 ``os.execv`` 原地重启：
    自检若裸跑，检查进程会被换成整个框架（POSIX 上真的会启动框架）。
    """
    path = _write_plugin(tmp_path, 'restarts', '''
import os
import sys

def register(ctx):
    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    os.execv(sys.executable, [sys.executable, __file__])
    ctx.command('/never', lambda *a: None)
''')
    before = os.getcwd()
    with PluginHarness(path) as h:
        assert h.errors == [], h.errors
        assert os.getcwd() == before, '自检不能被插件 chdir 带跑'
        assert any('os.chdir' in w for w in h.warnings)
        assert any('os.execv' in w for w in h.warnings)


def test_register_subprocess_is_blocked_and_degrades(tmp_path):
    """起子进程属于自检能力边界：拦下并降级为告警，不判插件不可用。"""
    path = _write_plugin(tmp_path, 'spawns', '''
import subprocess

def register(ctx):
    subprocess.Popen(['true'])
''')
    result = check_plugin(path)
    assert result.ok, result.errors
    assert result.sandbox_limited is True
    assert any('子进程' in w for w in result.warnings)


def test_register_file_deletion_is_blocked(tmp_path):
    """导入/登记期删文件同样要拦：插件删的是用户数据，自检不该真删。"""
    target = tmp_path / 'keep.txt'
    target.write_text('x', encoding='utf-8')
    path = _write_plugin(tmp_path, 'deletes', '''
import os

def register(ctx):
    os.remove(%r)
''' % str(target))
    with PluginHarness(path) as h:
        assert h.errors == [], h.errors
        assert target.exists(), '自检把真实文件删掉了'
        assert any('os.remove' in w for w in h.warnings)


def test_positional_handler_is_recorded(tmp_path):
    """``ctx.command(pattern, handler)`` 是最常用写法，handler 在第二位。

    早期只认 ``args[0]``，于是自检把这类注册显示成「注册的 handler: （无）」，
    用户以为插件没登记上。
    """
    path = _write_plugin(tmp_path, 'positional', '''
def hello(event, match):
    return "hi"

def on_ping(request):
    return "pong"

def register(ctx):
    ctx.command("/hello", hello)
    ctx.api("/ping", ["GET"], on_ping)
''')
    with PluginHarness(path) as h:
        assert h.commands() == [('/hello', h.commands()[0][1])]
        assert h.commands()[0][1].__name__ == 'hello'
    result = check_plugin(path)
    assert result.handlers.get('command') == ['hello']
    assert result.handlers.get('api') == ['on_ping']
