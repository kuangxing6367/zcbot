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
import asyncio
import importlib.util
import inspect
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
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
    """从一次登记调用里取出 handler。

    ``ctx.command(pattern, handler)`` 的 handler 是**第二个**位置参数（真机签名见
    ``ctx/events.command``），只看 ``args[0]`` 会把最常用的写法判成「没登记 handler」。
    所以按位置顺序找第一个可调用对象；关键字形态（``handler=`` / ``executor=``）优先。
    """
    handler = kwargs.get('handler', kwargs.get('executor'))
    if handler is None:
        for candidate in args:
            if callable(candidate):
                handler = candidate
                break
    return handler if callable(handler) else None


class SandboxAttributeError(AttributeError):
    """自检沙箱里访问了它没模拟的私有属性（``ctx._xxx``）。

    单独一种类型，是为了和插件自身的 ``AttributeError`` 区分开：前者只说明
    「自检环境没有这个内部接口」，属于自检能力边界；后者才是插件真写错了。
    """


class SandboxBlocked(RuntimeError):
    """自检沙箱拦下了一个会真发生副作用的动作（起子进程等）。

    与 ``SandboxAttributeError`` 同样是自检能力边界：插件在真机这么做大概率是
    合理的，只是不能在检查进程里真做。调用方按 warning 处理，不计入 errors。
    """


class _Stub:
    """万能占位对象：任意属性、调用、下标都返回自身，转字符串/路径为空串。

    只在自检沙箱里用。目的是让插件 ``register()`` 里「顺手取一下框架内部对象」
    这类代码不炸——真跑这些代码需要完整框架，自检给不了，能安全跳过就够了。
    """

    __slots__ = ('_path',)

    def __init__(self, path='stub'):
        object.__setattr__(self, '_path', path)

    def __getattr__(self, item):
        if item.startswith('__') and item.endswith('__'):
            raise AttributeError(item)
        return _Stub(f'{self._path}.{item}')

    def __call__(self, *args, **kwargs):
        return _Stub(f'{self._path}()')

    def __getitem__(self, key):
        return _Stub(f'{self._path}[]')

    def __iter__(self):
        return iter(())

    def __len__(self):
        return 0

    def __bool__(self):
        return False

    def __str__(self):
        return ''

    def __fspath__(self):
        return ''

    def get(self, key, default=None):
        return default

    def __repr__(self):
        return f'<sandbox {self._path}>'


class _StubServices(dict):
    """``framework.services`` 的替身：读返回 None，登记是空操作。"""

    def get(self, key, default=None):
        return default

    def register(self, name, obj=None, *args, **kwargs):
        self[name] = obj
        return obj

    def __getattr__(self, item):
        if item.startswith('__'):
            raise AttributeError(item)
        return _Stub(f'services.{item}')


class _StubPluginLoader:
    """``framework.plugin_loader`` 的替身：只提供插件常用的目录属性与方法。

    目录全部落在验证用的临时目录里——插件的 ``register()`` 会顺手建目录、扫目录，
    让它扫真仓库会把「自检」变成「读过别人的插件」。
    """

    def __init__(self, base_dir):
        self.plugins_dir = os.path.join(base_dir, 'plugins')
        self.plugins_dat_dir = os.path.join(base_dir, 'plugins_dat')
        for path in (self.plugins_dir, self.plugins_dat_dir):
            try:
                os.makedirs(path, exist_ok=True)
            except OSError:
                pass

    def _plugin_dat_dir(self, plugin_name):
        return os.path.join(self.plugins_dat_dir, str(plugin_name))

    def _plugin_code_dir(self, plugin_name):
        return os.path.join(self.plugins_dir, str(plugin_name))

    def ensure_plugins_dat_dir(self, plugin_name):
        path = self._plugin_dat_dir(plugin_name)
        try:
            os.makedirs(path, exist_ok=True)
        except OSError:
            pass
        return path

    def __getattr__(self, item):
        if item.startswith('__'):
            raise AttributeError(item)
        return _Stub(f'plugin_loader.{item}')


class _StubFramework:
    """``ctx._framework`` 的替身。

    ``config`` 用磁盘上真实的 config.yaml（读不到就给空 dict）：插件 register 里
    常按 ``enabled`` 早退，配置真实才能得到与真机一致的分支。数据目录指向验证用
    临时目录，绝不写仓库。
    """

    def __init__(self, base_dir):
        self.config = _load_config_for_sandbox()
        self.services = _StubServices()
        self.plugin_loader = _StubPluginLoader(base_dir)
        self.base_dir = base_dir

    def __getattr__(self, item):
        if item.startswith('__'):
            raise AttributeError(item)
        return _Stub(f'framework.{item}')


def _load_config_for_sandbox():
    """读磁盘上的 config.yaml；任何异常都退回空配置（自检不该因配置挂掉）。"""
    try:
        from framework.paths import resolve_config_path
        path = resolve_config_path()
        if path and os.path.isfile(path):
            with open(path, encoding='utf-8') as f:
                data = yaml.safe_load(f) or {}
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _call_in_loop(func, *args):
    """在真实事件循环里执行同步函数。

    插件 ``register()`` 常做 ``asyncio.get_running_loop()`` / ``create_task``：真机
    加载器就是在运行中的事件循环里调它的，自检若裸调用就会得到
    ``RuntimeError: no running event loop``，把正常插件判成不可用。
    这里临时开一个循环执行完即关，挂上去的任务一并取消。
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        return func(*args)

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    async def _runner():
        return func(*args)

    try:
        return loop.run_until_complete(_runner())
    finally:
        try:
            pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception:
            pass
        finally:
            asyncio.set_event_loop(None)
            loop.close()


class RecordingCtx:
    """只记录、不执行任何注册动作的 ctx。

    唯一的录制型实现：``tests/plugin_test/conftest.py`` 的 ``rec_ctx`` 直接复用它。
    用 ``__getattr__`` 兜底而不是逐个写死 ``command / on / hook / task / api ...``：
    ctx 以后新增登记方法，夹具与 harness 都不用跟着改。

    ``calls`` 元素为 ``(method, args, kwargs)``，按调用顺序排列。
    """

    def __init__(self, name='plugin_test', sandbox_dir=None):
        self.name = name
        self.calls = []
        self._data_dir = None
        self._sandbox_dir = sandbox_dir
        self._framework_stub = None

    def __getattr__(self, item):
        # 下划线开头一律当作真属性缺失：避免 pytest / copy / pickle 探测时被吞掉。
        # 但 _framework 必须给：官方插件在 register 里大量取 ctx._framework.config /
        # services，缺了它自检会把 21 个官方插件全判成「不可用」（实际能正常加载）。
        if item == '_framework':
            if self.__dict__.get('_framework_stub') is None:
                self.__dict__['_framework_stub'] = _StubFramework(
                    self._sandbox_dir or os.getcwd())
            return self.__dict__['_framework_stub']
        if item.startswith('_'):
            raise SandboxAttributeError(item)

        def record(*args, **kwargs):
            self.calls.append((item, args, kwargs))

        return record

    def get_data_dir(self):
        """插件数据目录。

        自检给临时目录（``register()`` 里落文件、建库的插件不会炸，也不会写进仓库）；
        没配沙箱目录时返回 None，与旧行为一致。
        """
        if self._data_dir:
            return self._data_dir
        if not self._sandbox_dir:
            return None
        safe = ''.join(c if (c.isalnum() or c in '._-') else '_' for c in str(self.name))
        target = os.path.join(self._sandbox_dir, 'plugin_data', safe or 'plugin')
        os.makedirs(target, exist_ok=True)
        self._data_dir = target
        return target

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
        """按文件路径执行模块；``as_package`` 时模拟真实加载器的合成包。

        合成包必须让 ``spec.submodule_search_locations`` 指向插件目录：只手工塞
        ``__package__`` / ``__path__`` 而 spec 不带搜索路径时，解释器会判定
        ``__package__ != __spec__.parent`` 并在每次相对导入时发 DeprecationWarning。
        """
        parent = os.path.dirname(os.path.abspath(path))
        if parent not in sys.path:
            sys.path.insert(0, parent)
        return _exec_module_from_file(path, module_name,
                                      package_dir=parent if as_package else None)


def _exec_module_from_file(path, module_name, module=None, package_dir=None):
    """先把模块登记进 sys.modules 再执行（装饰器才拿得到正确的 ``__module__``）。"""
    spec = importlib.util.spec_from_file_location(
        module_name, path,
        submodule_search_locations=[package_dir] if package_dir else None)
    if spec is None or spec.loader is None:
        raise ImportError(f'无法加载模块: {path}')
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
    """加载与登记期的定向 monkeypatch：识别会导致真实副作用的动作。

    只拦截调用来源确实在被加载插件（模块名以 ``prefix`` 开头）的动作，并跳过真实
    副作用（不真的关库、不真的起线程、不真的占端口、不真的换进程）；其它来源一律
    转发原实现。``scope`` 退出时统一还原。

    ``register()`` 也是插件代码，真机上它就是启动流程的一部分：自检若是裸跑，
    插件在登记期做的释放文件、重启框架都会真的发生——那自检就成了「跑一遍插件」，
    而不是「检查插件」。因此进程级操作同样拦在这里。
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
                warnings.append(f'加载/登记期调用了数据库 {kind}()')
                return None
            return original(self, *args, **kwargs)

        scope.patch(Database, kind, patched)

    patch_db('close')
    patch_db('shutdown')

    original_start = threading.Thread.start

    def patched_start(self, *args, **kwargs):
        if from_plugin():
            if not self.daemon:
                warnings.append('加载/登记期启动了非守护线程: {}'.format(getattr(self, 'name', '')))
            return None
        return original_start(self, *args, **kwargs)

    scope.patch(threading.Thread, 'start', patched_start)

    original_bind = socket.socket.bind

    def patched_bind(self, *args, **kwargs):
        if from_plugin():
            warnings.append(f'加载/登记期绑定了 socket 端口: {args[:1]!r}')
            return None
        return original_bind(self, *args, **kwargs)

    scope.patch(socket.socket, 'bind', patched_bind)

    # 进程级动作：自检绝不能让插件把检查进程换掉、杀掉或另起一个框架。
    def patch_os(name, label):
        original = getattr(os, name)

        def patched(*args, **kwargs):
            if from_plugin():
                warnings.append(f'加载/登记期尝试{label}')
                return None
            return original(*args, **kwargs)

        scope.patch(os, name, patched)

    for _name, _label in (('execv', '替换当前进程 (os.execv)'),
                          ('execve', '替换当前进程 (os.execve)'),
                          ('execl', '替换当前进程 (os.execl)'),
                          ('_exit', '直接退出进程 (os._exit)'),
                          ('abort', '直接终止进程 (os.abort)'),
                          ('system', '执行 shell 命令 (os.system)'),
                          ('chdir', '切换工作目录 (os.chdir)'),
                          ('remove', '删除文件 (os.remove)'),
                          ('unlink', '删除文件 (os.unlink)'),
                          ('rmdir', '删除目录 (os.rmdir)')):
        if hasattr(os, _name):
            patch_os(_name, _label)

    original_popen = subprocess.Popen.__init__

    def patched_popen(self, args, *rest, **kwargs):
        if from_plugin():
            warnings.append(f'加载/登记期启动了子进程: {args!r}'[:160])
            raise SandboxBlocked('自检环境不允许插件在加载/登记期启动子进程')
        return original_popen(self, args, *rest, **kwargs)

    scope.patch(subprocess.Popen, '__init__', patched_popen)


class PluginHarness:
    """在隔离环境里加载一个插件并记录它登记到 ctx 的内容。

    用法::

        with PluginHarness(plugin_dir, name='my_plugin') as h:
            h.commands()      # [(pattern, handler), ...]
            h.handlers('on')  # 该方法的 handler 列表
            h.errors          # 加载 / 登记失败原因
            h.warnings        # 加载/登记期的危险动作
    """

    def __init__(self, plugin_dir, *, name=None):
        self.plugin_dir = os.fspath(plugin_dir)
        self.name = name or os.path.basename(os.path.normpath(self.plugin_dir))
        self.module_name = 'plugin_' + self.name
        self._sandbox_dir = None
        self._ctx = RecordingCtx(self.name)
        self.calls = self._ctx.calls
        self.errors = []
        self.warnings = []
        self.sandbox_limited = False
        self.schema_violations = []
        self._scope = _LoadScope(self.module_name)
        self._entered = False
        self._module = None

    def __enter__(self):
        if self._entered:
            return self
        self._entered = True
        self._sandbox_dir = tempfile.mkdtemp(prefix=f'zcbot-check-{self.name}-')
        self._ctx._sandbox_dir = self._sandbox_dir
        self._scope.__enter__()
        _install_guards(self._scope, self.module_name, self.warnings)
        self._check_manifest()
        self._load()
        return self

    def __exit__(self, *exc):
        self._entered = False
        self._scope.__exit__(*exc)
        if self._sandbox_dir:
            shutil.rmtree(self._sandbox_dir, ignore_errors=True)
            self._sandbox_dir = None

    def _check_manifest(self):
        """先校验 plugin.yaml：违规进 errors；没有清单时只记 warning。"""
        if not os.path.isdir(self.plugin_dir):
            return
        yaml_path = os.path.join(self.plugin_dir, 'plugin.yaml')
        if not os.path.isfile(yaml_path):
            self.warnings.append('缺少 plugin.yaml（老插件兼容，跳过清单校验）')
            return
        try:
            with open(yaml_path, encoding='utf-8') as f:
                data = yaml.safe_load(f) or {}
        except Exception as exc:
            detail = f'plugin.yaml 解析失败: {type(exc).__name__}: {exc}'
            self.schema_violations.append(detail)
            self.errors.append(detail)
            return
        try:
            violations = validate_plugin_yaml(data)
        except Exception as exc:
            detail = f'plugin.yaml 校验器失败: {type(exc).__name__}: {exc}'
            self.schema_violations.append(detail)
            self.errors.append(detail)
            return
        self.schema_violations.extend(violations)
        self.errors.extend(violations)

    def _load(self):
        main_path = os.path.join(self.plugin_dir, 'main.py')
        if not os.path.isdir(self.plugin_dir):
            self.errors.append(f'插件目录不存在: {self.plugin_dir}')
            return
        if not os.path.isfile(main_path):
            self.errors.append(f'不是插件目录（缺少 main.py）: {self.plugin_dir}')
            return
        try:
            module = self._scope.load(main_path, self.module_name, as_package=True)
        except BaseException as exc:
            self.errors.append(f'导入失败: {type(exc).__name__}: {exc}')
            return
        self._module = module

        register = getattr(module, 'register', None)
        if callable(register):
            try:
                _call_in_loop(register, self._ctx)
            except SandboxAttributeError as exc:
                # 自检环境没模拟的框架私有接口：这是自检的能力边界，不是插件的错。
                self.sandbox_limited = True
                self.warnings.append(
                    f'register(ctx) 访问了自检未模拟的内部接口 ctx.{exc}，'
                    '该分支未执行（真机有真实框架对象，不影响插件可用）')
            except SandboxBlocked as exc:
                self.sandbox_limited = True
                self.warnings.append(
                    f'register(ctx) 中的动作被自检拦下：{exc}；'
                    '该分支未执行，真机行为不受影响')
            except BaseException as exc:
                self.errors.append(f'register(ctx) 失败: {type(exc).__name__}: {exc}')
        # 装饰器-only 插件没有 register，靠 flush 落账；没有任何登记也是合法插件，
        # 不记 error —— 自检关心的是「能不能加载」，而不是「有没有注册内容」。
        try:
            plugin_api.flush(self.module_name, self._ctx)
        except BaseException as exc:
            self.errors.append(f'装饰器登记失败: {type(exc).__name__}: {exc}')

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
            raise LookupError(f'没有登记 {method!r} 的 handler')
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
    sandbox_limited: bool = False

    def to_dict(self) -> dict:
        return {
            'ok': self.ok,
            'name': self.name,
            'path': self.path,
            'handlers': self.handlers,
            'errors': self.errors,
            'warnings': self.warnings,
            'schema_violations': self.schema_violations,
            'sandbox_limited': self.sandbox_limited,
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
            sandbox_limited=harness.sandbox_limited,
        )
