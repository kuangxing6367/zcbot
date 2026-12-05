"""第 42 轮 P1 回归：双进程 IPC 命令不得阻塞终端输入线程。"""
import asyncio
import builtins
import os
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _running_loop():
    """在一个后台线程里跑真实事件循环，run_coroutine_threadsafe 才能落地。"""
    loop = asyncio.new_event_loop()
    ready = threading.Event()

    def _run():
        loop.call_soon_threadsafe(ready.set)
        loop.run_forever()

    thread = threading.Thread(target=_run, daemon=True, name='r42-loop')
    thread.start()
    assert ready.wait(5), '测试事件循环未能启动'
    return loop, thread


def _stop_loop(loop, thread):
    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=5)
    loop.close()


def _start_reader(term, lines, second_input):
    """喂两行输入；第二次 input() 被调用时置位 second_input。"""
    calls = []
    iterator = iter(lines)

    def _fake_input(*_args, **_kwargs):
        calls.append(1)
        try:
            line = next(iterator)
        except StopIteration:
            term._running = False
            raise EOFError from None
        if len(calls) >= 2:
            second_input.set()
        return line

    thread = threading.Thread(target=term._read_loop, daemon=True, name='r42-reader')
    return thread, _fake_input


def test_ipc_forwarded_command_does_not_block_input_thread(monkeypatch):
    """target=host 的慢命令不应让输入线程卡在 .result() 上（round_42 P1）。"""
    from framework.terminal.command import terminal_commands
    from framework.terminal.input import TerminalInput

    loop, loop_thread = _running_loop()
    started = threading.Event()
    release = threading.Event()
    second_input = threading.Event()

    async def slow_command(_line):
        started.set()
        # 模拟 IPC 往返慢：协程不结束，旧实现的 .result() 会一直等在这里
        await asyncio.to_thread(release.wait, 5.0)

    fw = type('Fw', (), {'loop': loop, 'config': {}, '_role': 'core'})()
    term = TerminalInput(fw)
    term._running = True
    monkeypatch.setattr(term, '_execute_command', slow_command)

    name = '_r42_ipc_cmd'
    terminal_commands.register(name, lambda args: None, target='host')
    reader, fake_input = _start_reader(term, [name, 'help'], second_input)
    monkeypatch.setattr(builtins, 'input', fake_input)
    reader.start()
    try:
        assert started.wait(3), '命令协程没有开始执行'
        # 修复前：输入线程阻塞在 future.result()，第二次 input() 不会发生
        assert second_input.wait(2.0), (
            'IPC 转发命令阻塞了输入线程，终端在此期间无响应'
        )
    finally:
        release.set()
        term._running = False
        reader.join(timeout=5)
        terminal_commands.remove(name)
        _stop_loop(loop, loop_thread)


def test_core_interactive_command_still_blocks_input_thread(monkeypatch):
    """core 归属的独占 stdin 命令必须继续等待，避免与交互界面抢键。"""
    from framework.terminal.command import terminal_commands
    from framework.terminal.input import TerminalInput

    loop, loop_thread = _running_loop()
    started = threading.Event()
    release = threading.Event()
    second_input = threading.Event()

    async def slow_command(_line):
        started.set()
        await asyncio.to_thread(release.wait, 5.0)

    fw = type('Fw', (), {'loop': loop, 'config': {}, '_role': 'core'})()
    term = TerminalInput(fw)
    term._running = True
    monkeypatch.setattr(term, '_execute_command', slow_command)

    name = '_r42_local_cmd'
    terminal_commands.register(name, lambda args: None)  # 默认 target=core
    reader, fake_input = _start_reader(term, [name, 'help'], second_input)
    monkeypatch.setattr(builtins, 'input', fake_input)
    reader.start()
    try:
        assert started.wait(3), '命令协程没有开始执行'
        assert not second_input.wait(0.5), (
            '独占 stdin 的 core 命令不应被后台化，否则会与交互界面抢键'
        )
    finally:
        release.set()
        term._running = False
        reader.join(timeout=5)
        terminal_commands.remove(name)
        _stop_loop(loop, loop_thread)
