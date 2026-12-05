"""HTTP 事件注入适配器（兼容壳）。

实现已迁至 `adapt/httpinject/`。本文件保留插件加载契约（加载器按
core_plugins/<name>/main.py 做 AST 扫描读 __plugin_meta__），并把旧路径
指向实现模块本身（sys.modules 别名），保证 monkeypatch/属性赋值落在同一份状态。
新增能力请改 adapt/httpinject/main.py，本文件不要加逻辑。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

__plugin_meta__ = __plugin_meta__ = {
    "name": "http_inject",
    "version": "1.0.0",
    "author": "ZCBOT",
    "desc": "HTTP 事件注入接入端：外部 POST 注入消息/事件",
    "priority": 10,
    "official": True,
    "process": "core",
}

from adapt.httpinject import main as _impl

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
