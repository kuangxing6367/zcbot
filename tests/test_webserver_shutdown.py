"""Web 服务器停机顺序：waitress 必须先停 task_dispatcher，再 close。"""
import types

from framework.api.webserver import WebServer


def _stopped_server(calls):
    dispatcher = types.SimpleNamespace(
        shutdown=lambda **kw: calls.append(('dispatcher', kw)))

    def _close():
        calls.append(('close', {}))

    return types.SimpleNamespace(task_dispatcher=dispatcher, close=_close)


def test_stop_shuts_down_dispatcher_before_close():
    calls = []
    ws = object.__new__(WebServer)
    ws._running = True
    ws._server = _stopped_server(calls)
    ws._thread = None
    ws._api_server = None
    ws._api_thread = None

    ws.stop()

    assert calls == [
        ('dispatcher', {'cancel_pending': True, 'timeout': 5}),
        ('close', {}),
    ]


def test_stop_handles_bad_file_descriptor_without_raising(caplog):
    calls = []

    def _close():
        raise OSError(9, 'Bad file descriptor')

    ws = object.__new__(WebServer)
    ws._running = True
    ws._server = types.SimpleNamespace(
        task_dispatcher=types.SimpleNamespace(
            shutdown=lambda **kw: calls.append(('dispatcher', kw))),
        close=_close)
    ws._thread = None
    ws._api_server = None
    ws._api_thread = None

    ws.stop()
    assert calls, 'dispatcher 必须被调用'
    assert 'Bad file descriptor' not in caplog.text
