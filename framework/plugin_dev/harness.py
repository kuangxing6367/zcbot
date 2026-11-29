"""插件自检 harness（公开 API，不依赖 pytest / conftest / 仓库内相对路径）。

写插件的人（包括 AI）在仓库外也能直接使用::

    from framework.plugin_dev.harness import PluginHarness, check_plugin

    with PluginHarness('/path/to/plugin') as h:
        print(h.commands(), h.handlers(), h.errors)
    print(check_plugin('/path/to/plugin').to_dict())

加载语义与真实 ``PluginLoader`` 对齐：``main.py`` 作为合成包 ``plugin_<name>``
执行（设置 ``__package__`` / ``__path__``，支持相对导入），插件目录临时加入
``sys.path``（支持平级子模块的绝对导入）；同时支持 ``def register(ctx)`` 直写
与模块级装饰器（``@command`` / ``@on`` / ...）两种登记写法。

``__exit__`` 还原 ``sys.modules`` / ``sys.path`` / 装饰器待登记表 / 本模块安装的
定向 monkeypatch，连续多次使用互不污染。加载期异常记入 ``errors``，不冒到调用方。
有 ``plugin.yaml`` 时先按 ``plugin.schema.json`` 校验清单，违规进 ``errors`` 与
``schema_violations``；没有清单则只记 warning，兼容老插件。
"""
import importlib.util
import inspect
import os
import socket
import sys
import threading
import types
from dataclasses import dataclass, field

import yaml

from framework import plugin as plugin_api
from framework.database.db import Database
from framework.plugin_dev.schema_check import validate_plugin_yaml

__all__ = [
    'CheckResult',
    'PluginHarness',
    'RecordingCtx',
    'check_plugin',
    'load_module_from_path',
]


def _handler_of(args, kwargs):
    """从一次登记调用里取出 handler：装饰器走关键字，直写多走位置参数。"""
    handler = kwargs.get('handler', kwargs.get('executor'))
    if handler is None and args:
        handler = args[0]
    return handler if callable(handler) else None


class RecordingCtx:
    """只记录、不执行任何注册动作的 ctx。

    唯一的录制型实现：``tests/plugin_test/conftest.py`` 的 ``rec_ctx`` 直接复用它。
    用 ``__getattr__`` 兜底而不是逐个写死 ``command / on / hook / task / api ...``：
    ctx 以后新增登记方法，夹具与 harness 都不用跟着改。

    ``calls`` 元素为 ``(method, args, kwargs)``，按调用顺序排列。
    """

    def __init__(self, name='plugin_test'):
        self.name = name
        self.calls = []

    def __getattr__(self, item):
        # 下划线开头一律当作真属性缺失：避免 pytest / copy / pickle 探测时被吞掉
        if item.startswith('_'):
            raise AttributeError(item)

        def record(*args, **kwargs):
            self.calls.append((item, args, kwargs))

        return record

    def of(self, method):
        """取某个登记方法的全部调用：``[(args, kwargs), ...]``。"""
        return [(args, kwargs) for name, args, kwargs in self.calls if name == method]

    def handlers(self, method=None):
        """取已登记的处理函数（保持登记顺序）；``method=None`` 取全部。"""
        out = []
        for name, args, kwargs in self.calls:
            if method is not None and name != method:
                continue
            handler = _handler_of(args, kwargs)
            if handler is not None:
                out.append(handler)
        return out

    def methods(self):
        """调用过的登记方法名（保序，可能重复）。"""
        return [name for name, _, _ in self.calls]


class _LoadScope:
    """一次加载的隔离边界：记录加载前状态，退出时逐项还原。"""

    def __init__(self, module_name):
        self.module_name = module_name
        self._modules = {}
        self._path = None
        self._pending = None
        self._patches = []
        self._entered = False

    def __enter__(self):
        # 全量快照：插件可能用短名导入平级子模块（import helper），那些名字不带
        # plugin_<name> 前缀，只按前缀清会漏。退出时按快照整体还原。
        self._modules = dict(sys.modules)
        self._path = list(sys.path)
        with plugin_api._PENDING_LOCK:
            self._pending = {k: list(v) for k, v in plugin_api._PENDING.items()}
        self._entered = True
        return self

    def __exit__(self, *exc):
        if not self._entered:
            return
        for obj, attr, original in reversed(self._patches):
            setattr(obj, attr, original)
        self._patches.clear()
        for key in [k for k in sys.modules if k not in self._modules]:
            sys.modules.pop(key, None)
        sys.modules.update(self._modules)
        sys.path[:] = self._path
        with plugin_api._PENDING_LOCK:
            plugin_api._PENDING.clear()
            plugin_api._PENDING.update(self._pending)
        self._entered = False

    def patch(self, obj, attr, replacement):
        self._patches.append((obj, attr, getattr(obj, attr)))
        setattr(obj, attr, replacement)

    def load(self, path, module_name, *, as_package=False):
        """按文件路径执行模块；``as_package`` 时模拟真实加载器的合成包。"""
        parent = os.path.dirname(os.path.abspath(path))
        if parent not in sys.path:
            sys.path.insert(0, parent)
        if as_package:
            module = types.ModuleType(module_name)
            module.__name__ = module_name
            module.__package__ = module_name
            module.__path__ = [parent]
            module.__file__ = path
            return _exec_module_from_file(path, module_name, module)
        return _exec_module_from_file(path, module_name)


def _exec_module_from_file(path, module_name, module=None):
    """先把模块登记进 sys.modules 再执行（装饰器才拿得到正确的 ``__module__``）。"""
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError('无法加载模块: %s' % path)
    if module is None:
        module = importlib.util.module_from_spec(spec)
    else:
        module.__spec__ = spec
        module.__loader__ = spec.loader
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def load_module_from_path(path, module_name):
    """加载一个顶层 ``.py`` 模块（供测试夹具复用），不改动 ``sys.path``。

    调用方负责在结束时清掉 ``sys.modules[module_name]`` 与装饰器待登记项；
    ``PluginHarness`` 自身走 ``_LoadScope`` 自动清理。
    """
    return _exec_module_from_file(path, module_name)


def _install_guards(scope, prefix, warnings):
    """加载期定向 monkeypatch：识别关闭数据库 / 非守护线程 / 端口绑定。

    只拦截调用来源确实在被加载插件（模块名以 ``prefix`` 开头）的动作，并跳过真实
    副作用（不真的关库、不真的起线程、不真的占端口）；其它来源一律转发原实现。
    ``scope`` 退出时统一还原。
    """

    def from_plugin():
        frame = inspect.currentframe()
        try:
            while frame is not None:
                if str(frame.f_globals.get('__name__', '')).startswith(prefix):
                    return True
                frame = frame.f_back
        finally:
            del frame
        return False

    def patch_db(kind):
        original = getattr(Database, kind)

        def patched(self, *args, **kwargs):
            if from_plugin():
                warnings.append('import 期调用了数据库 %s()' % kind)
                return None
            return original(self, *args, **kwargs)

        scope.patch(Database, kind, patched)

    patch_db('close')
    patch_db('shutdown')

    original_start = threading.Thread.start

    def patched_start(self, *args, **kwargs):
        if from_plugin():
            if not self.daemon:
                warnings.append('import 期启动了非守护线程: %s' % getattr(self, 'name', ''))
            return None
        return original_start(self, *args, **kwargs)

    scope.patch(threading.Thread, 'start', patched_start)

    original_bind = socket.socket.bind

    def patched_bind(self, *args, **kwargs):
        if from_plugin():
            warnings.append('import 期绑定了 socket 端口: %r' % (args[:1],))
            return None
        return original_bind(self, *args, **kwargs)

    scope.patch(socket.socket, 'bind', patched_bind)


class PluginHarness:
    """在隔离环境里加载一个插件并记录它登记到 ctx 的内容。

    用法::

        with PluginHarness(plugin_dir, name='my_plugin') as h:
            h.commands()      # [(pattern, handler), ...]
            h.handlers('on')  # 该方法的 handler 列表
            h.errors          # 加载 / 登记失败原因
            h.warnings        # import 期危险动作
    """

    def __init__(self, plugin_dir, *, name=None):
        self.plugin_dir = os.fspath(plugin_dir)
        self.name = name or os.path.basename(os.path.normpath(self.plugin_dir))
        self.module_name = 'plugin_' + self.name
        self._ctx = RecordingCtx(self.name)
        self.calls = self._ctx.calls
        self.errors = []
        self.warnings = []
        self.schema_violations = []
        self._scope = _LoadScope(self.module_name)
        self._entered = False
        self._module = None

    def __enter__(self):
        if self._entered:
            return self
        self._entered = True
        self._scope.__enter__()
        _install_guards(self._scope, self.module_name, self.warnings)
        self._check_manifest()
        self._load()
        return self

    def __exit__(self, *exc):
        self._entered = False
        self._scope.__exit__(*exc)

    def _check_manifest(self):
        """先校验 plugin.yaml：违规进 errors；没有清单时只记 warning。"""
        if not os.path.isdir(self.plugin_dir):
            return
        yaml_path = os.path.join(self.plugin_dir, 'plugin.yaml')
        if not os.path.isfile(yaml_path):
            self.warnings.append('缺少 plugin.yaml（老插件兼容，跳过清单校验）')
            return
        try:
            with open(yaml_path, 'r', encoding='utf-8') as f:
                data = yaml.safe_load(f) or {}
        except Exception as exc:
            detail = 'plugin.yaml 解析失败: %s: %s' % (type(exc).__name__, exc)
            self.schema_violations.append(detail)
            self.errors.append(detail)
            return
        try:
            violations = validate_plugin_yaml(data)
        except Exception as exc:
            detail = 'plugin.yaml 校验器失败: %s: %s' % (type(exc).__name__, exc)
            self.schema_violations.append(detail)
            self.errors.append(detail)
            return
        self.schema_violations.extend(violations)
        self.errors.extend(violations)

    def _load(self):
        main_path = os.path.join(self.plugin_dir, 'main.py')
        if not os.path.isdir(self.plugin_dir):
            self.errors.append('插件目录不存在: %s' % self.plugin_dir)
            return
        if not os.path.isfile(main_path):
            self.errors.append('不是插件目录（缺少 main.py）: %s' % self.plugin_dir)
            return
        try:
            module = self._scope.load(main_path, self.module_name, as_package=True)
        except BaseException as exc:
            self.errors.append('导入失败: %s: %s' % (type(exc).__name__, exc))
            return
        self._module = module

        register = getattr(module, 'register', None)
        if callable(register):
            try:
                register(self._ctx)
            except BaseException as exc:
                self.errors.append('register(ctx) 失败: %s: %s' % (type(exc).__name__, exc))
        # 装饰器-only 插件没有 register，靠 flush 落账；没有任何登记也是合法插件，
        # 不记 error —— 自检关心的是「能不能加载」，而不是「有没有注册内容」。
        try:
            plugin_api.flush(self.module_name, self._ctx)
        except BaseException as exc:
            self.errors.append('装饰器登记失败: %s: %s' % (type(exc).__name__, exc))

    def handlers(self, method=None):
        """返回已登记 handler 的可调用对象列表；``method=None`` 取全部。"""
        return self._ctx.handlers(method)

    def commands(self):
        """返回命令登记项：``[(pattern, handler), ...]``，按登记顺序。"""
        out = []
        for name, args, kwargs in self.calls:
            if name != 'command':
                continue
            pattern = args[0] if args else kwargs.get('pattern')
            out.append((pattern, _handler_of(args, kwargs)))
        return out

    def call(self, method, *args, **kwargs):
        """直接调用某个已登记 handler（取该方法登记的第一个）。"""
        handlers = self.handlers(method)
        if not handlers:
            raise LookupError('没有登记 %r 的 handler' % method)
        return handlers[0](*args, **kwargs)


@dataclass
class CheckResult:
    """``check_plugin`` 的机器可读结果。"""

    ok: bool
    name: str
    path: str
    handlers: dict[str, list[str]]
    errors: list[str]
    warnings: list[str]
    schema_violations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            'ok': self.ok,
            'name': self.name,
            'path': self.path,
            'handlers': self.handlers,
            'errors': self.errors,
            'warnings': self.warnings,
            'schema_violations': self.schema_violations,
        }


def check_plugin(plugin_dir) -> CheckResult:
    """自检一个插件目录，返回可序列化结果（不抛异常、不写 stdout）。"""
    with PluginHarness(plugin_dir) as harness:
        handlers = {}
        for method, args, kwargs in harness.calls:
            handler = _handler_of(args, kwargs)
            if handler is None:
                continue
            name = getattr(handler, '__name__', type(handler).__name__)
            bucket = handlers.setdefault(method, [])
            if name not in bucket:
                bucket.append(name)
        return CheckResult(
            ok=not harness.errors,
            name=harness.name,
            path=os.path.abspath(harness.plugin_dir),
            handlers=handlers,
            errors=list(harness.errors),
            warnings=list(harness.warnings),
            schema_violations=list(harness.schema_violations),
        )
