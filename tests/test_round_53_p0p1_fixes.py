"""第 53 轮 P0/P1 修复的回归测试。

覆盖：
- P1 依赖自检遇到无 Name 的残缺发行版元数据不应崩溃；
- P1 启动横幅失败时仍必须给出 root/管理员安全告警；
- P1 事件循环不支持信号注册时用 signal.signal 兜底设置 stop_event；
- P1 清理实例锁时不得删除解锁窗口内被其他实例接管的锁文件。
"""
import asyncio
import logging
import os
import signal as _signal
from email.message import Message
from types import SimpleNamespace

from framework import environment as env
from framework.bootstrap import app, deps_check, instance_lock


class _OsWithTakeover:
    """在 A 关闭锁 fd 时模拟 B 在原 inode 上写入自己的 PID。"""

    def __init__(self, os_mod, target_fd, other_pid):
        self._os = os_mod
        self.target_fd = target_fd
        self.other_pid = other_pid

    def __getattr__(self, name):
        return getattr(self._os, name)

    def close(self, fd):
        if fd == self.target_fd:
            self._os.lseek(fd, 0, self._os.SEEK_SET)
            self._os.ftruncate(fd, 0)
            self._os.write(fd, str(self.other_pid).encode('utf-8'))
        return self._os.close(fd)


def test_check_deps_skips_distribution_metadata_without_name(tmp_path, monkeypatch, caplog):
    """残缺 .dist-info 的 METADATA 无 Name 时，自检不能把 None 喂给 _norm 把启动搞挂。"""
    bad = SimpleNamespace(metadata=Message())
    good = SimpleNamespace(metadata=Message())
    good.metadata['Name'] = 'PyYAML'
    monkeypatch.setattr(deps_check._imd, 'distributions', lambda: [bad, good])
    monkeypatch.setattr(deps_check, 'code_root', lambda: str(tmp_path))
    (tmp_path / 'requirements.txt').write_text('pyyaml\n', encoding='utf-8')

    def no_install(*args, **kwargs):
        raise AssertionError('本用例不应进入安装流程')

    monkeypatch.setattr(deps_check, 'read_self_check_allow_missing', no_install)
    with caplog.at_level(logging.WARNING, logger='zcbot'):
        deps_check.check_and_install_deps()
    assert '缺少 Name' in caplog.text


def test_emit_startup_environment_warns_privilege_when_banner_fails(monkeypatch, caplog):
    """横幅探测抛异常时仍必须执行特权检查并给出安全告警。"""
    checked = []

    def boom(**kwargs):
        raise FileNotFoundError('工作目录已被删除')

    def fake_privileged():
        checked.append(True)
        return True, 'uid=0 (root)'

    monkeypatch.setattr(env, 'snapshot', boom)
    monkeypatch.setattr(env, 'is_privileged', fake_privileged)
    config = {'framework': {'startup_info': True, 'security': {'warn_if_root': True}}}
    with caplog.at_level(logging.WARNING, logger='zcbot'):
        app._emit_startup_environment(config=config)
    assert checked == [True]
    assert '[安全警告]' in caplog.text
    assert 'root' in caplog.text


def test_register_stop_signals_falls_back_when_loop_rejects(monkeypatch, caplog):
    """add_signal_handler 抛 NotImplementedError 时必须注册 signal.signal 兜底。"""
    loop = asyncio.new_event_loop()
    registered = {}

    class _LoopWithoutSignal:
        def add_signal_handler(self, sig, callback):
            raise NotImplementedError('Windows ProactorEventLoop')

        def call_soon_threadsafe(self, callback, *args):
            return loop.call_soon_threadsafe(callback, *args)

    fake_signal = SimpleNamespace(
        SIGINT=_signal.SIGINT,
        SIGTERM=_signal.SIGTERM,
        signal=lambda sig, handler: registered.__setitem__(sig, handler),
    )
    monkeypatch.setattr(app, 'signal', fake_signal)
    stop_event = asyncio.Event()
    try:
        with caplog.at_level(logging.WARNING, logger='zcbot'):
            app._register_stop_signals(_LoopWithoutSignal(), stop_event)
        assert set(registered) == {_signal.SIGINT, _signal.SIGTERM}
        assert 'signal.signal' in caplog.text
        assert not stop_event.is_set()

        registered[_signal.SIGTERM](_signal.SIGTERM, None)
        loop.run_until_complete(asyncio.wait_for(stop_event.wait(), timeout=1))
        assert stop_event.is_set()
    finally:
        loop.close()


def test_cleanup_keeps_lock_file_taken_over_by_another_instance(tmp_path, monkeypatch):
    """解锁后到删除前被 B 接管的锁文件，A 清理时不得删除。"""
    lock_path = str(tmp_path / 'zcbot.lock')
    fd = instance_lock.open_lock_file(lock_path)
    instance_lock.write_lock_pid(fd)
    instance_lock._INSTANCE_LOCK['path'] = lock_path
    instance_lock._INSTANCE_LOCK['fd'] = fd
    other_pid = os.getpid() + 1_000_000
    monkeypatch.setattr(instance_lock, 'os', _OsWithTakeover(os, fd, other_pid))
    try:
        instance_lock.cleanup_instance_lock()
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

    assert os.path.exists(lock_path), 'A 不得删除 B 已接管的锁文件'
    with open(lock_path, encoding='utf-8') as f:
        assert f.read().strip() == str(other_pid)
    assert instance_lock._INSTANCE_LOCK['fd'] is None
    assert instance_lock._INSTANCE_LOCK['path'] is None
