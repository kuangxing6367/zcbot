"""第 46 轮 P1 竞态修复的回归测试。

每条对应 findings 里的一条 P1：修复前这些测试会失败（丢失更新 / 误报失败 /
绕过单实例保护），修复后通过。
"""
import argparse
import builtins
import os
import shutil
import sys
import threading
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from framework.bootstrap import instance_lock as instance_lock_module
from framework.cli import utils as cli_utils
from framework.cli.commands import config as config_command


def _run_threads(jobs):
    """同时启动若干 worker，收集返回值与异常，避免线程卡死拖住整个套件。"""
    barrier = threading.Barrier(len(jobs))
    results = []
    errors = []
    threads = []

    def worker(job):
        try:
            barrier.wait()
            results.append(job())
        except BaseException as exc:  # 线程里不能让异常静默消失
            errors.append(exc)

    for job in jobs:
        t = threading.Thread(target=worker, args=(job,))
        t.start()
        threads.append(t)
    for t in threads:
        t.join(10)
    assert not any(t.is_alive() for t in threads), "并发线程未在 10s 内结束（疑似死锁）"
    assert not errors, errors
    return results


def test_set_core_plugin_enabled_concurrent_writes_are_not_lost(tmp_path, monkeypatch):
    """两个并发 enable 不能互相覆盖：read-modify-write 必须在同一把锁内。"""
    yaml_path = tmp_path / "core_plugins.yaml"
    yaml_path.write_text(
        "core_plugins:\n"
        "  plug_a:\n"
        "    enabled: false\n"
        "  other:\n"
        "    enabled: false\n",
        encoding="utf-8",
    )
    real_read = cli_utils.read_file

    def slow_read(path, default=""):
        # 放大读与写之间的窗口，让未加锁的交错必然发生
        time.sleep(0.05)
        return real_read(path, default)

    monkeypatch.setattr(cli_utils, "read_file", slow_read)
    # 一个改首条已有插件，一个追加新条目：两条写入基于同一份旧文本时必丢其一
    results = _run_threads([
        lambda: cli_utils.set_core_plugin_enabled(str(yaml_path), "plug_a", True),
        lambda: cli_utils.set_core_plugin_enabled(str(yaml_path), "plug_new", True),
    ])
    assert all(ok for ok, _detail in results), results
    assert cli_utils._yaml_get_enabled(
        str(yaml_path), "core_plugins", "plug_a", False) is True
    assert cli_utils._yaml_get_enabled(
        str(yaml_path), "core_plugins", "plug_new", False) is True


def test_enable_user_plugin_concurrent_disable_is_idempotent(tmp_path, monkeypatch):
    """并发两次 disable 不能把第二次误报成「移出失败」。"""
    plugin_dir = tmp_path / "plugins" / "demo"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "plugin.yaml").write_text("x: 1\n", encoding="utf-8")

    real_move = shutil.move
    move_calls = []

    def racing_move(src, dst):
        # 放大 isdir 检查与 move 之间的窗口；第二个移动者模拟「目录已被并发移走」
        move_calls.append(threading.get_ident())
        if len(move_calls) > 1:
            raise FileNotFoundError(src)
        time.sleep(0.05)
        return real_move(src, dst)

    monkeypatch.setattr(shutil, "move", racing_move)
    results = _run_threads([
        lambda: cli_utils.enable_user_plugin(str(tmp_path), "demo", False)
        for _ in range(2)
    ])
    assert all(ok for ok, _detail in results), results
    assert len(move_calls) == 1, "串行化后第二次调用不应再执行 move"
    assert not (tmp_path / "plugins" / "demo").exists()
    assert (tmp_path / "plugins_disabled" / "demo").is_dir()


def test_config_set_concurrent_keys_are_not_lost(tmp_path, monkeypatch):
    """并发 config set 不同 key，不能因为各自基于旧文本写回而丢掉其中一条。"""
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("language: zh\nother: v\n", encoding="utf-8")
    real_open = builtins.open

    class SlowReader:
        def __init__(self, handle):
            self._handle = handle

        def read(self, *args, **kwargs):
            # 让两次 set 都基于同一份旧文本，放大读-改-写窗口
            time.sleep(0.05)
            return self._handle.read(*args, **kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return self._handle.__exit__(*exc)

    def slow_open(file, mode="r", *args, **kwargs):
        handle = real_open(file, mode, *args, **kwargs)
        if str(file) == str(cfg_path) and "r" in mode:
            return SlowReader(handle)
        return handle

    # do_config 只在这个模块命名空间里查 open，注入不会污染其它模块
    monkeypatch.setattr(config_command, "open", slow_open, raising=False)

    def set_key(key, value):
        args = argparse.Namespace(action="set", key=key, value=[value])
        return config_command.do_config(args, str(tmp_path))

    results = _run_threads([
        lambda: set_key("language", "en"),
        lambda: set_key("other", "x"),
    ])
    assert results == [0, 0], results
    text = cfg_path.read_text(encoding="utf-8")
    assert "language: en" in text
    assert "other: x" in text


def test_stale_instance_lock_is_not_recreated(tmp_path, monkeypatch):
    """stale 锁处理不能 os.remove + reopen：那会给并发实例留出无保护窗口。"""
    lock_path = tmp_path / "zcbot.lock"
    lock_path.write_text("99999999", encoding="utf-8")  # 不存在的持有者 PID
    il = instance_lock_module
    monkeypatch.setattr(il, "instance_lock_path", lambda root: str(lock_path))
    monkeypatch.setattr(il, "pid_is_our_instance", lambda pid, root: False)

    real_try_lock = il.try_lock
    attempt = {"count": 0}

    def flaky_try_lock(fd):
        attempt["count"] += 1
        if attempt["count"] == 1:
            return False  # 模拟持有者刚死、锁尚未释放的第一次失败
        return real_try_lock(fd)

    monkeypatch.setattr(il, "try_lock", flaky_try_lock)

    real_open_lock_file = il.open_lock_file
    opened = []

    def counted_open(path):
        opened.append(path)
        return real_open_lock_file(path)

    monkeypatch.setattr(il, "open_lock_file", counted_open)

    real_remove_stale = il.remove_stale_lock
    removed = []

    def tracked_remove(path, fd):
        removed.append(path)
        return real_remove_stale(path, fd)

    monkeypatch.setattr(il, "remove_stale_lock", tracked_remove)

    try:
        fd = il.acquire_instance_lock(str(tmp_path))
        assert fd and fd > 0
        assert removed == [], "stale 锁不应被删除后重建"
        assert len(opened) == 1, "stale 分支不应二次 open 锁文件"
        assert lock_path.exists()
        assert il._INSTANCE_LOCK["fd"] == fd
    finally:
        il.cleanup_instance_lock()
        il._INSTANCE_LOCK["fd"] = None
        il._INSTANCE_LOCK["path"] = None
        if lock_path.exists():
            lock_path.unlink()
