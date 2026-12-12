"""``framework.process_restart``：重启必须真的把新进程带起来。

回归点：``os.execv(sys.executable, [...])`` 在 Windows 上把 argv 用空格裸拼成
命令行，默认安装路径 ``C:\\Program Files\\Python3xx\\python.exe`` 因此被拆开，
原进程被替换掉、新进程立刻报错退出——表现为「重启后框架没了」且无任何日志。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from framework import process_restart as pr


def test_build_argv_uses_current_interpreter():
    argv = pr.build_restart_argv(os.path.join(ROOT, 'startup.py'), ['--debug'])
    assert argv[0] == sys.executable
    assert argv[1] == os.path.abspath(os.path.join(ROOT, 'startup.py'))
    assert argv[2:] == ['--debug']


def test_build_argv_defaults_to_passthrough():
    argv = pr.build_restart_argv(os.path.join(ROOT, 'startup.py'))
    assert argv[2:] == sys.argv[1:]


def test_posix_uses_plain_execv(monkeypatch):
    calls = []
    monkeypatch.setattr(pr.os, 'name', 'posix')
    monkeypatch.setattr(pr.os, 'execv', lambda path, argv: calls.append((path, argv)))
    pr.reexec(['/usr/bin/python3', '/srv/app/main.py'])
    assert calls == [('/usr/bin/python3', ['/usr/bin/python3', '/srv/app/main.py'])]


def test_windows_without_space_uses_execv(monkeypatch):
    calls = []
    monkeypatch.setattr(pr.os, 'name', 'nt')
    monkeypatch.setattr(pr.os, 'execv', lambda path, argv: calls.append((path, argv)))
    pr.reexec([r'C:\Python313\python.exe', r'C:\app\main.py'])
    assert calls == [(r'C:\Python313\python.exe',
                      [r'C:\Python313\python.exe', r'C:\app\main.py'])]


def test_windows_spaced_path_uses_short_path(monkeypatch):
    calls = []
    monkeypatch.setattr(pr.os, 'name', 'nt')
    monkeypatch.setattr(pr.os, 'execv', lambda path, argv: calls.append((path, argv)))
    monkeypatch.setattr(pr, '_windows_short_path', lambda p: r'C:\PROGRA~1\PYTHON~1\python.exe')
    pr.reexec([r'C:\Program Files\Python313\python.exe', r'C:\app\main.py'])
    assert calls == [(r'C:\PROGRA~1\PYTHON~1\python.exe',
                      [r'C:\PROGRA~1\PYTHON~1\python.exe', r'C:\app\main.py'])]


def test_windows_spaced_path_without_short_name_spawns_quoted(monkeypatch):
    """短名不可用时退回起子进程，命令行必须带引号，不能裸拼。"""
    spawned = []
    exited = []

    class FakeProc:
        def __init__(self, cmdline, **kwargs):
            spawned.append(cmdline)

    monkeypatch.setattr(pr.os, 'name', 'nt')
    monkeypatch.setattr(pr, '_windows_short_path', lambda p: None)
    monkeypatch.setattr(pr.subprocess, 'Popen', FakeProc)
    monkeypatch.setattr(pr.os, '_exit', lambda code: exited.append(code))
    monkeypatch.setattr(pr.sys.stdout, 'flush', lambda: None)
    monkeypatch.setattr(pr.sys.stderr, 'flush', lambda: None)

    pr.reexec([r'C:\Program Files\Python313\python.exe', r'C:\app\main.py'])

    assert exited == [0]
    assert len(spawned) == 1
    assert spawned[0].startswith('"C:\\Program Files\\Python313\\python.exe"')
    assert spawned[0].endswith(r'C:\app\main.py')


def test_windows_spaced_arg_forces_quoted_spawn(monkeypatch):
    """解释器路径没问题、但透传参数含空格时也不能 execv：裸拼会把它拆成两个参数。"""
    spawned = []
    exited = []

    class FakeProc:
        def __init__(self, cmdline, **kwargs):
            spawned.append(cmdline)

    monkeypatch.setattr(pr.os, 'name', 'nt')
    monkeypatch.setattr(pr, '_windows_short_path', lambda p: r'C:\PROGRA~1\python.exe')
    monkeypatch.setattr(pr.subprocess, 'Popen', FakeProc)
    monkeypatch.setattr(pr.os, '_exit', lambda code: exited.append(code))
    monkeypatch.setattr(pr.sys.stdout, 'flush', lambda: None)
    monkeypatch.setattr(pr.sys.stderr, 'flush', lambda: None)

    pr.reexec([r'C:\Python313\python.exe', r'C:\app\main.py', '--config', 'C:\\My Config\\a.yaml'])

    assert exited == [0]
    assert '"C:\\My Config\\a.yaml"' in spawned[0]


def test_short_path_has_no_space_when_available():
    """真机取短路径：能取到时必须不含空格（否则等于没解决）。"""
    short = pr._windows_short_path(sys.executable)
    if short is None:
        return
    assert ' ' not in short
    assert short.lower().endswith('python.exe')


def test_empty_argv_is_rejected():
    try:
        pr.reexec([])
    except ValueError:
        return
    raise AssertionError('空 argv 必须报错')
