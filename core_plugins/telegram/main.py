"""Telegram适配器（兼容壳）。

实现已迁至 `adapt/telegram/`。本文件保留插件加载契约（加载器按
core_plugins/<name>/main.py 做 AST 扫描读 __plugin_meta__），并把旧路径
指向实现模块本身（sys.modules 别名），保证 monkeypatch/属性赋值落在同一份状态。
新增能力请改 adapt/telegram/main.py，本文件不要加逻辑。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

__plugin_meta__ = __plugin_meta__ = {
    "name": "telegram",
    "version": "1.0.0",
    "author": "ZCBOT",
    "desc": "Telegram 接入端：getUpdates 长轮询 + sendMessage/sendPhoto",
    "priority": 6,
    "official": True,
    "process": "core",
}

from adapt.telegram import main as _impl

sys.modules[__name__] = _impl


def register(ctx):
    return _impl.register(ctx)


def unregister():
    fn = getattr(_impl, 'unregister', None)
    if callable(fn):
        return fn()
    return None


def __getattr__(name):
    return getattr(_impl, name)


def __dir__():
    return sorted(set(globals()) | set(dir(_impl)))
