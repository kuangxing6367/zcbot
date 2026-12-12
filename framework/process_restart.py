"""进程原地重启的唯一实现。

框架里有四处「重启自己」：Web 控制台 ``POST /api/restart``、终端 ``restart``
命令、内存分配器策略生效后的重新 exec、以及 ``llm_load`` 载荷更新后的自动重启。
它们原先各自 ``os.execv(sys.executable, [...])``，在 Windows 上会静默失效。

原因：CPython 的 ``os.execv`` 在 Windows 走 msvcrt 的 ``_wexecv``，它把 argv
逐个用空格拼成命令行、**不加引号**。默认安装路径 ``C:\\Program Files\\Python3xx
\\python.exe`` 含空格，命令行被拆成 ``C:\\Program`` + ``Files\\Python3xx\\
python.exe``，新进程把后者当脚本去打开，于是报
``C:\\Program: can't open file '...\\Files\\Python3xx\\python.exe'``，原进程已经
被替换掉、新进程又立刻退出——表现为「重启后框架没了」，且没有任何框架日志。

对策：Windows 优先用 8.3 短路径（不含空格）做原地 exec，语义与 POSIX 一致；
卷上关了短名时退回「自行拼好带引号的命令行 → 起子进程 → 当前进程退出」。
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys

logger = logging.getLogger(__name__)


def _windows_short_path(path: str) -> str | None:
    """取 8.3 短路径；卷未启用短名或调用失败时返回 None。"""
    try:
        import ctypes
        from ctypes import wintypes

        get_short = ctypes.windll.kernel32.GetShortPathNameW
        get_short.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
        get_short.restype = wintypes.DWORD
        need = get_short(path, None, 0)
        if not need:
            return None
        buf = ctypes.create_unicode_buffer(need)
        if not get_short(path, buf, need):
            return None
        short = buf.value
        return short if short and ' ' not in short else None
    except Exception:
        return None


def build_restart_argv(entry: str, extra: list[str] | None = None) -> list[str]:
    """构造重启命令行：当前解释器 + 入口脚本 + 透传参数。"""
    return [sys.executable, os.path.abspath(entry), *(extra if extra is not None else sys.argv[1:])]


def _needs_quote(arg: str) -> bool:
    """含空格/引号的参数在 Windows 裸拼命令行时会被拆开，必须走带引号那条路。"""
    return ' ' in arg or '"' in arg


def reexec(argv: list[str]) -> None:
    """用 ``argv`` 重启当前进程（不返回）。

    POSIX：``os.execv`` 原地替换，PID 不变。
    Windows：解释器路径含空格时不能直接用 ``os.execv``（见模块说明）。
    """
    if not argv:
        raise ValueError('reexec 需要至少一个 argv 元素')

    if os.name != 'nt':
        os.execv(argv[0], argv)
        return

    exe = argv[0]
    if ' ' not in exe and not any(_needs_quote(a) for a in argv[1:]):
        os.execv(exe, argv)
        return

    short = _windows_short_path(exe)
    if short and not any(_needs_quote(a) for a in argv[1:]):
        short_argv = [short, *argv[1:]]
        logger.debug('[restart] 用短路径原地重启: %s', short)
        os.execv(short, short_argv)
        return

    # 短名不可用：交给 CreateProcess，命令行由 list2cmdline 正确加引号。
    cmdline = subprocess.list2cmdline(argv)
    logger.info('[restart] 以子进程方式重启（当前进程即将退出）')
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception as exc:
        logger.debug('[restart] 刷新输出失败（不影响重启）: %s', exc)
    subprocess.Popen(cmdline, close_fds=True)
    os._exit(0)
