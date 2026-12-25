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
