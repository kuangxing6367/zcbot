"""CLI 两个上手坑的回归：显式 -w 生效 + 生成的 startup.py 不与 startup 模块循环导入。"""
import os
import subprocess
import sys

from framework.cli import main as cli_main
from framework.cli.utils import read_version

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_init_explicit_workdir_is_state_root(tmp_path, monkeypatch):
    """显式 -w 时 zb init 落到 <workdir>/data，不碰全局 ZCBOT_HOME。"""
    home = tmp_path / 'home'
    work = tmp_path / 'work'
    work.mkdir()
    monkeypatch.setenv('ZCBOT_HOME', str(home))
    monkeypatch.chdir(work)

    assert cli_main(['-w', str(work), 'init']) == 0
    assert (work / 'data' / 'config.yaml').is_file()
    assert (work / 'data' / 'plugins').is_dir()
    assert not (home / 'data' / 'config.yaml').exists()


def test_init_default_writes_current_dir_without_env(tmp_path, monkeypatch):
    """无 -w、无 ZCBOT_HOME 时 zb init 在当前目录初始化（状态落 <cwd>/data）。"""
    work = tmp_path / 'mybot'
    work.mkdir()
    monkeypatch.delenv('ZCBOT_HOME', raising=False)
    monkeypatch.chdir(work)

    assert cli_main(['init']) == 0
    assert (work / 'data' / 'config.yaml').is_file()
    assert (work / 'data' / 'plugins').is_dir()
    assert os.environ.get('ZCBOT_HOME') == str(work)


def test_in_site_packages_detects_install_layouts(tmp_path, monkeypatch):
    """pip 安装态（含大小写差异 / 非标准路径）必须判为安装目录，避免状态写进去。"""
    from framework.paths import _in_site_packages

    fake_site = tmp_path / 'Lib' / 'site-packages'
    monkeypatch.setattr('sysconfig.get_paths',
                        lambda: {'purelib': str(fake_site), 'platlib': str(fake_site)})
    monkeypatch.setattr('site.getsitepackages', lambda: [str(fake_site)], raising=False)
    monkeypatch.setattr('site.getusersitepackages', lambda: str(fake_site), raising=False)

    assert _in_site_packages(str(fake_site / 'framework'))
    # 大小写归一：在大小写不敏感的系统上路径大小写不同也应命中
    if os.name == 'nt':
        shuffled = ''.join(c.upper() if i % 2 else c for i, c in enumerate(str(fake_site)))
        assert _in_site_packages(shuffled + '/framework')
    # 路径段兜底：sysconfig / site 都不含该路径时
    other = tmp_path / 'opt' / 'site-packages' / 'framework'
    assert _in_site_packages(str(other))
    # 前缀边界：site-packages-extra 不是 site-packages
    neighbour = tmp_path / 'site-packages-extra' / 'framework'
    assert not _in_site_packages(str(neighbour))
    # 源码运行态：仓库根不是安装目录
    assert not _in_site_packages(ROOT)


def test_init_without_workdir_keeps_global_home(tmp_path, monkeypatch):
    """不传 -w 时保持原有全局 home 行为，不破坏存量部署。"""
    home = tmp_path / 'home'
    work = tmp_path / 'work'
    work.mkdir()
    monkeypatch.setenv('ZCBOT_HOME', str(home))
    monkeypatch.chdir(work)

    assert cli_main(['init']) == 0
    assert (home / 'data' / 'config.yaml').is_file()
    assert not (work / 'data').exists()


def test_generated_launcher_runs_in_same_dir_without_circular_import(tmp_path):
    """生成的 startup.py 与 startup 模块同名，在其所在目录执行不得循环导入。"""
    work = tmp_path / 'work'
    work.mkdir()
    assert cli_main(['-w', str(work), 'generate']) == 0
    launcher = work / 'startup.py'
    assert launcher.is_file()

    env = dict(os.environ)
    # 模拟 pip 安装态：源码根通过 PYTHONPATH 提供 framework / startup 包，
    # 而 cwd（生成目录）里另有一份同名的 startup.py。
    env['PYTHONPATH'] = ROOT + (os.pathsep + env['PYTHONPATH'] if env.get('PYTHONPATH') else '')
    env.pop('ZCBOT_HOME', None)
    proc = subprocess.run(
        [sys.executable, 'startup.py', '--version'],
        cwd=str(work), env=env, capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert read_version() in proc.stdout, proc.stdout
    assert 'ImportError' not in proc.stderr


def test_bare_create_defaults_to_project(tmp_path, monkeypatch, capsys):
    """`zb create` 不带子命令 = 创建项目；不能因 Namespace 缺 name 崩溃。"""
    monkeypatch.chdir(tmp_path)
    assert cli_main(['create']) == 0
    assert (tmp_path / 'awesome-bot' / 'config.yaml').is_file()
    assert '已创建项目' in capsys.readouterr().out
