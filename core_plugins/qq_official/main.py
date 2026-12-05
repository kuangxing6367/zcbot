"""QQ 官方机器人适配器（兼容壳）。

实现已迁至 `adapt/qqofficial/`。本文件保留插件加载契约（加载器按
core_plugins/<name>/main.py 做 AST 扫描读 __plugin_meta__），并把旧路径
指向实现模块本身（sys.modules 别名），保证 monkeypatch/属性赋值落在同一份状态。
新增能力请改 adapt/qqofficial/main.py，本文件不要加逻辑。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

__plugin_meta__ = __plugin_meta__ = {
    "name": "qq_official",
    "version": "1.1.0",
    "author": "ZCBOT",
    "desc": "QQ 官方机器人接入端：WSS 网关 + OpenAPI 收发",
    "priority": 5,
    "official": True,
    "process": "core",
}

from adapt.qqofficial import main as _impl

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
