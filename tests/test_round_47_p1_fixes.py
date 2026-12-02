"""第 47 轮 P1 修复的回归测试。

每条对应 findings 里的一条 P1；修复前这些测试会失败（YAML 被污染 /
热重载无限重启 / --follow 永久阻塞），修复后通过。
"""
import argparse
import os
import sys

import yaml

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from framework.cli.commands import config as config_command
from framework.cli.commands import debug as debug_command
from framework.cli.commands import run as run_command
from framework.control.client import ControlError


class _StopLoop(Exception):
    """兜底哨兵：修复前循环无界，靠它让测试失败而不是永久挂住。"""


class _Clock:
    """假时钟：sleep 推进逻辑时间，超过上限抛哨兵。"""

    def __init__(self, limit=500):
        self.now = 1000.0
        self.sleeps = 0
        self.limit = limit

    def time(self):
        return self.now

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps += 1
        if self.sleeps > self.limit:
            raise _StopLoop()
        self.now += seconds


# --------------------------------------------------------------------------
# P1-1: config.set 把未转义的用户输入写进 YAML
# --------------------------------------------------------------------------
def test_config_set_escapes_yaml_special_chars(tmp_path):
    """带 # 和换行的值必须作为标量写入，不能篡改/截断配置文件。"""
    cfg = tmp_path / "config.yaml"
    cfg.write_text("language: zh\nother: keep\n", encoding="utf-8")

    args = argparse.Namespace(action="set", key="language",
                              value=["zh-CN # comment"])
    assert config_command.do_config(args, str(tmp_path)) == 0

    args = argparse.Namespace(action="set", key="note",
                              value=["x", "injected: yes"])
    assert config_command.do_config(args, str(tmp_path)) == 0

    loaded = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert loaded["language"] == "zh-CN # comment"
    assert loaded["other"] == "keep"
    assert loaded["note"] == "x injected: yes"
    assert "injected" not in loaded, "值里的换行不得注入新的 YAML 键"


# --------------------------------------------------------------------------
# P1-2: 热重载没有最大重启次数限制
# --------------------------------------------------------------------------
class _FakeProc:
    def poll(self):
        return None

    def terminate(self):
        pass

    def wait(self, timeout=None):
        pass

    def kill(self):
        pass


def test_reload_stops_after_consecutive_restart_limit(tmp_path, monkeypatch, capsys):
    """文件一直变导致连续重启时，必须在上限处停止而不是无限 spawn。"""
    (tmp_path / "startup.py").write_text("# bot\n", encoding="utf-8")
    watch_calls = []

    def fake_watch_files(working_dir, extra_dirs):
        # 每次返回不同的文件集合，保证 changed 每轮都非空
        watch_calls.append(1)
        return {"mod_%d.py" % len(watch_calls): 0.0}

    spawns = []

    def fake_spawn(python_path, file_path, working_dir):
        spawns.append(file_path)
        return _FakeProc()

    monkeypatch.setattr(run_command, "_watch_files", fake_watch_files)
    monkeypatch.setattr(run_command, "_spawn", fake_spawn)
    monkeypatch.setattr(run_command, "time", _Clock())

    args = argparse.Namespace(file="startup.py", reload=True, reload_dirs=None,
                              reload_delay=0.0, python_path=None, max_restarts=3)
    rc = run_command.do_run(args, str(tmp_path))

    assert rc == 1
    assert len(spawns) == 4, "初次启动 + 最多 3 次重启，之后必须停下"
    assert "已停止热重载" in capsys.readouterr().out


# --------------------------------------------------------------------------
# P1-3: debug blackbox --follow 缺少超时 / 断连退出机制
# --------------------------------------------------------------------------
class _IdleClient:
    def frames(self, **kwargs):
        return {"frames": []}


def test_follow_exits_after_idle_timeout(monkeypatch, capsys):
    """长时间没有任何新帧时必须自己退出，不能永久占用终端/CI。"""
    clock = _Clock()
    monkeypatch.setattr(debug_command, "time", clock)
    args = argparse.Namespace(json=False, follow_timeout=30, follow_max_errors=5)

    rc = debug_command._follow(_IdleClient(), args)

    assert rc == 1
    assert clock.sleeps < 100, "不应无限循环等待"
    assert "连接已超时" in capsys.readouterr().out


class _BrokenClient:
    def __init__(self):
        self.calls = 0

    def frames(self, **kwargs):
        self.calls += 1
        if self.calls == 1:
            return {"frames": []}
        raise ControlError("连接已断开")


def test_follow_exits_after_repeated_connection_errors(monkeypatch, capsys):
    """连接中断后重试若干次就退出，不能让异常无限冒泡或永久阻塞。"""
    clock = _Clock()
    monkeypatch.setattr(debug_command, "time", clock)
    args = argparse.Namespace(json=False, follow_timeout=60, follow_max_errors=3)

    rc = debug_command._follow(_BrokenClient(), args)

    assert rc == 1
    assert "连接已断开" in capsys.readouterr().out
