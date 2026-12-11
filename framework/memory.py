"""进程内存归还辅助（best-effort）。

为什么需要它：
CPython 默认用 pymalloc 管理小对象（<512B），pymalloc 向系统要来的 arena 一旦分配就
不再主动还给 OS——这是解释器固有限制，Python 层无法彻底清零。因此经历大峰值后
（例如解闸 50w 把 RSS 顶到 1.7GB），即使对象已全部释放、队列已排空，RSS 也会长期
残留一个地板（实测约 290MB）。本模块做的是能压多少压多少：

- Linux  ：malloc_trim(0) 回收 glibc 堆顶已 free 的空闲块（对大对象区有效）；
- Windows：SetProcessWorkingSetSize(-1,-1) 建议内核回收可分页的工作集页；
- 另     ：PYTHONMALLOC=malloc 可让 Python 放弃 pymalloc、直用系统分配器，
           使 malloc_trim 能覆盖全部内存（小对象分配略慢，按需在部署时启用）。
"""
import gc
import logging
import os
import sys
import threading

logger = logging.getLogger('zcbot')

_lock = threading.Lock()


def process_memory_snapshot(proc=None) -> tuple:
    """返回 (rss_mb, commit_mb)：工作集 RSS 与「真实占用的提交内存」。

    Windows 上 ``SetProcessWorkingSetSize(-1,-1)`` 会把工作集页换出，RSS 可以在
    一瞬间从 100MB 掉到 1MB，而私有提交字节（``memory_info().private``）纹丝不动
    ——对象根本没释放。只看 RSS 会让看门狗「清理一次就再也不判超限」，并且把
    工作集收缩误报成「节省 99MB」。故判定必须同时看 commit。

    Linux 的 psutil ``memory_info()`` 没有 private 字段（malloc_trim 是真归还），
    此时退化为 commit == rss，行为与旧版一致。
    """
    if proc is None:
        import psutil
        proc = psutil.Process()
    info = proc.memory_info()
    rss_mb = float(info.rss) / 1048576
    private = getattr(info, 'private', None)
    # 用 `is not None` 而非真值判断：某些环境（容器、受限权限、部分 psutil 版本）
    # 会返回 private=0，此时对象确实尚未提交任何私有页，应保持 0 而不是错误地
    # 退化成 rss —— 那会让看门狗把「工作集换出」误报成「内存已回收」。
    # private 不可解析（字段存在但类型异常）时同样退化，不让监控线程抛裸异常。
    if private is None:
        commit_mb = rss_mb
    else:
        try:
            commit_mb = float(private) / 1048576
        except (TypeError, ValueError):
            commit_mb = rss_mb
    return rss_mb, commit_mb


def trim_memory() -> bool:
    """尽力把已释放内存归还 OS，返回是否成功执行归还动作（不含"回收了多少"）。

    内部先做 gc.collect() 释放循环引用。低频调用（清空 / 峰值回落时），
    不要在热路径每批调用——gc.collect 与系统调用均有代价。
    """
    gc.collect()
    if sys.platform == 'linux':
        try:
            import ctypes
            libc = ctypes.CDLL('libc.so.6')
            libc.malloc_trim.restype = ctypes.c_int
            libc.malloc_trim.argtypes = [ctypes.c_size_t]
            libc.malloc_trim(0)
            return True
        except Exception as _exc:
            logger.debug('[trim_memory] 捕获异常后按降级路径继续: %s', _exc)
            return False
    if sys.platform == 'win32':
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            kernel32.SetProcessWorkingSetSize.argtypes = [
                ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t]
            kernel32.SetProcessWorkingSetSize.restype = ctypes.c_int
            h = kernel32.GetCurrentProcess()
            # -1, -1 交给系统决定最小/最大工作集（即尽力收缩到当前必需）
            kernel32.SetProcessWorkingSetSize(
                h, ctypes.c_size_t(-1), ctypes.c_size_t(-1))
            return True
        except Exception as _exc:
            logger.debug('[trim_memory] 捕获异常后按降级路径继续: %s', _exc)
            return False
    return False


_MALLOC_MODES = ('pymalloc', 'malloc', 'debug', 'mimalloc')


def malloc_mode() -> str:
    """返回当前 Python 内存分配器模式（用于启动提示）。

    取值来源优先级：``PYTHONMALLOC`` 环境变量 > 解释器自带查询接口 >
    CPython 默认值。``PYTHONMALLOC`` 是唯一能真正改变分配器的开关，显式设置时
    以它为准；未设置时 CPython 一律走 ``pymalloc``（除非用 ``--without-pymalloc``
    编译，属自编译特例，此时按解释器名保守回报）。

    旧实现调用 ``sys.getallocatorname()``：CPython 从未提供过该函数，取值恒为
    ``unknown``，等于这条启动提示从未生效。
    """
    env = (os.environ.get('PYTHONMALLOC') or '').strip().lower()
    if env:
        if env in _MALLOC_MODES:
            return env
        return f'PYTHONMALLOC={env}'
    getter = getattr(sys, 'getallocatorname', None)
    if callable(getter):
        try:
            return str(getter())
        except Exception as _exc:
            logger.debug('[malloc_mode] 原生接口不可用，按默认推断: %s', _exc)
    if sys.implementation.name == 'cpython':
        return 'pymalloc'
    return 'unknown'


def log_malloc_hint(logger):
    """启动期记录分配器模式与可选优化提示（best-effort，不改动任何行为）。"""
    try:
        mode = malloc_mode()
        if mode == 'pymalloc':
            logger.info(
                "[内存] 当前分配器=pymalloc（默认）。经历大峰值后 RSS 可能长期残留"
                "（pymalloc arena 不还 OS）。若部署机追求更低内存地板，可用环境变量 "
                "PYTHONMALLOC=malloc 启动（小对象分配略慢，但能让 malloc_trim 覆盖全部"
                "内存，配合内存看门狗更有效）。"
            )
        else:
            logger.info(
                f"[内存] 当前分配器={mode}。内存看门狗将在峰值回落后主动归还空闲内存。"
            )
    except Exception as _exc:
        logger.debug('[log_malloc_hint] 捕获异常后按降级路径继续: %s', _exc)
