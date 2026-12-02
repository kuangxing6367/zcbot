"""第 49 轮 P1 修复的回归测试。

每条对应 findings 里的一条 P1；修复前这些测试会失败，修复后通过。
"""
import logging
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from framework.ipc.ipc_client import IpcClient
from framework.ipc.ipc_server import IpcServer


class _FailingListener:
    """accept 每次都抛出同一异常，用于模拟连接建立持续失败。"""

    def __init__(self, exc):
        self._exc = exc

    def accept(self):
        raise self._exc

    def close(self):
        pass


def test_ipc_server_accept_failure_is_observable(caplog):
    """accept 异常必须累计为可观测指标，不能只写日志后无人知晓。"""
    server = IpcServer(b'\x01' * 32)
    attempts = []

    def accept():
        attempts.append(1)
        if len(attempts) >= 3:
            server._closed = True  # 让 _accept_loop 在第三次失败后退出
        raise OSError('accept boom')

    server._listener = _FailingListener(None)
    server._listener.accept = accept

    with caplog.at_level(logging.ERROR, logger='zcbot'):
        server._accept_loop()

    assert len(attempts) == 3
    assert server.accept_error_count == 3, 'accept 失败次数必须可观测'
    assert isinstance(server.last_accept_error, OSError)
    assert 'IPC accept 失败' in ' '.join(r.message for r in caplog.records)


def test_ipc_client_heartbeat_failure_marks_disconnected(caplog):
    """心跳异常后必须判定连接断开，不能 connected 仍为 True 而心跳已停。"""

    class BoomConn:
        _closed = False

        def notify(self, channel, payload):
            raise OSError('notify boom')

        def close(self):
            self._closed = True

    client = IpcClient(('127.0.0.1', 65535), b'\x01' * 32,
                       heartbeat_interval=0)
    conn = BoomConn()
    client.conn = conn

    with caplog.at_level(logging.WARNING, logger='zcbot'):
        client._heartbeat_loop()

    assert client.connected is False, '心跳失败后 connected 不能仍为 True'
    assert isinstance(client.heartbeat_error, OSError)
    assert conn._closed is True, '心跳失败需关闭底层连接以快速失败'
    assert any('IPC 心跳失败' in r.message for r in caplog.records)
