"""
插件加载器
负责：发现插件目录、动态导入 main.py、调用 register(ctx)、1分钟心跳刷新
同时支持读取 plugin.yaml 配置文件（GitHub 更新源、配置项、文档）
支持读取 _conf_schema.json 配置 schema

依赖管理（pip 镜像安装 / 版本说明符解析 / 插件依赖检查与隔离 venv）已剥离到
framework/deps/，经 PluginDepsMixin 混入本类；公开函数继续从本模块 re-export，
旧导入路径（from framework.loader import pip_install_*）保持兼容。
"""
import logging
import os
import threading
from typing import Dict

import yaml

from framework.deps import (
    PluginDepsMixin,
    _check_version_compatible,
    _parse_requirements_file,
    _parse_ver,
    _parse_version_spec,
    pip_install_all,
    pip_install_requirements,
    pip_install_with_mirror,
)
from framework.loader.config import _CONFIG_FILE_EXTS, PluginConfigMixin
from framework.loader.graph import PluginGraphMixin
from framework.loader.lifecycle import PluginLifecycleMixin, _PluginSourceLoader
from framework.loader.runtime import PluginRuntimeMixin
from framework.loader.ui import (
    PluginGroupSettingsMixin,
    PluginUiExtensionsMixin,
    PluginWebuiMixin,
)

logger = logging.getLogger('zcbot')

# 仪表盘卡片执行线程池（共享，避免每次请求创建线程；慢卡片隔离在此池）
_cards_executor = None

# ── pip 安装工具 / 版本说明符解析 已剥离到 framework/deps/ ──────
# （从本模块 re-export，见文件头部 import）

# ── 配置文件后缀定义（这些文件存放在 plugins_dat，而非 plugins） ──
# 后缀匹配（.txt 不自动归类，因为可能是数据文件/requirements.txt）
# _CONFIG_FILE_EXTS 定义在 framework.loader.config（避免循环），见上方 import re-export
# 明确的配置文件名（无论后缀，都归类为配置文件）
_CONFIG_FILE_NAMES = {
    'plugin.yaml', '_conf_schema.json', 'metadata.yaml',
    'README.md', 'README_zh.md', 'README_ru.md',
    'CHANGELOG.md', 'LICENSE',
}
# 排除名单：这些文件虽然后缀匹配，但属于代码/构建文件，跟代码走
_CODE_FILE_NAMES = {
    'requirements.txt', 'package.json', 'package-lock.json',
    'pyproject.toml', 'setup.cfg', 'tox.ini',
}

# SQLite 的 INTEGER 是 64 位有符号；超出范围驱动在 bind 阶段直接抛
# OverflowError。plugins/commands 的 priority 来自插件元数据或注册参数
# （作者可能写成 "high" 或一个离谱大数），而 _sync_commands 是
# execute_many 批量写 —— 一条脏 priority 会让整个插件**所有**命令注册失败，
# 只在日志留一行「同步命令失败」。所以在入库前统一收敛。
_SQLITE_INT_MIN = -(2 ** 63)
_SQLITE_INT_MAX = 2 ** 63 - 1


def _safe_priority(value, default: int = 50) -> int:
    """把优先级收敛成库能安全存储的 int；不可解析或越界回退 default。"""
    try:
        p = int(value)
    except (TypeError, ValueError):
        return default
    if p < _SQLITE_INT_MIN or p > _SQLITE_INT_MAX:
        return default
    return p


def _merge_commands_by_handler(plugin_name: str, commands: list) -> list:
    """把同 handler 的多条命令收敛成可安全落库的列表。

    commands 表以 (plugin_name, handler) 为唯一键，插件给同一处理函数注册
    多个触发词是常见写法，逐条 UPSERT 会让后一条覆盖前一条的 pattern。

    - 简单触发词：并入首条的 alias（alias 参与路由匹配），保持旧行为。
    - 正则触发词：alias 只做简单前缀匹配，不能承载正则。沿用 hook 同点位
      多 handler 的处理约定（`#2/#3` 后缀），给它分配独立 handler 名并保留
      为单独一行，避免触发词被静默丢弃。
    """
    merged = []
    by_handler = {}
    used_handlers = {str(c.get('handler_name')) for c in commands
                     if c.get('handler_name') is not None}
    for c in commands:
        h = c.get('handler_name')
        if h is None:
            merged.append(c)
            continue
        if h not in by_handler:
            new_c = dict(c)
            by_handler[h] = new_c
            merged.append(new_c)
            continue
        primary = by_handler[h]
        extra = (c.get('pattern') or '').strip()
        if not extra:
            continue
        if extra.startswith('^') or any(ch in extra for ch in '[](){}*+?|\\$'):
            suffix = 2
            candidate = f'{h}#{suffix}'
            while candidate in used_handlers:
                suffix += 1
                candidate = f'{h}#{suffix}'
            used_handlers.add(candidate)
            split_c = dict(c)
            split_c['handler_name'] = candidate
            by_handler[candidate] = split_c
            merged.append(split_c)
            logger.info(
                f"[{plugin_name}] 正则触发词 {extra!r} 与 {primary.get('pattern')!r} "
                f"共用 handler {h!r}，已拆为独立命令 {candidate!r}")
            continue
        primary_alias = primary.get('alias')
        if isinstance(primary_alias, (list, tuple)):
            aliases = [str(a).strip() for a in primary_alias if str(a).strip()]
        else:
            aliases = [a.strip() for a in str(primary_alias or '').split(',')
                       if a.strip()]
        if extra not in aliases:
            aliases.append(extra)
        primary['alias'] = ','.join(aliases)
    return merged


class PluginLoader(PluginDepsMixin, PluginUiExtensionsMixin, PluginWebuiMixin, PluginGroupSettingsMixin, PluginConfigMixin, PluginRuntimeMixin, PluginLifecycleMixin, PluginGraphMixin):
    """插件加载器，管理插件生命周期"""
    # 【踩坑保佑】v1.3.2 插件支持原生相对导入
    # 坑：主模块充当合成包，多插件同名模块零冲突  →  PluginLoader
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


    def __init__(self, plugins_dir: str, framework, plugins_dat_dir: str = None):
        self.plugins_dir = plugins_dir
        self.plugins_dat_dir = plugins_dat_dir or os.path.join(
            os.path.dirname(plugins_dir.rstrip(os.sep)), 'data', 'plugins_dat'
        )
        self.framework = framework
        self.db = framework.db
        self._loaded_plugins: dict[str, dict] = {}  # plugin_name -> {module, register_func, ...}
        self._lock = threading.Lock()
        self._override_webui: str = None  # 接管整个前端的插件名（None 表示用框架默认前端）
        self._missing_deps: dict[str, list] = {}   # plugin_name -> [缺失的包列表]
        self._conflict_deps: dict[str, list] = {}  # plugin_name -> [{name, required, installed}, ...]
        self._isolated_plugins: set = set()         # plugin_name -> 已启用隔离环境的插件
        self._memory_monitor_running = False
        self._memory_monitor_stop = threading.Event()   # 可唤醒采样等待，停机时置位
        self._memory_monitor_thread = None
        self._memory_violations: dict[str, int] = {}  # plugin_name -> 连续超限次数

        # ── 群级插件开关缓存 {group_id: {plugin_name: enabled}} ──
        self._group_plugin_cache = {}
        self._group_plugin_cache_time = 0
        self._group_cache_ttl = 30  # 缓存 30 秒

# ── 插件文件 mtime 快照（心跳增量注册用）──
        self._plugin_mtimes: dict[str, float] = {}
        # ── 加载失败插件自愈：失败插件名 → 失败时文件快照（mtime 变化后心跳自动重试加载）──
        self._failed_mtimes: dict[str, float] = {}

        # ── 声明式依赖（__plugin_meta__['requires']）──
        # 静态 meta 缓存：plugin_name -> (mtime, meta)；依赖拦截原因：plugin_name -> reason
        self._declared_meta_cache: dict[str, tuple] = {}
        self._dep_errors: dict[str, str] = {}
        self._graph_lock = threading.Lock()

    # ── 依赖检查 / 自动安装 / 隔离 venv ──────────────────────
    # 已剥离到 framework/deps/ 的 PluginDepsMixin（混入本类），
    # 方法名与签名不变：check_dependencies / install_missing_deps /
    # create_isolated_env / scan_venv_usage 等。

    def discover(self) -> list:
        """扫描插件目录，返回所有插件目录名列表"""
        plugins = []
        if not os.path.isdir(self.plugins_dir):
            os.makedirs(self.plugins_dir, exist_ok=True)
            return plugins

        for name in os.listdir(self.plugins_dir):
            main_path = os.path.join(self.plugins_dir, name, 'main.py')
            if os.path.isfile(main_path):
                plugins.append(name)
        return plugins

    def _plugin_dat_dir(self, plugin_name: str) -> str:
        """获取插件的数据/配置目录路径"""
        return os.path.join(self.plugins_dat_dir, plugin_name)

    def _plugin_code_dir(self, plugin_name: str) -> str:
        """获取插件的代码目录路径"""
        return os.path.join(self.plugins_dir, plugin_name)

    def ensure_plugins_dat_dir(self, plugin_name: str):
        """确保插件的 plugins_dat 子目录存在"""
        dat_dir = self._plugin_dat_dir(plugin_name)
        if not os.path.isdir(dat_dir):
            os.makedirs(dat_dir, exist_ok=True)
        return dat_dir
    @staticmethod
    def _is_config_file(filename: str) -> bool:
        """判断文件是否属于配置/数据文件（应存放在 plugins_dat）"""
        lower = filename.lower()
        # 排除名单优先（代码/构建文件跟代码走）
        if lower in _CODE_FILE_NAMES:
            return False
        # 明确的配置文件名
        if lower in _CONFIG_FILE_NAMES:
            return True
        # 后缀匹配
        return lower.endswith(_CONFIG_FILE_EXTS)

    def migrate_legacy_configs(self):
        """
        迁移旧版插件：将 plugins/ 下所有插件的配置文件迁移到 plugins_dat/
        在框架启动时调用一次，兼容升级
        """
        if not os.path.isdir(self.plugins_dir):
            return
        migrated = 0
        for name in os.listdir(self.plugins_dir):
            plugin_dir = os.path.join(self.plugins_dir, name)
            if not os.path.isdir(plugin_dir):
                continue
            # 检查是否有配置文件需要迁移
            has_config = any(
                os.path.isfile(os.path.join(plugin_dir, f)) and self._is_config_file(f)
                for f in os.listdir(plugin_dir)
            )
            if has_config:
                self.split_installed_files(name)
                migrated += 1
        if migrated > 0:
            logger.info(f"已将 {migrated} 个插件的配置文件迁移到 plugins_dat/")

    def read_plugin_yaml(self, plugin_name: str) -> dict:
        """
        读取插件的 plugin.yaml 配置文件
        读取顺序（优先级从高到低）：
          1. plugins_dat/<name>/plugin.yaml    — 用户数据目录（配置会被迁移到此）
          2. plugins/<name>/plugin.yaml        — 代码目录（首次加载或未迁移时的 fallback）
        返回 dict，如果不存在返回空 dict
        """
        # 1. 优先读取 plugins_dat（用户可编辑版本）
        yaml_path = os.path.join(self.plugins_dat_dir, plugin_name, 'plugin.yaml')
        if os.path.isfile(yaml_path):
            try:
                with open(yaml_path, 'r', encoding='utf-8') as f:
                    return yaml.safe_load(f) or {}
            except Exception as e:
                logger.warning(f"[{plugin_name}] 读取 plugins_dat/plugin.yaml 失败: {e}，回退到代码目录")

        # 2. fallback: 读取代码目录下的 plugin.yaml（首次加载未迁移时）
        yaml_path = os.path.join(self.plugins_dir, plugin_name, 'plugin.yaml')
        if os.path.isfile(yaml_path):
            try:
                with open(yaml_path, 'r', encoding='utf-8') as f:
                    return yaml.safe_load(f) or {}
            except Exception as e:
                logger.warning(f"[{plugin_name}] 读取代码目录 plugin.yaml 失败: {e}")
                return {}

        return {}
    def read_plugin_file(self, plugin_name: str, filename: str) -> str:
        """读取插件数据目录（plugins_dat）下的指定文件内容"""
        # 安全检查：防止路径穿越
        if '..' in filename or '/' in filename or '\\' in filename:
            raise ValueError('非法文件名')
        fpath = os.path.join(self.plugins_dat_dir, plugin_name, filename)
        if not os.path.isfile(fpath):
            raise FileNotFoundError(f'文件不存在: {filename}')
        with open(fpath, 'r', encoding='utf-8') as f:
            return f.read()

    def _upsert_plugin_db(self, plugin_name: str, meta: dict):
        """写入/更新插件信息到 plugins 表"""
        try:
            existing = self.db.query_one(
                "SELECT id FROM plugins WHERE plugin_name = %s", (plugin_name,)
            )
            if existing:
                self.db.execute(
                    "UPDATE plugins SET version=%s, author=%s, description=%s, priority=%s, "
                    "has_register=1, status='running', loaded_at=NOW() WHERE plugin_name=%s",
                    (meta['version'], meta['author'], meta['desc'],
                     _safe_priority(meta.get('priority')), plugin_name)
                )
            else:
                self.db.execute(
                    "INSERT INTO plugins (plugin_name, version, author, description, priority, "
                    "has_register, status, loaded_at) VALUES (%s,%s,%s,%s,%s,1,'running',NOW())",
                    (plugin_name, meta['version'], meta['author'], meta['desc'],
                     _safe_priority(meta.get('priority')))
                )
        except Exception as e:
            logger.error(f"写入插件数据库失败 [{plugin_name}]: {e}")

    def register_commands(self, plugin_name: str) -> bool:
        """
        调用插件的 register(ctx)，收集其注册的命令
        由心跳或加载时调用
        """
        with self._lock:
            info = self._loaded_plugins.get(plugin_name)
            if not info:
                return False

        from framework.ctx import PluginContext
        ctx = PluginContext(plugin_name, self.framework)
        prio = info.get('priority',
                        (info.get('meta') or {}).get('priority', 50))
        try:
            row = self.framework.db.query_one(
                "SELECT COALESCE(priority_override, priority) AS priority "
                "FROM plugins WHERE plugin_name=%s", (plugin_name,))
            if row and row.get('priority') is not None:
                prio = row['priority']
        except Exception:
            pass
        try:
            ctx._plugin_priority = int(prio)
        except (TypeError, ValueError):
            ctx._plugin_priority = 50

        # 将 ctx 注入到插件模块的全局变量中
        # 这样插件的处理函数可以直接使用 ctx.api() 等
        module = info['module']
        module.ctx = ctx

        # register_func 可能缺失（核心插件经 _load_core_plugins 入库时未存该函数引用、
        # 或心跳/重载重建 info 时丢键）。缺失时回退到模块上的 register 属性，避免
        # KeyError 让重载直接失败。
        register_func = info.get('register_func')
        if register_func is None and module is not None:
            register_func = getattr(module, 'register', None)

        # 装饰器-only 插件：导入期用 @command / @on / @hook 等登记过，但没有
        # `def register(ctx)`。文档承诺「用了装饰器可以省略 register」，这里让
        # 承诺成立——待注册表非空就跳过「调用 register」直接 flush；两者都没有
        # 才判失败（否则就是空插件，注册一个什么都不做的上下文没有意义）。
        decorator_only = False
        if not callable(register_func):
            from framework.plugin import has_pending as _has_pending
            if module is not None and _has_pending(module.__name__):
                decorator_only = True
                logger.info(f"[{plugin_name}] 未定义 register，按装饰器登记项注册")
            else:
                logger.error(f"[{plugin_name}] 无可用 register 函数，跳过注册")
                return False

        if not decorator_only:
            try:
                register_func(ctx)
            except Exception as e:
                logger.error(f"[{plugin_name}] register(ctx) 执行异常: {e}", exc_info=True)
                # 自修复：记录失败时刻的文件快照，供心跳检测到文件修复后自动重试
                self._failed_mtimes[plugin_name] = self._snapshot_mtime(plugin_name)
                return False

        # 应用模块级装饰器登记的注册项（@command/@on/@hook/@task/@api/@dashboard_card
        # 等在导入期收集，此处统一落到 ctx；等价于在 register 体内调用 ctx.xxx(...)）。
        # 未使用装饰器 API 的旧插件：该模块待注册表为空，flush 为空操作，无副作用。
        try:
            from framework.plugin import flush as _flush_plugin
            _report = _flush_plugin(module.__name__, ctx)
            _failed = _report.get('failed', []) if isinstance(_report, dict) else []
            if _failed:
                _detail = '; '.join(
                    f"{e.get('kind')}/{e.get('handler')}: {e.get('error')}"
                    for e in _failed[:3])
                logger.warning(
                    f"[{plugin_name}] 装饰器注册失败 {len(_failed)} 项: {_detail}")
        except Exception as e:
            logger.warning(f"[{plugin_name}] 插件装饰器 flush 失败: {e}")

        # 黑匣子：记录插件加载期调用的 ctx 函数（回答"加载时调了哪些 ctx 函数 /
        # 订阅了哪些事件 / 注册了哪些命令任务"）。register 与 flush 已完成，此刻
        # _register_journal 仅含加载期调用；读完即清空，避免运行时调用混入。
        try:
            from framework.blackbox import record as _bb_record
            _journal = list(getattr(ctx, '_register_journal', []) or [])
            # 快照后立即关记录：运行期继续 append 会无界增长（审计 D-9-2）
            ctx._register_journal = []
            ctx._journal_enabled = False
            if _journal:
                _counts = {}
                for _e in _journal:
                    _counts[_e['kind']] = _counts.get(_e['kind'], 0) + 1
                _summary = ' '.join(f"{k}×{v}" for k, v in _counts.items())
                _bb_record('plugin_loaded', plugin=plugin_name, fn='register',
                           msg=f"v{info.get('meta', {}).get('version', '?')} 加载成功；"
                               f"注册: {_summary}")
                for _e in _journal:
                    _bb_record('load_ctx', plugin=plugin_name, fn=_e['kind'],
                               msg=_e['detail'][:120])
                ctx._register_journal = []
        except Exception as _exc:
            logger.debug('[register_commands] 捕获异常后按降级路径继续: %s', _exc)

        def _still_loaded() -> bool:
            # register_func 可能执行阻塞 I/O；此窗口内插件可能被卸载或重载，
            # info 一旦被替换/移除，本次注册结果就不能再写回（否则命令/任务复活）
            with self._lock:
                return self._loaded_plugins.get(plugin_name) is info

        if not _still_loaded():
            logger.info(f"[{plugin_name}] register 期间插件已卸载，中止注册")
            return False

        # 获取注册的命令和任务
        commands = ctx._get_commands()
        tasks = ctx._get_tasks()
        dashboard_cards = ctx._get_dashboard_cards()

        # 注册原始消息处理器（收到原始消息事件，可选择性接管）
        raw_handlers = ctx._get_raw_message_handlers()
        if raw_handlers:
            _priority = info.get('priority', 50)
            for _h in raw_handlers:
                self.framework.register_raw_message_handler(plugin_name, _h, _priority)

        # 收集 WebUI 群组/用户管理页插件扩展
        group_exts = ctx._get_group_extensions()
        if group_exts:
            with self._lock:
                info['group_extensions'] = group_exts
        user_exts = ctx._get_user_extensions()
        if user_exts:
            with self._lock:
                info['user_extensions'] = user_exts

        if not _still_loaded():
            logger.info(f"[{plugin_name}] register 期间插件已卸载，中止命令/任务回写")
            return False

        # 写入 commands 表
        if commands:
            self._sync_commands(plugin_name, commands)

        # 注册定时任务
        if tasks:
            self._sync_tasks(plugin_name, tasks)

        # 存储仪表盘卡片
        if dashboard_cards:
            self._sync_dashboard_cards(plugin_name, dashboard_cards)

        logger.info(f"[{plugin_name}] 注册完成: {len(commands)} 命令, {len(tasks)} 定时任务")

        if not _still_loaded():
            logger.info(f"[{plugin_name}] register 期间插件已卸载，跳过 on_loaded")
            return False

        # 生命周期钩子：插件首次加载完成后触发一次（重载会重新触发）
        try:
            if not info.get('hook_loaded'):
                on_loaded = getattr(module, 'on_loaded', None)
                if callable(on_loaded):
                    on_loaded(ctx)
                info['hook_loaded'] = True
        except Exception as e:
            logger.error(f"[{plugin_name}] on_loaded 钩子异常: {e}")

        # 命令已写入 DB，让路由表立即重建（热路径内存快照要求一致）
        try:
            self.framework.router._invalidate_cache()
        except Exception as _exc:
            logger.debug('[register_commands] 捕获异常后按降级路径继续: %s', _exc)
        return True

    def _sync_commands(self, plugin_name: str, commands: list):
        """
        同步命令到数据库
        心跳策略：INSERT ... ON DUPLICATE KEY UPDATE 保持 ID 不变
        保留用户在 Web 端修改的 alias/description/is_active 覆盖（通过 handler_name 匹配回填）
        注意：is_dynamic 标记仅表示命令由插件以 dynamic=True 注册，不影响同步策略
              真正的动态命令（关键词回复）存储在 dynamic_commands 表，不受此处影响
        """
        try:
            # 查询当前数据库中所有命令的用户覆盖（按 handler_name 索引）
            existing_overrides = {}
            try:
                rows = self.db.query(
                    "SELECT handler, alias, description, is_active FROM commands "
                    "WHERE plugin_name = %s",
                    (plugin_name,)
                )
                for r in rows:
                    existing_overrides[r['handler']] = {
                        'alias': r.get('alias'),
                        'description': r.get('description'),
                        # 键缺失/缺列投影 None（debug 引擎、旧库）不覆盖默认启用
                        'is_active': 1 if r.get('is_active') is None else r.get('is_active'),
                    }
            except Exception as e:
                # 读不到旧值就绝不写新值：继续 UPSERT 会用代码默认值覆盖用户在
                # Web 端设置的 alias/description，并把手动禁用的命令重新启用。
                logger.error(
                    f"[{plugin_name}] 读取命令用户覆盖失败，跳过本次同步: {e}")
                return

            # 同一 handler 注册多条 pattern 时，commands 表的唯一键是
            # (plugin_name, handler)，逐条 UPSERT 会让后一条覆盖前一条、触发词静默失效。
            # 按 handler 合并：主 pattern 取第一条，其余作为 alias 参与路由匹配。
            # 正则 pattern 不能塞进 alias（alias 只走简单前缀匹配），跳过并告警。
            if commands:
                commands = _merge_commands_by_handler(plugin_name, commands)

            # INSERT ... ON DUPLICATE KEY UPDATE 保持 ID 不变
            if commands:
                # require_perm 列由 db 迁移添加；极老库可能没有，失败则回退到不含该列的写法
                base_cols = ("plugin_name, pattern, alias, description, "
                             "priority, handler, is_dynamic, require_level, is_active")
                base_upd = ("pattern = VALUES(pattern), alias = VALUES(alias), "
                            "description = VALUES(description), priority = VALUES(priority), "
                            "is_dynamic = VALUES(is_dynamic), require_level = VALUES(require_level), "
                            "is_active = VALUES(is_active)")
                params = []
                for c in commands:
                    handler_name = c['handler_name']
                    override = existing_overrides.get(handler_name, {})
                    # 优先使用用户在 Web 端设置的 alias，否则用代码注册的 alias
                    final_alias = override.get('alias') if override.get('alias') is not None else c.get('alias')
                    final_desc = override.get('description') if override.get('description') is not None else c.get('description')
                    final_active = override.get('is_active', 1)
                    params.append((
                        c['plugin_name'], c['pattern'], final_alias, final_desc,
                        _safe_priority(c.get('priority')), handler_name,
                        c.get('is_dynamic', 0),
                        c.get('require_level', ''), final_active
                    ))

                if self._commands_has_require_perm():
                    sql = (
                        f"INSERT INTO commands ({base_cols}, require_perm) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                        f"ON DUPLICATE KEY UPDATE {base_upd}, "
                        "require_perm = VALUES(require_perm)"
                    )
                    params = [p + ((c.get('require_perm') or ''),)
                              for p, c in zip(params, commands)]
                else:
                    sql = (
                        f"INSERT INTO commands ({base_cols}) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) "
                        f"ON DUPLICATE KEY UPDATE {base_upd}"
                    )
                try:
                    self.db.execute_many(sql, params)
                except Exception as batch_err:
                    # 批量写是一条坏行毁整批（例如某字段超方言上限、编码不可用）。
                    # 降级为逐条写：坏行单独跳过并记日志，其余命令照常注册。
                    logger.warning(
                        f"[{plugin_name}] 批量写入命令失败，降级为逐条隔离: {batch_err}")
                    ok_n = 0
                    for one in params:
                        try:
                            self.db.execute(sql, one)
                            ok_n += 1
                        except Exception as row_err:
                            logger.error(
                                f"[{plugin_name}] 命令写入失败已跳过 "
                                f"pattern={one[1]!r}: {row_err}")
                    logger.info(
                        f"[{plugin_name}] 逐条写入完成: 成功 {ok_n}/{len(params)}")
        except Exception as e:
            logger.error(f"[{plugin_name}] 同步命令失败: {e}")

    def _commands_has_require_perm(self) -> bool:
        """commands 表是否已有 require_perm 列（兼容未执行迁移的极老库）"""
        cached = getattr(self, '_cmd_has_perm_col', None)
        if cached is not None:
            return cached
        try:
            has = self.db.table_has_column('commands', 'require_perm')
        except Exception as e:
            # 瞬时探测失败不能永久缓存 False：否则权限列再也不会写入，
            # 声明了 require_perm 的命令会静默变成无权限要求。本次按列存在
            # 拼 SQL（真没有列时 DB 自身会报错暴露），且不写缓存以便下次重试。
            logger.warning('[_commands_has_require_perm] 列探测失败，本次按列存在处理: %s', e)
            return True
        self._cmd_has_perm_col = has
        return has

    def _sync_tasks(self, plugin_name: str, tasks: list):
        """同步定时任务到数据库和调度器"""
        try:
            # 先移除调度器中的旧任务（避免僵尸残留 + 重复添加报错）
            if self.framework.scheduler is not None:
                self.framework.scheduler.remove_plugin_tasks(plugin_name)

            # 删除旧任务
            self.db.execute(
                "DELETE FROM tasks WHERE plugin_name = %s", (plugin_name,)
            )
            # 插入新任务
            for t in tasks:
                task_id = self.db.insert(
                    "INSERT INTO tasks (plugin_name, cron_expression, handler, description) VALUES (%s,%s,%s,%s)",
                    (t['plugin_name'], t['cron_expression'], t['handler_name'], t['description'])
                )
                t['id'] = task_id
                # 注册到调度器；失败（如 cron 非法）时回滚刚插入的行，
                # 免得面板里看得到任务、调度器里却永远没有对应 job。
                if self.framework.scheduler is not None:
                    if self.framework.scheduler.add_plugin_task(t) is False:
                        self.db.execute(
                            "DELETE FROM tasks WHERE id = %s", (task_id,))

        except Exception as e:
            logger.error(f"[{plugin_name}] 同步任务失败: {e}")

    def is_plugin_active_in_db(self, plugin_name: str) -> bool:
        """
        检查插件在数据库中是否处于「启用」状态
        无记录视为启用（首次发现、尚未写入 plugins 表的插件默认启用）
        """
        try:
            row = self.db.query_one(
                "SELECT is_active FROM plugins WHERE plugin_name = %s", (plugin_name,)
            )
        except Exception as _exc:
            logger.debug('[is_plugin_active_in_db] 捕获异常后按降级路径继续: %s', _exc)
            return True
        if row is None:
            return True
        # 键缺失或缺列投影为 None（如 debug 模拟引擎、旧库未迁移）均视为启用——
        # 与上方"无记录视为启用"语义一致，避免历史数据被误判为禁用。
        v = row.get('is_active')
        if v is None:
            return True
        return bool(v)

    def disable_plugin(self, plugin_name: str):
        """禁用插件：标记 is_active=0 并卸载（终端 disable 命令使用，与 WebUI toggle 同语义）"""
        try:
            self.db.execute(
                "UPDATE plugins SET is_active = 0 WHERE plugin_name = %s", (plugin_name,)
            )
        except Exception as e:
            logger.error(f"[{plugin_name}] 写入禁用状态失败: {e}")
        self.unload_plugin(plugin_name)
        try:
            self.framework.router._invalidate_cache()
        except Exception as _exc:
            logger.debug('[disable_plugin] 捕获异常后按降级路径继续: %s', _exc)

    def enable_plugin(self, plugin_name: str):
        """启用插件：标记 is_active=1 并加载注册（终端 enable 命令使用，与 WebUI toggle 同语义）"""
        try:
            self.db.execute(
                "UPDATE plugins SET is_active = 1 WHERE plugin_name = %s", (plugin_name,)
            )
        except Exception as e:
            logger.error(f"[{plugin_name}] 写入启用状态失败: {e}")
        if self.load_plugin(plugin_name):
            self.register_commands(plugin_name)
            try:
                self.framework.router._invalidate_cache()
            except Exception as _exc:
                logger.debug('[enable_plugin] 捕获异常后按降级路径继续: %s', _exc)
            logger.info(f"[{plugin_name}] 已启用")
        else:
            logger.warning(f"[{plugin_name}] 启用后加载失败（文件可能损坏，将在修复后自动自愈）")

    def load_all(self) -> list:
        """加载所有已发现插件，返回成功列表

        已在数据库中标记为禁用（is_active=0）的插件会被跳过，
        避免「框架重启后仍然加载已禁用插件」的问题。

        加载顺序按 `__plugin_meta__['requires']` 做拓扑排序；依赖未满足的插件
        直接拒绝加载并记录明确原因（不再「先加载再说、半个插件活着」）。
        """
        discovered = self.discover()
        candidates = []
        for name in discovered:
            if not self.is_plugin_active_in_db(name):
                logger.info(f"[{name}] 插件已被禁用（is_active=0），跳过加载")
                continue
            candidates.append(name)

        ordered, problems = self.resolve_load_order(candidates)
        for name, reason in problems.items():
            logger.error(f"[{name}] 依赖未满足，拒绝加载：{reason}"
                         f"（检查 __plugin_meta__['requires'] 或启用被依赖插件）")
            self._record_dep_error(name, reason)

        success = []
        for name in ordered:
            if self.load_plugin(name):
                success.append(name)
        # 启动内存监控
        self._start_memory_monitor()
        return success

    def get_loaded_plugins(self) -> dict[str, dict]:
        """获取已加载插件列表"""
        with self._lock:
            return {
                name: {
                    'meta': info['meta'],
                    'priority': info['priority'],
                    'yaml': info.get('yaml', {}),
                }
                for name, info in self._loaded_plugins.items()
            }

    def get_plugin_module(self, plugin_name: str):
        """获取插件模块引用"""
        with self._lock:
            info = self._loaded_plugins.get(plugin_name)
            return info['module'] if info else None
