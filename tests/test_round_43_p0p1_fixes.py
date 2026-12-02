"""第 43 轮 P0/P1 回归测试。

- P0: users <n> 的 LIMIT 必须以绑定参数传入，不得把用户输入拼进 SQL。
- P1: update 下载必须流式限额写入，不得用 resp.content 把响应体全量读入内存。
"""
import contextlib
import io
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _capture_handlers(monkeypatch, module):
    """替换 register，捕获注册的 handler，避免污染全局终端命令注册表。"""
    captured = {}

    def _register(name, handler, description="", **kwargs):
        captured[name] = handler

    monkeypatch.setattr(module.terminal_commands, 'register', _register)
    return captured


def test_users_command_passes_limit_as_bound_parameter(monkeypatch, capsys):
    """users <n> 必须参数化 LIMIT：SQL 不含用户值，值走 params（round_43 P0）。

    修复前用 f-string 把 limit 拼进 SQL，本用例会失败。
    """
    from framework.terminal import cmd_info

    calls = []

    class _FakeDB:
        def query(self, sql, params=None):
            calls.append((sql, params))
            return []

    fw = type('Fw', (), {'db': _FakeDB()})()
    captured = _capture_handlers(monkeypatch, cmd_info)
    cmd_info.register(fw)

    handler = captured['users']
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        handler('7')

    assert calls, 'users 命令未调用 db.query'
    sql, params = calls[0]
    assert '%s' in sql and '7' not in sql, (
        f'LIMIT 值被拼进 SQL，而非参数化: {sql}')
    assert params == (7,), f'LIMIT 值必须作为绑定参数传入: {params!r}'


def test_update_download_is_streamed_and_capped(monkeypatch, capsys):
    """update 下载必须流式读取并实时限额；访问 resp.content 会立刻失败（round_43 P1）。

    修复前先 resp.content 全量读入内存再查体积，本用例会失败。
    """
    import requests

    from framework.terminal import cmd_update

    captured = _capture_handlers(monkeypatch, cmd_update)
    # 把上限缩到 1 MiB，用例不必真的下载 200 MiB。
    monkeypatch.setattr(cmd_update, 'UPDATE_MAX_DOWNLOAD_MB', 1)

    get_kwargs = []
    chunk_sizes = []
    yielded = []
    closed = []

    class _FakeResponse:
        status_code = 200
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            self.close()

        @property
        def content(self):
            raise AssertionError('resp.content 不得被读取（会把整个下载体读进内存）')

        def iter_content(self, chunk_size=1024):
            chunk_sizes.append(chunk_size)
            for marker in (b'a', b'b', b'c'):
                yielded.append(marker)
                yield marker * (600 * 1024)

        def close(self):
            closed.append(True)

    def _fake_get(_url, **kwargs):
        get_kwargs.append(kwargs)
        return _FakeResponse()

    monkeypatch.setattr(requests, 'get', _fake_get)
    cmd_update.register(type('Fw', (), {})())
    captured['update']('1.2.3')

    out = capsys.readouterr().out
    assert get_kwargs and get_kwargs[0].get('stream') is True, (
        f'下载请求必须以 stream=True 流式进行: {get_kwargs!r}')
    assert '超过' in out, f'超限下载未被及时拒绝: {out}'
    assert yielded == [b'a', b'b'], (
        f'达到上限后不应继续读取后续分块: {yielded!r}')
    assert all(0 < size <= 1024 * 1024 for size in chunk_sizes), (
        f'分块大小必须是受控的小块: {chunk_sizes!r}')
    assert closed, '下载响应必须被关闭，避免连接/句柄泄漏'
