"""PluginLoader 插件加载/卸载生命周期（自 loader.py 剥离的 mixin）

load_plugin / unload_plugin / 合成包子模块预载 / 字节码清理 / venv path / 文件拆分。
依赖 PluginLoader.__init__ 与 deps/config/runtime mixin 能力。
"""
import gc
import importlib.machinery
import importlib.util
import logging
import os
import shutil
import sys
import threading
import types

from framework import i18n
from framework.blackbox import record as _bb_record
from framework.deps import classify_load_error, pip_install_all
from framework.loader.source_scan import scan_mode, scan_plugin

logger = logging.getLogger('zcbot')

# 卸载钩子限时（秒）：插件 on_unload / unregister 里可能有无超时阻塞调用
# （socket.recv / thread.join / Event.wait），同步执行会永久卡住心跳线程。
_UNLOAD_HOOK_TIMEOUT = 3.0


def _purge_plugin_cache_for(framework, plugin_name: str) -> bool:
    """卸载 / 加载失败终态时清空该插件 cache 目录（绝不碰 plugins_dat）。

    写成模块级函数而非 mixin 方法：精简 loader（如
    tests/test_plugin_api_unmount.py 的 _LoaderStub）只装配了
    _release_plugin_api_routes / unload_plugin，挂 self 方法会 AttributeError。

    purge_plugin_cache 用 create=False：缓存目录不存在时直接返回，不会创建
    目录，也不会污染真实项目数据目录。
    """
    try:
        from framework import plugin_paths
        return plugin_paths.purge_plugin_cache(framework, plugin_name)
    except Exception as e:
        logger.debug(f"[{plugin_name}] 清理插件缓存失败（忽略）: {e}")
        return False


class _PluginSourceLoader(importlib.machinery.SourceFileLoader):
    """
    插件模块专用加载器：始终从 .py 源码现场编译，不读取也不写入 __pycache__。

    背景：CPython 默认按“源码整数秒 mtime + 文件大小”校验 .pyc。热重载/自动
    改码时若在同一秒内把文件改成相同字节数，会误判字节码仍有效而执行旧代码。
    插件加载频率很低，直接每次从源码编译最稳妥，从根上保证“磁盘是什么就跑什么”。
    （深层嵌套包由原生 finder 沿合成包 __path__ 懒加载，其 __pycache__ 另由
    _clear_plugin_bytecode_cache 在加载前清理。）
    """
    # 【踩坑保佑】v1.3.3 字节码缓存复用旧代码
    # 坑：同秒改成相同字节数，mtime+size校验误判有效  →  _PluginSourceLoader
    #                    _ooOoo_
    #                   o8888888o
    #                   88" . "88
    #                   (| -_- |)
    #                    O\ = /O
    #                ____/`---'\____
    #              .   ' \\| |// `.
    #               / \\||| : |||// \
    #             / _||||| -:- |||||- \
    #               | | \\\ - /// | |
    #             | \_| ''\---/'' | |
    #              \ .-\__ `-` ___/-. /
    #           ___`. .' /--.--\ `. . __
    #        ."" '< `.___\_<|>_/___.' >'"".
    #       | | : `- \`.;`\ _ /`;.`/ - ` : | |
    #         \ \ `-. \_ __\ /__ _/ .-` / /
    # ======`-.____`-.___\_____/___.-`____.-'======
    #                    `=---='
    #
    # .............................................
    #          佛祖保佑             永无BUG


    def get_code(self, fullname):
        source_path = self.get_filename(fullname)
        return self.source_to_code(self.get_data(source_path), source_path)

    def set_data(self, *args, **kwargs):
        # 不生成 .pyc
        return None


class PluginLifecycleMixin:
    """插件加载 / 卸载 / 模块清理"""


    def split_installed_files(self, plugin_name: str):
        """
        将 plugins/<name>/ 下的配置文件迁移到 plugins_dat/<name>/
        在插件上传/更新后调用，确保代码和配置分离
        """
        code_dir = self._plugin_code_dir(plugin_name)
        dat_dir = self.ensure_plugins_dat_dir(plugin_name)

        if not os.path.isdir(code_dir):
            return

        for name in os.listdir(code_dir):
            fpath = os.path.join(code_dir, name)
            if not os.path.isfile(fpath):
                continue
            if self._is_config_file(name):
                dest = os.path.join(dat_dir, name)
                # plugin.yaml 是插件元信息（版本/更新源/依赖声明），随插件更新：
                # 始终用代码里的新版覆盖 plugins_dat 旧版，避免旧元信息遮挡新配置。
                if name.lower() == 'plugin.yaml':
                    if os.path.exists(dest):
                        try:
                            os.remove(dest)
                            logger.debug(f"[{plugin_name}] 覆盖旧 plugin.yaml")
                        except Exception as e:
                            logger.warning(f"[{plugin_name}] 删除旧 plugin.yaml 失败: {e}")
                    shutil.move(fpath, dest)
                    logger.debug(f"[{plugin_name}] plugin.yaml 已更新")
                    continue
                # 其他配置文件（_conf_schema.json / README 等）：随插件更新始终覆盖
                # 保证 WebUI 能显示新版配置字段
                if os.path.exists(dest):
                    try:
                        os.remove(dest)
                    except Exception as e:
                        logger.warning(f"[{plugin_name}] 删除旧 {name} 失败: {e}")
                shutil.move(fpath, dest)
                logger.debug(f"[{plugin_name}] 配置文件已更新: {name}")

    def _add_venv_to_path(self, plugin_name: str) -> bool:
        """
        将插件的 venv site-packages 加入 sys.path，使其依赖在主进程中可见。
        venv 位于 plugins_dat/<插件名>/.venv。
        返回 True 表示 venv 可用，False 表示 venv 不可用。
        """
        venv_path = self._venv_dir(plugin_name)
        if not os.path.isdir(venv_path):
            return False

        # 计算 site-packages 路径
        if sys.platform == 'win32':
            site_pkg = os.path.join(venv_path, 'Lib', 'site-packages')
        else:
            # 先找 python3.x/site-packages
            import glob as _glob
            python_dirs = _glob.glob(os.path.join(venv_path, 'lib', 'python*'))
            site_pkg = os.path.join(python_dirs[0], 'site-packages') if python_dirs else None

        if not site_pkg or not os.path.isdir(site_pkg):
            return False

        if site_pkg not in sys.path:
            sys.path.insert(0, site_pkg)
        return True

    def _ensure_plugin_package(self, plugin_name: str, plugin_path: str):
        """
        创建插件的「合成包」模块 plugin_<插件名> 并返回。

        框架不把插件目录作为常规包安装，而是用 importlib 按文件路径加载，
        这个模块身兼两职：
        1. main.py 的执行载体 —— 保持 sys.modules['plugin_<插件名>'] 指向插件主模块
           这一既有约定（跨插件可用 sys.modules.get('plugin_xxx') 访问主模块）；
        2. 相对导入的父包 —— 通过设置 __package__ 与 __path__，让导入系统把它识别为包，
           main.py 及子模块中的相对导入（from .xxx import Y / from . import xxx）
           就能沿着 __path__（即插件目录）解析到本插件自己的模块。

        必须在预加载任何子模块之前创建：否则子模块执行相对导入时会找不到父包。
        """
        # 【踩坑保佑】插件加载机制 相对导入
        # 坑：新人一写from点就踩坑  →  _ensure_plugin_package
        #                    _ooOoo_
        #                   o8888888o
        #                   88" . "88
        #                   (| -_- |)
        #                    O\ = /O
        #                ____/`---'\____
        #              .   ' \\| |// `.
        #               / \\||| : |||// \
        #             / _||||| -:- |||||- \
        #               | | \\\ - /// | |
        #             | \_| ''\---/'' | |
        #              \ .-\__ `-` ___/-. /
        #           ___`. .' /--.--\ `. . __
        #        ."" '< `.___\_<|>_/___.' >'"".
        #       | | : `- \`.;`\ _ /`;.`/ - ` : | |
        #         \ \ `-. \_ __\ /__ _/ .-` / /
        # ======`-.____`-.___\_____/___.-`____.-'======
        #                    `=---='
        #
        # .............................................
        #          佛祖保佑             永无BUG

        pkg_name = f"plugin_{plugin_name}"
        main_file = os.path.join(plugin_path, 'main.py')
        module = types.ModuleType(pkg_name)
        module.__name__ = pkg_name
        # 包的 __package__ 指向自身；main.py 里的 from .xxx 以它为父包
        module.__package__ = pkg_name
        # 关键：__path__ 让导入系统把该模块当作包，按插件目录查找子模块
        module.__path__ = [plugin_path]
        module.__file__ = main_file
        sys.modules[pkg_name] = module
        return module

    def _load_plugin_submodule(self, plugin_name: str, mod_name: str, file_path: str):
        """
        加载插件的一个顶层子模块（.py 文件，或包目录的 __init__.py），
        并在 sys.modules 中为「同一个模块对象」注册三个名字：

        1. plugin_<插件名>.<模块名> —— 规范的点分层级名，挂在合成包下，
           插件内相对导入（from .mod import X / from . import mod）解析到它；
        2. plugin_<插件名>_<模块名> —— 旧版下划线唯一名（向后兼容，
           同时保证多个插件存在同名子模块时互不冲突）；
        3. <模块名> —— 短名，兼容 main.py 的绝对导入（import mod / from mod import X）。

        调用前必须已通过 _ensure_plugin_package() 创建父包 plugin_<插件名>。
        """
        # 【踩坑保佑】插件加载机制 三个名字
        # 坑：短名是全局唯一的槽位  →  _load_plugin_submodule
        #                    _ooOoo_
        #                   o8888888o
        #                   88" . "88
        #                   (| -_- |)
        #                    O\ = /O
        #                ____/`---'\____
        #              .   ' \\| |// `.
        #               / \\||| : |||// \
        #             / _||||| -:- |||||- \
        #               | | \\\ - /// | |
        #             | \_| ''\---/'' | |
        #              \ .-\__ `-` ___/-. /
        #           ___`. .' /--.--\ `. . __
        #        ."" '< `.___\_<|>_/___.' >'"".
        #       | | : `- \`.;`\ _ /`;.`/ - ` : | |
        #         \ \ `-. \_ __\ /__ _/ .-` / /
        # ======`-.____`-.___\_____/___.-`____.-'======
        #                    `=---='
        #
        # .............................................
        #          佛祖保佑             永无BUG

        pkg_name = f"plugin_{plugin_name}"
        dotted_name = f"{pkg_name}.{mod_name}"
        legacy_name = f"{pkg_name}_{mod_name}"
        try:
            spec = importlib.util.spec_from_file_location(
                dotted_name, file_path,
                loader=_PluginSourceLoader(dotted_name, file_path))
            if spec is None or spec.loader is None:
                return
            module = importlib.util.module_from_spec(spec)
            # 先登记再执行：模块执行期间触发的导入即可命中本插件自身
            sys.modules[dotted_name] = module
            sys.modules[legacy_name] = module
            spec.loader.exec_module(module)
            # 短名覆盖：main.py 的 'import mod' / 'from mod import X' 在导入时绑定，
            # 后续其他插件覆盖短名不影响本插件已绑定的引用
            sys.modules[mod_name] = module
        except Exception as e:
            # 回滚半初始化登记，避免挡住原生导入机制沿 __path__ 的兜底解析
            sys.modules.pop(dotted_name, None)
            sys.modules.pop(legacy_name, None)
            logger.warning(f"[{plugin_name}] 子模块 {mod_name} 预加载失败（回退到全局查找）: {e}")

    def _preload_plugin_submodules(self, plugin_name: str, plugin_path: str):
        """
        预加载插件目录下的顶层子模块（.py 文件与包目录），实现同名模块短名隔离。
        解决多个插件存在同名模块（如 ban_word.py / db.py / core/）时，
        后加载插件从 sys.modules 命中其他插件模块导致的 ImportError。

        即使此处遗漏或预加载失败，合成包的 __path__ 仍会让 Python 原生导入机制
        按插件目录兜底解析，因此本方法只负责「提前、正确地登记」。
        """
        try:
            entries = os.listdir(plugin_path)
        except OSError:
            return

        # 先加载顶层 .py 模块，再加载包目录（包内可能绝对导入顶层模块）
        py_files = []
        pkg_dirs = []
        for fname in entries:
            fpath = os.path.join(plugin_path, fname)
            if (os.path.isfile(fpath) and fname.endswith('.py')
                    and fname not in ('main.py', '__init__.py')):
                py_files.append((fname[:-3], fpath))
            elif (os.path.isdir(fpath)
                    and os.path.isfile(os.path.join(fpath, '__init__.py'))):
                pkg_dirs.append((fname, os.path.join(fpath, '__init__.py')))

        for mod_name, fpath in py_files:
            self._load_plugin_submodule(plugin_name, mod_name, fpath)
        for mod_name, fpath in pkg_dirs:
            self._load_plugin_submodule(plugin_name, mod_name, fpath)

    def _purge_plugin_modules(self, plugin_name: str, plugin_path: str = None):
        """
        从 sys.modules 移除属于某插件目录的全部模块。
        点分层级名 / 下划线唯一名 / 短名指向同一模块对象（__file__ 相同），
        按 __file__ 前缀扫描即可一次清净；最后兜底移除合成包主模块。
        卸载、加载失败回滚、重试前清理共用此方法。
        """
        # 【踩坑保佑】v1.3.3 卸载重载 sys.modules 清理
        # 坑：各失败路径回滚，不误伤其他同名插件  →  _purge_plugin_modules
        #                    _ooOoo_
        #                   o8888888o
        #                   88" . "88
        #                   (| -_- |)
        #                    O\ = /O
        #                ____/`---'\____
        #              .   ' \\| |// `.
        #               / \\||| : |||// \
        #             / _||||| -:- |||||- \
        #               | | \\\ - /// | |
        #             | \_| ''\---/'' | |
        #              \ .-\__ `-` ___/-. /
        #           ___`. .' /--.--\ `. . __
        #        ."" '< `.___\_<|>_/___.' >'"".
        #       | | : `- \`.;`\ _ /`;.`/ - ` : | |
        #         \ \ `-. \_ __\ /__ _/ .-` / /
        # ======`-.____`-.___\_____/___.-`____.-'======
        #                    `=---='
        #
        # .............................................
        #          佛祖保佑             永无BUG

        plugin_path = plugin_path or os.path.join(self.plugins_dir, plugin_name)
        # 加载失败/卸载时把插件目录从 sys.path 移除（审计 D-08-1）：
        # 只清 sys.modules 会留下路径，后续导入可能解析到陈旧插件文件。
        # 只移除本次加入的那个条目，不动其它逻辑共享的同路径。
        try:
            abs_plugin = os.path.abspath(plugin_path)
            while plugin_path in sys.path:
                sys.path.remove(plugin_path)
            while abs_plugin in sys.path:
                sys.path.remove(abs_plugin)
        except (ValueError, OSError):
            pass
        try:
            abs_plugin = os.path.abspath(plugin_path)
            removed = []
            for mod_name in list(sys.modules):
                mod = sys.modules.get(mod_name)
                mod_file = getattr(mod, '__file__', '') or ''
                if mod_file and os.path.abspath(mod_file).startswith(abs_plugin + os.sep):
                    sys.modules.pop(mod_name, None)
                    removed.append(mod_name)
            sys.modules.pop(f"plugin_{plugin_name}", None)
            # 导入期登记的装饰器项必须一起清：只清 sys.modules 的话，加载失败
            # 留下的 _PENDING 会在下次加载时被 flush 再应用一遍，同一命令注册两次。
            if removed:
                from framework.plugin import clear_module as _clear_pending
                for mod_name in removed:
                    _clear_pending(mod_name)
                _clear_pending(f"plugin_{plugin_name}")
                _clear_pending(plugin_name)
        except Exception as e:
            logger.debug(f"[{plugin_name}] 清理 sys.modules 异常: {e}")

    def _clear_plugin_bytecode_cache(self, plugin_path: str):
        """
        删除插件目录下的 __pycache__，保证（完全）重载时总是从源码重新编译。

        CPython 依据“源码整数秒 mtime + 文件大小”校验 .pyc：若在同一秒内把
        文件改成相同字节数（自动化改码/快速热重载场景），会误判字节码仍有效而
        复用旧代码。插件加载并不频繁，直接清掉本插件的字节码缓存最稳妥；
        只删除本插件目录内的 __pycache__，不影响其他插件。
        """
        try:
            for root, dirs, _files in os.walk(plugin_path):
                if "__pycache__" in dirs:
                    shutil.rmtree(os.path.join(root, "__pycache__"), ignore_errors=True)
            importlib.invalidate_caches()
        except Exception as e:
            logger.debug(f"清理插件字节码缓存异常: {e}")

    def load_plugin(self, plugin_name: str, plugin_path: str = None) -> bool:
        """加载单个插件，返回是否成功。

        plugin_path 缺省为 plugins/<name>；市场插件声明 install_target=core_plugins
        时会传 core_plugins/<name>，其余加载流程不变。
        """
        plugin_path = plugin_path or os.path.join(self.plugins_dir, plugin_name)

        # ====== 声明式依赖校验（__plugin_meta__['requires']）======
        # 依赖未加载就不加载本插件：半个插件（register 跑完但拿不到依赖的服务）
        # 比明确失败更难排查。load_all 已拓扑排序，这里是单插件加载/热重载的兜底。
        unmet = self.check_requires(plugin_name, plugin_path)
        if unmet:
            reason = f"缺少依赖插件: {', '.join(unmet)}"
            logger.error(f"[{plugin_name}] 依赖未满足，拒绝加载：{reason}"
                         f"（__plugin_meta__['requires']）")
            self._record_dep_error(plugin_name, reason)
            return False
        self.clear_dep_error(plugin_name)

        # 将插件目录加入 sys.path
        if plugin_path not in sys.path:
            sys.path.insert(0, plugin_path)

        # 读取插件配置文件
        yaml_data = self.read_plugin_yaml(plugin_name)

        # ====== 依赖检查 + 自动安装（基于全局环境） ======
        # 说明：框架不再为插件自动创建/重建隔离虚拟环境；
        # 依赖自动安装到全局环境，存在版本冲突的依赖自动跳过（不覆盖全局包），
        # 如需隔离请手动点击「创建虚拟环境」。
        dep_result = self.check_dependencies(plugin_name)
        if dep_result.get('missing'):
            pip_install_all(plugin_name, dep_result['missing'])

            # 重新检查依赖
            dep_result = self.check_dependencies(plugin_name)
            if dep_result.get('missing'):
                missing = ', '.join(dep_result['missing'])
                logger.warning(f"[{plugin_name}] 仍有缺失依赖: {missing}，尝试加载...")

        # 记录依赖状态供 Web UI 展示
        self._record_dep_status(
            plugin_name,
            dep_result.get('missing', []),
            dep_result.get('conflicts', [])
        )

        # ====== 动态导入 main.py（带重试）======
        main_path = os.path.join(plugin_path, 'main.py')

        # 源码静态扫描：先审后执行。默认 warn —— 命中只写日志并照常加载，
        # 把「插件写错就整个起不来」换成「能看到问题、行为不变」；
        # 需要硬拦截时把 plugins.source_scan.mode 改成 block。
        _scan_cfg = getattr(self.framework, 'config', None)
        try:
            scan_issues = scan_plugin(plugin_name, main_path, _scan_cfg)
        except Exception as e:
            # 扫描是加载前的静态检查：配置异常只影响当前插件，不能穿透
            # load_plugin（它的调用点不在下面的统一 try 内）打断整批加载。
            logger.warning(f'[{plugin_name}] 源码静态扫描失败，按无问题继续加载: {e}')
            scan_issues = []
        if scan_issues:
            detail = '；'.join(str(i) for i in scan_issues[:5])
            if scan_mode(_scan_cfg) == 'block':
                logger.error(f"[{plugin_name}] 源码静态检查未通过，拒绝加载：{detail}")
                self._purge_plugin_modules(plugin_name, plugin_path)
                self._release_plugin_api_routes(plugin_name)
                self._record_dep_error(plugin_name, f'源码静态检查未通过: {detail}')
                self._failed_mtimes[plugin_name] = self._snapshot_mtime(plugin_name)
                return False
            logger.warning(
                f"[{plugin_name}] 源码静态检查命中 {len(scan_issues)} 处可疑写法，"
                f"按 warn 模式继续加载：{detail}")

        for attempt in range(2):  # 最多重试1次
            try:
                # 第二次尝试前清掉首次残留的半初始化模块，保证重试幂等
                if attempt == 1:
                    self._purge_plugin_modules(plugin_name, plugin_path)

                # 0) 清掉本插件 __pycache__，避免同秒同尺寸改动复用旧字节码
                self._clear_plugin_bytecode_cache(plugin_path)

                # 1) 先建合成包 plugin_<插件名>（含 __package__/__path__）：
                #    它既是 main.py 的执行载体，也是插件相对导入的父包
                module = self._ensure_plugin_package(plugin_name, plugin_path)

                # 2) 预加载顶层子模块（点分层级名 + 下划线唯一名 + 短名，同名模块互不污染）
                self._preload_plugin_submodules(plugin_name, plugin_path)

                # 3) main.py 直接执行进合成包模块（不能再 module_from_spec，
                #    否则刚设置的 __package__/__path__ 会重置为普通顶层模块，相对导入又会失效）
                spec = importlib.util.spec_from_file_location(
                    f"plugin_{plugin_name}",
                    main_path,
                    loader=_PluginSourceLoader(f"plugin_{plugin_name}", main_path)
                )
                if spec is None or spec.loader is None:
                    logger.error(f"[{plugin_name}] 导入失败: spec 为空")
                    self._purge_plugin_modules(plugin_name, plugin_path)
                    # 半初始化可能已登记 API 路由：失败终态一并回收，避免旧闭包驻留
                    self._release_plugin_api_routes(plugin_name)
                    self._failed_mtimes[plugin_name] = self._snapshot_mtime(plugin_name)
                    return False

                module.__spec__ = spec
                module.__loader__ = spec.loader
                spec.loader.exec_module(module)

                # 检查 register 函数
                # 文档承诺「用了装饰器可以省略 def register(ctx)」：导入期已经
                # 用 @command/@on 等登记过的插件，即使没有 register 也允许加载，
                # 由 register_commands 的 flush 落账。两者都没有才是空插件，拒绝。
                if not hasattr(module, 'register'):
                    from framework.plugin import has_pending as _has_pending
                    if _has_pending(module.__name__):
                        register_func = None
                        logger.info(
                            f"[{plugin_name}] 未定义 register，使用装饰器登记项加载")
                    else:
                        logger.error(f"[{plugin_name}] 缺少 register(ctx) 函数")
                        self._purge_plugin_modules(plugin_name, plugin_path)
                        # 半初始化可能已登记 API 路由：失败终态一并回收，避免旧闭包驻留
                        self._release_plugin_api_routes(plugin_name)
                        self._failed_mtimes[plugin_name] = self._snapshot_mtime(plugin_name)
                        return False
                else:
                    register_func = module.register
                    if not callable(register_func):
                        logger.error(f"[{plugin_name}] register 不可调用")
                        self._purge_plugin_modules(plugin_name, plugin_path)
                        # 半初始化可能已登记 API 路由：失败终态一并回收，避免旧闭包驻留
                        self._release_plugin_api_routes(plugin_name)
                        self._failed_mtimes[plugin_name] = self._snapshot_mtime(plugin_name)
                        return False

                # 读取元数据
                meta = getattr(module, '__plugin_meta__', {})
                plugin_meta = {
                    'name': meta.get('name', plugin_name),
                    'version': meta.get('version', '0.0.0'),
                    'author': meta.get('author', 'unknown'),
                    'desc': meta.get('desc', ''),
                    'priority': meta.get('priority', 50),
                }
                # 声明式依赖（可选）：透传给 WebUI / 依赖图，便于排障时看清加载先后
                if meta.get('requires'):
                    from framework.loader.graph import normalize_requires
                    plugin_meta['requires'] = normalize_requires(meta.get('requires'))

                # 读取 plugin.yaml 覆盖元数据
                if yaml_data:
                    if 'version' in yaml_data:
                        plugin_meta['version'] = yaml_data['version']
                    if 'author' in yaml_data:
                        plugin_meta['author'] = yaml_data['author']
                    if 'description' in yaml_data:
                        plugin_meta['desc'] = yaml_data['description']
                    if 'priority' in yaml_data:
                        plugin_meta['priority'] = yaml_data['priority']

                with self._lock:
                    self._loaded_plugins[plugin_name] = {
                        'module': module,
                        'register_func': register_func,
                        'meta': plugin_meta,
                        'priority': plugin_meta['priority'],
                        'path': plugin_path,
                        'yaml': yaml_data,
                    }

                self._upsert_plugin_db(plugin_name, plugin_meta)
                try:
                    self.init_plugin_configs(plugin_name)
                except Exception as e:
                    # 配置初始化失败不应回滚已经成功的模块加载。
                    logger.error(f"[{plugin_name}] 配置初始化失败，插件仍视为已加载: {e}")
                # 记录文件快照，避免首个心跳周期重复注册
                self._plugin_mtimes[plugin_name] = self._snapshot_mtime(plugin_name)
                # 加载成功：清除历史失败记录（防残留）
                with self._lock:
                    self._failed_mtimes.pop(plugin_name, None)

                logger.info(i18n.t('plugin.loaded', name=plugin_name,
                                   version=plugin_meta['version']))
                # 黑匣子：记录插件加载生命周期（纯内存，默认开）
                _bb_record('plugin_loaded', plugin=plugin_name, fn='load_plugin',
                           msg=f"v{plugin_meta['version']} 加载成功")
                return True

            except ImportError as e:
                with self._lock:
                    self._loaded_plugins.pop(plugin_name, None)
                info = classify_load_error(e)
                if info['kind']:
                    logger.warning(
                        f"[{plugin_name}] 导入失败（第{attempt + 1}次）：{info['hint']}\n"
                        f"  原始错误：{e!s}"
                    )
                else:
                    logger.warning(f"[{plugin_name}] 导入失败（第{attempt + 1}次）: {e}")
                if attempt == 0:
                    # 第一次失败：尝试重新安装缺失依赖（全局环境）再试一次
                    logger.info(f"[{plugin_name}] 尝试重新安装缺失依赖...")
                    dep_result2 = self.check_dependencies(plugin_name)
                    if dep_result2.get('missing'):
                        pip_install_all(plugin_name, dep_result2['missing'])
                    # 用最新快照更新外层：终态诊断不能拿安装前的过期缺依赖清单
                    # （审计 D-08-2）
                    dep_result = dep_result2
                    continue
                # 终态失败：优先给出平台化诊断（缺失模块 / 版本不兼容 / 原生扩展等）
                if info['kind']:
                    logger.error(
                        f"[{plugin_name}] 加载失败：{info['hint']}\n"
                        f"  原始错误：{e!s}"
                    )
                else:
                    logger.error(
                        f"[{plugin_name}] 加载失败，依赖可能未正确安装\n"
                        f"  请检查: {sys.executable} -m pip install "
                        f"{' '.join(dep_result.get('missing', []))}\n"
                        f"  或在 Web UI 插件管理页查看详情"
                    )
                if dep_result.get('missing'):
                    logger.error(
                        f"[{plugin_name}] 依赖清单里缺失：{', '.join(dep_result['missing'])}"
                    )
                # 回滚 sys.modules 中残留的合成包与子模块
                self._purge_plugin_modules(plugin_name, plugin_path)
                # 半初始化可能已登记 API 路由：失败终态一并回收，避免旧闭包驻留
                self._release_plugin_api_routes(plugin_name)
                # 更新 DB 状态为 error
                try:
                    self.db.execute(
                        "UPDATE plugins SET status='error', has_register=0 WHERE plugin_name=%s",
                        (plugin_name,)
                    )
                except Exception as _exc:
                    logger.debug('[load_plugin] 捕获异常后按降级路径继续: %s', _exc)
                # 登记失败快照，供心跳检测到文件修复后自动重载
                self._failed_mtimes[plugin_name] = self._snapshot_mtime(plugin_name)
                return False

            except Exception as e:
                with self._lock:
                    self._loaded_plugins.pop(plugin_name, None)
                info = classify_load_error(e)
                if info['kind']:
                    logger.error(
                        f"[{plugin_name}] 加载失败：{info['hint']}\n"
                        f"  原始错误：{e!s}"
                    )
                logger.exception(f"[{plugin_name}] 加载失败: {e}")
                # 回滚 sys.modules 中残留的合成包与子模块
                self._purge_plugin_modules(plugin_name, plugin_path)
                # 半初始化可能已登记 API 路由：失败终态一并回收，避免旧闭包驻留
                self._release_plugin_api_routes(plugin_name)
                # 更新 DB 状态为 error
                try:
                    self.db.execute(
                        "UPDATE plugins SET status='error', has_register=0 WHERE plugin_name=%s",
                        (plugin_name,)
                    )
                except Exception as _exc:
                    logger.debug('[load_plugin] 捕获异常后按降级路径继续: %s', _exc)
                # 登记失败快照，供心跳检测到文件修复后自动重载
                self._failed_mtimes[plugin_name] = self._snapshot_mtime(plugin_name)
                return False
        return None

    def _snapshot_mtime(self, plugin_name: str) -> float:
        """计算插件目录下所有 .py 文件的最大修改时间，用于变更检测"""
        plugin_path = os.path.join(self.plugins_dir, plugin_name)
        if not os.path.isdir(plugin_path):
            return -1.0
        latest = 0.0
        try:
            for root, _dirs, files in os.walk(plugin_path):
                for f in files:
                    if f.endswith('.py'):
                        try:
                            latest = max(latest, os.path.getmtime(os.path.join(root, f)))
                        except OSError:
                            pass
        except OSError:
            pass
        return latest
    def _release_plugin_api_routes(self, plugin_name: str) -> int:
        """卸载 / 加载失败终态的**统一资源回收点**。

        1) 回收插件注册的 Web API 路由（本地登记表 + 双进程远程注册器）：
           路由登记项与 Flask 视图都持有插件模块的闭包，不摘除则新版本删掉的
           接口继续跑旧代码、旧模块也无法被 gc 回收，插件删除后接口仍可访问
           更是安全问题；
        2) 清空该插件的 ``cache/`` 目录（可丢弃中间产物，卸载即清）。

        两条回收绑在同一入口，是为了让「卸载 / 加载失败终态 / 从未加载成功
        早退」三条路径都必然覆盖，不出现「路由回收了、缓存没清」的遗漏。
        **绝不触碰 plugins_dat 用户数据**（仅在 delete_plugin 且
        delete_data=true 时由调用方显式删除）。返回本地路由回收条数。
        """
        # 【踩坑保佑】v1.18.0 加载失败终态回收
        # 坑：收掉register中途抛错前已登记的半初始化路由  →  _release_plugin_api_routes
        #                    _ooOoo_
        #                   o8888888o
        #                   88" . "88
        #                   (| -_- |)
        #                    O\ = /O
        #                ____/`---'\____
        #              .   ' \\| |// `.
        #               / \\||| : |||// \
        #             / _||||| -:- |||||- \
        #               | | \\\ - /// | |
        #             | \_| ''\---/'' | |
        #              \ .-\__ `-` ___/-. /
        #           ___`. .' /--.--\ `. . __
        #        ."" '< `.___\_<|>_/___.' >'"".
        #       | | : `- \`.;`\ _ /`;.`/ - ` : | |
        #         \ \ `-. \_ __\ /__ _/ .-` / /
        # ======`-.____`-.___\_____/___.-`____.-'======
        #                    `=---='
        #
        # .............................................
        #          佛祖保佑             永无BUG

        removed = 0
        try:
            from framework.api import registry as _api_registry
            removed = _api_registry.unregister_plugin(plugin_name)
        except Exception as e:
            logger.warning(f"[{plugin_name}] 回收本地 API 路由失败: {e}")
        try:
            rr = getattr(self.framework, '_remote_routes', None)
            if rr is not None:
                rr.unregister_plugin(plugin_name)
        except Exception as e:
            logger.warning(f"[{plugin_name}] 回收远程 API 路由失败: {e}")
        # 缓存是可重建的中间产物，卸载即清；用模块级函数以兼容只装配了本方法的
        # 精简 loader（如 tests/test_plugin_api_unmount.py 的 _LoaderStub）。
        _purge_plugin_cache_for(self.framework, plugin_name)
        return removed

    def _call_unload_hooks(self, plugin_name: str, module) -> None:
        """调用插件的卸载钩子。

        官方适配器用 unregister() 收尾（停 WS 监听 / 断长连接），用户插件用
        on_unload()。历史只调 on_unload，导致「WebUI 禁用适配器后端口仍在监听、
        机器人还在收消息」。两者都调、各自 try 隔离：模块只实现其中一个也能生效，
        任一钩子抛错不影响另一个，更不会中断整条卸载流程。
        """
        for hook in ('on_unload', 'unregister'):
            try:
                fn = getattr(module, hook, None)
                if not callable(fn):
                    continue
                # 钩子放进短生命周期守护线程，主线程只等有限时间。这样单个钩子里
                # 的无超时阻塞调用不会卡死调用方（心跳线程 / 热重载 / 手动卸载）。
                # 超时后钩子所在线程继续存在但不挡路；调用顺序与签名保持不变。
                done = threading.Event()

                def _run(_fn=fn, _done=done, _hook=hook):
                    try:
                        _fn()
                    except Exception as e:
                        logger.warning(f"[{plugin_name}] {_hook} 异常: {e}")
                    finally:
                        _done.set()

                threading.Thread(
                    target=_run, name=f'unload-{plugin_name}-{hook}', daemon=True
                ).start()
                if not done.wait(_UNLOAD_HOOK_TIMEOUT):
                    logger.warning(
                        f"[{plugin_name}] {hook} 超时（>{_UNLOAD_HOOK_TIMEOUT}s），不再等待"
                    )
            except Exception as e:
                logger.warning(f"[{plugin_name}] {hook} 异常: {e}")

    def unload_plugin(self, plugin_name: str):
        """卸载插件；卸载 A 时 requires A 的插件一并卸载，防止依赖方带缺失依赖运行。"""
        # 防级联重入：A→B→A 循环依赖时第二次 unload(A) 直接跳过
        if not hasattr(self, '_unloading'):
            self._unloading = set()
        with self._lock:
            if plugin_name in self._unloading:
                return
            self._unloading.add(plugin_name)
        try:
            with self._lock:
                info = self._loaded_plugins.pop(plugin_name, None)
                if not info:
                    # 插件从未加载成功（可能仅在 _failed_mtimes 有失败登记）：
                    # 卸载/禁用语义下同样清除自愈记录，避免心跳把已禁用的插件重新拉起
                    self._failed_mtimes.pop(plugin_name, None)
                    self._plugin_mtimes.pop(plugin_name, None)
                    # 半初始化也可能已登记过 API 路由（register 抛错前的部分工作），一并回收
                    self._release_plugin_api_routes(plugin_name)
                    return

            # 生命周期竞态保护：上面 pop 之后释放了锁，_call_unload_hooks 最长等
            # 3 秒。此窗口内 Web/心跳可能已 enable 并加载了新实例；下面每一步拆除
            # 都必须确认「当前加载的还是我这个 info」，否则会反向抹掉新实例的命令、
            # 订阅、sys.modules（插件显示已启用但功能全失效）。
            # 与 base.py 的 _still_loaded() 是同一思路，只是方向相反：那边防注册
            # 写回已卸载实例，这里防卸载清理覆盖已加载的新实例。
            def _still_current() -> bool:
                # 旧 info 已 pop；若这里出现非 None，说明卸载窗口内同名插件被
                # 重新加载了新实例，继续拆交会抹掉新实例的命令/订阅/模块。
                with self._lock:
                    return self._loaded_plugins.get(plugin_name) is None

            if not _still_current():
                logger.info(f"[{plugin_name}] 卸载期间已被重新加载，中止旧实例的清理")
                return

            self._call_unload_hooks(plugin_name, info['module'])

            # 清理调度器中的定时任务。先摘 job（阻止新触发），再等在途任务真正
            # 结束：旧实现 remove_job 后立刻清 sys.modules / gc.collect()，而超时
            # 的同步 handler 线程仍持有插件闭包，卸载后还会继续执行到结束。
            if not _still_current():
                logger.info(f"[{plugin_name}] 卸载钩子期间已被重新加载，中止旧实例的清理")
                return

            if self.framework.scheduler is not None:
                try:
                    self.framework.scheduler.remove_plugin_tasks(plugin_name)
                except Exception as e:
                    logger.warning(f"[{plugin_name}] 清理调度器任务失败: {e}")
                try:
                    self.framework.scheduler.drain_plugin_tasks(plugin_name)
                except Exception as e:
                    logger.warning(f"[{plugin_name}] 等待在途任务结束失败: {e}")

            if not _still_current():
                logger.info(f"[{plugin_name}] 调度器清理期间已被重新加载，中止旧实例的清理")
                return

            # 清理数据库
            try:
                self.db.execute("DELETE FROM commands WHERE plugin_name = %s", (plugin_name,))
                self.db.execute("DELETE FROM tasks WHERE plugin_name = %s", (plugin_name,))
                # 注意：不删除 plugin_configs —— 卸载/重载/更新/禁用都应保留用户配置，
                # 只有真正删除插件（delete_plugin）时才清配置
                self.db.execute("UPDATE plugins SET status='stopped', has_register=0 WHERE plugin_name=%s", (plugin_name,))
            except Exception as e:
                logger.error(f"[{plugin_name}] 卸载清理失败: {e}")

            # 清理缺失依赖记录
            with self._lock:
                self._missing_deps.pop(plugin_name, None)
                self._conflict_deps.pop(plugin_name, None)
                self._isolated_plugins.discard(plugin_name)

            # 若该插件接管了前端，卸载后回退框架默认前端
            self.clear_override_webui(plugin_name)

            # 移除事件订阅
            self.framework.event_bus.unsubscribe_plugin(plugin_name)

            # 移除原始消息处理器
            try:
                self.framework.unregister_raw_message_handlers(plugin_name)
            except Exception as e:
                logger.warning(f"[{plugin_name}] 清理原始消息处理器失败: {e}")

            # 清理扩展点（hook）处理器，避免卸载后残留空引用
            try:
                self.framework.hooks.clear_plugin(plugin_name)
            except Exception as e:
                logger.warning(f"[{plugin_name}] 清理扩展点失败: {e}")

            # 回收本插件注册的 Web API 路由（本地 + 双进程远程）
            self._release_plugin_api_routes(plugin_name)

            if not _still_current():
                logger.info(f"[{plugin_name}] 订阅清理期间已被重新加载，中止旧实例的清理")
                return

            # 清理 sys.modules：删除该插件目录下的所有模块（点分层级名/下划线别名/短名
            # 指向同一模块对象，按 __file__ 一次清净，避免热重载污染）
            self._purge_plugin_modules(
                plugin_name, info.get('path') or os.path.join(self.plugins_dir, plugin_name))

            # 清理 sys.path：移除该插件的目录（避免路径污染其他插件）
            try:
                plugin_path = info.get('path') or os.path.join(self.plugins_dir, plugin_name)
                norm = os.path.normpath(plugin_path)
                sys.path = [p for p in sys.path if os.path.normpath(p) != norm]
            except Exception as _exc:
                logger.debug('[unload_plugin] 捕获异常后按降级路径继续: %s', _exc)

            # 清理文件快照（含失败自愈记录：卸载后不再尝试自动重载）
            with self._lock:
                self._plugin_mtimes.pop(plugin_name, None)
                self._failed_mtimes.pop(plugin_name, None)

            # 强制清理模块引用，触发垃圾回收
            # 防御插件未关闭的文件句柄 / socket 连接 / 长连接残留
            try:
                del module
            except NameError:
                pass
            # 连续两次 gc.collect()：第一次回收循环引用，第二次回收析构链
            collected = gc.collect()
            if collected > 0:
                logger.debug(f"[{plugin_name}] gc.collect() 回收了 {collected} 个对象")
            gc.collect()

            logger.info(f"[{plugin_name}] 已卸载")

            # 插件已从内存移除，让路由表立即重建，避免路由到已卸载插件
            try:
                self.framework.router._invalidate_cache()
            except Exception as _exc:
                logger.debug('[unload_plugin] 捕获异常后按降级路径继续: %s', _exc)
            # 级联卸载依赖方：requires A 的 B 不能带缺失依赖继续运行
            with self._lock:
                remaining = [n for n in self._loaded_plugins if n != plugin_name]
            for name in remaining:
                try:
                    if plugin_name in (self.declared_requires(name) or []):
                        logger.info(f'[{name}] 依赖的 [{plugin_name}] 已卸载，级联卸载')
                        self.unload_plugin(name)
                except Exception as e:
                    logger.warning(f'[{name}] 依赖方级联卸载失败: {e}')
        finally:
            with self._lock:
                self._unloading.discard(plugin_name)
