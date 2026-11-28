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
