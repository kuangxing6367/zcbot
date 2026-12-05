"""终端命令的「执行上下文」标记。

有些命令需要真正的交互式 TTY（全屏界面：`code`、内置 `tui` 面板）。当命令是
经**远程通道**触发的——本地调试控制台（`python startup.py attach`）或 HTTP
`/api/terminal/exec`——时，进程侧根本没有可用的终端，去启动全屏界面只会得到
Windows 的 `0xC0000142 (STATUS_DLL_INIT_FAILED)` 之类的失败。

这里用一个线程局部标记让命令处理器能识别「我是被远程调用的」，从而给出明确
指引而不是盲目 spawn 子进程。

用法：
    from framework.terminal.context import remote_session, is_remote_session

    with remote_session():
        handler(args)            # 期间 is_remote_session() 为 True
"""
import contextlib
import io
import sys
import threading

_local = threading.local()
# stdout 是进程级的：redirect_stdout 会把后台线程/并发请求的输出写进同一个缓冲区。
# 这里只安装一次路由代理，真正的目标由各线程的局部变量决定。
_ROUTER_LOCK = threading.Lock()
_ROUTER_USERS = 0
_REAL_STDOUT = None


class remote_session:
    """上下文管理器：标记「当前线程正在为远程通道执行终端命令」。"""

    def __enter__(self):
        self._prev = getattr(_local, 'remote', False)
        _local.remote = True
        return self

    def __exit__(self, *exc):
        _local.remote = self._prev
        return False


def is_remote_session() -> bool:
    """当前线程是否正在为远程通道执行命令。"""
    return bool(getattr(_local, 'remote', False))


def run_command_handler(handler, args, framework=None, buf=None, timeout=120):
    """同步/异步终端命令统一执行入口。

    终端 handler 有两种形态：`input.py` / `base.py` 会按 `iscoroutinefunction`
    分流并 await；但 Web `/api/terminal/exec`、本地调试控制台、终端面板以前
    一律直接 `handler(args)`——async handler 返回 coroutine 从未被 await，
    print 也不执行，表现为「命令静默失效」（如 `recv`）。这里统一收口。

    - 同步 handler 留在调用线程直接跑，stdout 走本线程 capture。
    - 异步 handler 必须在框架事件循环上 await；print 发生在 loop 线程，
      故先把目标 buffer 装进 loop 线程的 thread-local，跑完恢复。
    """
    import asyncio
    import inspect
    if not inspect.iscoroutinefunction(handler):
        return handler(args)

    loop = getattr(framework, 'loop', None) if framework is not None else None
    if loop is None or not loop.is_running():
        # 无运行中的 loop（未启动/测试态）：就地跑完，不静默丢协程。
        return asyncio.run(handler(args))

    async def _run():
        prev = getattr(_local, 'capture', None)
        if buf is not None:
            _local.capture = buf
        try:
            return await handler(args)
        finally:
            _local.capture = prev

    fut = asyncio.run_coroutine_threadsafe(_run(), loop)
    return fut.result(timeout=timeout)


class _StdoutRouter:
    """进程级 stdout 代理：按当前线程决定写入哪个缓冲区（或原 stdout）。"""

    def __init__(self, real):
        self._real = real

    def write(self, text):
        buf = getattr(_local, 'capture', None)
        if buf is not None:
            buf.write(text)
        else:
            self._real.write(text)
        return len(text)

    def flush(self):
        buf = getattr(_local, 'capture', None)
        if buf is None:
            self._real.flush()
        else:
            flush = getattr(buf, 'flush', None)
            if flush:
                flush()

    def __getattr__(self, name):
        return getattr(self._real, name)


@contextlib.contextmanager
def capture_stdout():
    """只捕获当前线程的 stdout，其他线程的输出不受影响（审计 R10-P1）。"""
    global _ROUTER_USERS, _REAL_STDOUT
    buf = io.StringIO()
    previous = getattr(_local, 'capture', None)
    with _ROUTER_LOCK:
        if _ROUTER_USERS == 0:
            _REAL_STDOUT = sys.stdout
            sys.stdout = _StdoutRouter(_REAL_STDOUT)
        _ROUTER_USERS += 1
    _local.capture = buf
    try:
        yield buf
    finally:
        _local.capture = previous
        with _ROUTER_LOCK:
            _ROUTER_USERS -= 1
            if _ROUTER_USERS == 0:
                if isinstance(sys.stdout, _StdoutRouter) and sys.stdout._real is _REAL_STDOUT:
                    sys.stdout = _REAL_STDOUT
                _REAL_STDOUT = None
