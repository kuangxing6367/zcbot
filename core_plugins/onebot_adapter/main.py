"""OneBot 11 适配器（兼容壳）。

实现已迁至 `adapt/onebot11/`。本文件做三件事：

  1. 保留插件加载契约 —— 加载器按 `core_plugins/<name>/main.py` 发现插件，并对
     文件做 AST 静态扫描读 `__plugin_meta__`（`process: core` 决定哪个进程加载它），
     所以这里必须留一份可静态解析的字面量；
  2. 把旧路径**指向实现模块本身**（`sys.modules[__name__] = _impl`）——
     只做属性转发是不够的：测试与运维脚本会直接赋值模块属性
     （如 `ob._adapter_instances = []`），赋值会落在壳模块上并永久遮蔽
     `__getattr__`，导致状态读写的不是同一份；
  3. 兜底保留 `register` / `__getattr__`，万一有调用方持有壳模块对象
     （自行 module_from_spec + exec_module 的加载方式）也仍然可用。

新增能力请改 `adapt/onebot11/main.py`，本文件不要加逻辑。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

# 与 adapt/onebot11/main.py 的元数据保持一致。加载器做 AST 静态解析，
# 必须是字面量，不能引用变量；改那边时记得同步这里。
__plugin_meta__ = {
    "name": "OneBot 11 适配器",
    "version": "1.0.0",
    "author": "ZCBOT",
    "desc": "OneBot 11 协议适配：WebSocket 连接 + API 调用",
    "priority": 0,
    "official": True,
    # 双进程归属：协议接入基础设施，只在「核心进程」与单进程加载，宿主进程排除
    "process": "core",
}

from adapt.onebot11 import main as _impl

# 旧路径 → 实现模块（同一份全局状态，monkeypatch/赋值都对得上）
sys.modules[__name__] = _impl


def register(ctx):
    """兜底：若调用方持有的是壳模块对象，注册仍转发到实现。"""
    return _impl.register(ctx)


def __getattr__(name):
    return getattr(_impl, name)


def __dir__():
    return sorted(set(globals()) | set(dir(_impl)))
