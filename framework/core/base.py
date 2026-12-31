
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

"""
框架核心引擎
组装所有模块，启动生命周期（异步模型）

插件化架构：
- 核心壳：插件加载器 + 事件总线 + 消息路由 + ctx + 数据库
- 官方插件：OneBot适配、WebUI、会话管理、定时调度（config 开关控制）
- 用户插件：业务逻辑
"""
import asyncio
import logging
import logging.handlers
import os
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor

from framework import i18n
from framework.blackbox import blackbox as _global_blackbox
from framework.config import load_config
from framework.database.db import init_db
from framework.hooks import HookPoints, HookRegistry
from framework.loader import PluginLoader
from framework.log_broker import FrameworkLogHandler, log_broker
from framework.messaging.event_bus import EventBus
from framework.messaging.protocol import ServiceRegistry
from framework.messaging.router import MessageRouter
from framework.runtime import current_event_id_var
from framework.terminal import TerminalInput, register_builtins, terminal_commands

logger = logging.getLogger('zcbot')


class _EventIdFilter(logging.Filter):
    """把当前事件关联 ID 注入每条日志记录，使同事件的跨模块日志可按 eid 串联。

    contextvars current_event_id_var 由 dispatch._process_event 在事件处理跨度内
    注入；此处只读。handler.filter 会对流经该 handler 的每条记录生效（含非 zcbot
    来源如 apscheduler），因此无需依赖 logger.filter，也保证格式串 %(zcbot_eid)s
    永远有值（无事件上下文时为 ''，不污染正常日志）。
    """

    def filter(self, record):
        record.zcbot_eid = current_event_id_var.get() or ''
        return True


from framework.core.audit_writer import AuditWriter
from framework.core.dispatch import FrameworkDispatchMixin
from framework.core.event_buffer import EventBuffer
from framework.core.runtime import FrameworkRuntimeMixin
from framework.core.stats_writer import AsyncStatsWriter


class Framework(FrameworkDispatchMixin, FrameworkRuntimeMixin):
    """框架核心引擎"""

    def __init__(self, config_path: str = None, role: str = 'standard', ipc_client=None,
                 config: dict = None):
        # 运行角色：standard=单进程（默认）/ core=双进程核心 / host=双进程宿主
        # ipc_client：宿主模式下注入的 IPC 客户端（供 RemoteDatabase 使用）
        self._role = role
        self._ipc_client = ipc_client
        # 记录实际使用的配置文件路径（供 Web API 读写 config.yaml 使用）
        if config_path is None:
            from framework.paths import resolve_config_path
            config_path = resolve_config_path()
        self.config_path = os.path.abspath(config_path)
        # 启动入口已解析好的配置优先复用，避免与门控阶段读到不同时刻的文件内容；
        # 只传路径时仍按原方式加载，保持旧调用方式可用。
        self.config = config if config is not None else load_config(config_path)
        # 语言必须在 __init__ 早期就定下来：framework.initializing / init_done 两条日志
        # 早于 start()，放到 start() 里设置会让这两条退回默认中文
        i18n.set_language(os.environ.get('ZCBOT_LANG')
                          or self.config.get('language')
                          or i18n.DEFAULT_LANG)
        # 内存黑匣子：按 framework.blackbox 配置初始化（默认开，100KB 上限）
        _fw_cfg = self.config.get('framework', {}) or {}
        _bb_cfg = _fw_cfg.get('blackbox', {}) or {}
        _global_blackbox.configure(
            enabled=_bb_cfg.get('enabled', True),
            max_bytes=_bb_cfg.get('max_bytes', 102400),
        )
        # 出站闸门（发送节流 + 失败重试）：配置在此生效，之后可用 PUT /api/config/yaml/outbound 热改
        from framework.messaging.outbound_guard import gate as _out_gate
        _out_gate.configure(self.config.get('outbound'))
        # 数据目录统一迁移（logs / plugins_dat → data/ 下），必须在日志与插件加载前执行
        self._migrate_legacy_data_dirs()
        # 日志合并器实例集（stop() 时统一停掉后台 flush 线程）
        self._log_coalescers = []
        self._setup_logging()

        # 初始化各个模块
        logger.info(i18n.t('framework.initializing'))

        # 服务注册表（官方插件注册自身为核心能力）
        self.services = ServiceRegistry()
        # 多平台接入：每注册一个协议适配器即登记进 drive 表（自动分配稳定 uuid）
        self.services.on_adapter_registered = self._on_adapter_registered

        # 扩展点注册表（内核契约：插件可挂载到几乎每个运行环节）
        self.hooks = HookRegistry(self)

# 数据库：宿主模式下用 RemoteDatabase（经 IPC RPC 到核心进程执行）；否则真实数据库
        if role == 'host' and ipc_client is not None:
            from framework.ipc.remote_db import RemoteDatabase
            self.db = RemoteDatabase(ipc_client)
            logger.info("数据库已切换为 RemoteDatabase（双进程宿主模式，RPC 到核心）")
        else:
            self.db = init_db(self.config['database'])

        # 降级标志：数据库不可用时，框架以 data/db 文件存储（JSON/YAML）运行
        self.db_degraded = bool(getattr(self.db, 'degraded', False))
        # 运行期核心表缺失清单（丢表不补建，只告警；/readyz 会因此不就绪）
        self.schema_incomplete = list(getattr(self.db, 'schema_incomplete', None) or [])
        if self.db_degraded:
            logger.warning(
                "框架处于数据库降级模式：持久化能力受限，使用 data/db 下 JSON/YAML 文件存储"
            )

        # 核心插件配置（core_plugins.yaml）→ core_config 表：文件是权威，
        # 启动时全量覆写并把 id/同步时间回写到 yaml；面板改配置走
        # /api/config/core（写库 + 回写文件）。失败不阻断启动。
        self.core_config_info = {}
        try:
            from framework import core_config_sync as _ccs
            from framework.paths import core_plugins_yaml_path as _cps_path

            if not self.db_degraded and getattr(self.db, 'db_type', '') != 'remote':
                self.core_config_info = _ccs.sync_and_annotate(
                    self.db, _cps_path())
        except Exception as e:
            logger.warning('核心插件配置同步失败（不影响启动）: %s', e)

        # 存储抽象层接入点：当前后端（sqlite/mysql/debug）与调试模式标志。
        # debug = 调试模式（低性能模式）：config 显式配置 database.type: debug，
        # 在本机以 JSON 行集本地模拟 SQL（查询有语义），见 framework/database/storage.py。
        self.storage_mode = getattr(self.db, 'db_type', 'unknown')
        self.db_debug_mode = bool(getattr(self.db, 'debug_mode', False))
        if self.db_debug_mode:
            logger.warning(
                "框架处于调试模式（低性能本地 SQL 模拟，database.type=debug）："
                "SQL 语义可用但性能低、无真实事务，仅限开发调试，生产请用 sqlite/mysql"
            )

        # 自动备份服务：按 database.backup.interval_hours 跑（默认每 6 小时）。
        # 用独立守护线程而非 scheduler：备份可能跑几分钟（几百 MB 的库），
        # 塞进调度器会占住 worker 并受 task_timeout 约束（超时只是不再等待，
        # 线程还在跑，下一轮就会两个线程同时 VACUUM）。
        # 这里只构造不启动 —— start() 里才起线程，避免只构造 Framework 的
        # 测试/工具脚本凭空多出一个后台线程。
        try:
            from framework.database.backup import BackupService
            self.backup_service = BackupService(self)
        except Exception as e:
            self.backup_service = None
            logger.warning("自动备份服务初始化失败（备份功能不可用）: %s", e)

        # 多平台接入：适配器注册表（drive 表 ↔ 稳定 uuid 映射）。
        # 必须在 services.on_adapter_registered 回调设置前建立，回调触发时会用到。
        from framework.messaging.adapter_registry import AdapterRegistry
        self.adapter_registry = AdapterRegistry(self.db, self)

        # 数据库专用线程池
        self._db_executor = ThreadPoolExecutor(
            max_workers=max(8, min(32, (os.cpu_count() or 4) * 2)),
            thread_name_prefix='zcdb',
        )

        # 事件总线：订阅者超时与命令 handler 同口径，防止单个阻塞 handler
        # 冻住整条消息管线。配置 framework.event_handler_timeout，<=0 不限制。
        try:
            _event_handler_timeout = float(
                (self.config.get('framework', {}) or {}).get(
                    'event_handler_timeout', 30.0))
        except (TypeError, ValueError):
            _event_handler_timeout = 30.0
        self.event_bus = EventBus(
            handler_timeout=_event_handler_timeout if _event_handler_timeout > 0 else None)

        # 消息处理链工作流（QQ → 节点链 → 插件集合与顺序）
        from framework.workflow import WorkflowStore
        self.workflow_store = WorkflowStore(self.db)

        # 消息路由器
        self.router = MessageRouter(self)

        # 插件加载器（支持 core_plugins/ + plugins/）
        self.plugin_loader = PluginLoader(
            self._get_plugins_dir(),
            self,
            self._get_plugins_dat_dir()
        )

        # 终端交互
        self.terminal = TerminalInput(self)

        # 本地调试控制台（无 TTY 也能接进运行中的框架；见 framework/console_server.py）
        self.console_server = None
        # 本地回环控制通道（外部进程读取黑匣子；启动收尾时创建）
        self.control_server = None

        # 统计批量写库器
        self.stats_writer = AsyncStatsWriter(self)
        # 操作审计批量写库器（audit_logs 表；消息侧命令执行/拒绝的留痕）
        self.audit = AuditWriter(self)

        # 原始消息处理器注册表
        self._raw_message_handlers = []
        # 后台事件任务引用集
        self._pending_tasks = set()
        # 在途通知任务上限的丢弃告警节流：首次立即报，之后每 60s 一次
        self._pending_cap_dropped = 0
        self._last_pending_warn = 0.0

        # 事件分层缓冲（生产者-消费者：适配器入队即返，后台 worker 异步处理）
        # 配置节 event_queue: maxsize / workers / drain_timeout / buffer
        #  buffer: L1 512KB 内存主缓冲 → sqlite 持久化溢出 → L3 4MB 内存兜底 → 全满告警丢弃
        eq_cfg = self.config.get('event_queue', {}) or {}
        self._event_queue_maxsize = int(eq_cfg.get('maxsize', 2000))
        # 事件并行 worker 数：framework.conventions.event_workers 优先（0=自动=CPU×2），
        # 否则沿用 event_queue.workers（默认 1）。
        _conv = (self.config.get('framework', {}) or {}).get('conventions', {}) or {}
        _fw_workers = int(_conv.get('event_workers', 0) or 0)
        if _fw_workers > 0:
            self._event_workers_count = max(1, _fw_workers)
        else:
            self._event_workers_count = max(1, int(eq_cfg.get('workers', 1)))
        self._event_drain_timeout = float(eq_cfg.get('drain_timeout', 5))
        from framework.config import get_home
        self._event_buffer = EventBuffer(eq_cfg, os.path.join(get_home(), 'data'))
        self._event_workers = []   # worker task 引用集（start() 填充）
        # 会话分片并行（event_queue.workers > 1 时启用）：单一分发器从缓冲取事件、
        # 盖内部唯一代号 _seq（0~9_999_999 轮转）后按会话键投入对应 worker 队列；
        # 同群/同用户事件保序，跨会话并行。workers=1 时为 None，worker 直连缓冲。
        self._shard_queues = None
        self._event_distributor_task = None
        self._event_seq = 0

        # 群成员同步批量写库队列（notice 高频时合并落库，避免每条 to_thread + 单条 SQL）
        self._member_sync_queue = asyncio.Queue(maxsize=20000)
        self._member_sync_dropped = 0
        self._member_sync_invalid = 0   # 身份键非法被丢弃的 notice 数
        self._member_sync_last_drop_warn = 0.0
        self._member_sync_task = None
        self._member_sync_interval = float(
            (self.config.get('event_queue', {}) or {}).get('member_sync_interval', 2))

        # 心跳参数
        self._heartbeat_interval = self.config.get('plugin', {}).get('heartbeat_interval', 60)
        self._heartbeat_task = None
        self._running = False
        self.loop = None
        # 双进程核心进程注入的 IPC 服务端（供终端把宿主侧命令转发过去）
        self.ipc_server = None

        # 内存看门狗参数
        mem_cfg = self.config.get('memory', {})
        self._memory_limit_mb = mem_cfg.get('limit_mb', 120)
        self._memory_check_interval = mem_cfg.get('check_interval', 30)
        self._memory_watchdog_task = None

        # 启动时间
        import time
        self._start_time = time.time()

        # 启动就绪标记（start(wait_ready=False) 异步加载插件时，可 await wait_ready 等待就绪）
        self._ready = False
        self._ready_event = asyncio.Event()
        # 启动降级原因：预热/扩展点失败不致命（进程继续运行），但不得报就绪
        self.startup_degraded: list[str] = []
        self._startup_load_task = None

        # 适配器层（adapt/）：config.adapters 段非空时才创建管理器，空则保持 None，
        # 旧 core_plugins 适配器行为逐字节不变。生命周期在 _finalize_startup / stop 中。
        self.adapter_manager = None

        logger.info(i18n.t('framework.init_done'))

    # ── 多平台接入：适配器自动登记 + 插件↔适配器绑定 ──

    def _on_adapter_registered(self, adapter):
        """ServiceRegistry 回调：把刚注册的协议适配器登记进 drive 表。"""
        try:
            key = adapter._connection_id()
            kind = type(adapter).__name__
            self_id = getattr(adapter, '_self_id', None) or getattr(adapter, 'app_id', None)
            uuid_val = self.adapter_registry.ensure(key, kind=kind, self_id=self_id)
            if uuid_val:
                # 把 uuid 挂到适配器实例上，供调试/路由快速取用
                try:
                    adapter._drive_uuid = uuid_val
                except Exception as _exc:
                    logger.debug('适配器不支持挂载 _drive_uuid（可能有 __slots__）: %s', _exc)
                logger.info(
                    f"多平台接入：适配器 [{key}] 已登记（uuid={uuid_val[:8]}…）")
        except Exception as e:
            logger.warning(f"多平台接入：适配器登记失败: {e}")

    def multi_platform_namespace(self) -> bool:
        """multi_platform.namespace 是否开启（默认 False=裸号，旧行为）。"""
        try:
            return bool((self.config.get('multi_platform') or {}).get('namespace', False))
        except Exception as _exc:
            logger.debug('读取 multi_platform.namespace 失败，按关闭处理: %s', _exc)
            return False

    def adapter_plugin_allowed(self, plugin_name: str, adapter_key: str) -> bool:
        """双向绑定判定：该适配器下的事件是否允许交给 plugin_name 处理。

        判定（任一不满足即拒绝）：
          - 适配器白名单（配置）：config[adapter_key].plugins 非空且 plugin_name 不在其中 → 拒绝；
          - 插件声明适配的适配器：__plugin_meta__['adapters'] 非空且 adapter_key 不在其中 → 拒绝。
        两者都为空（未配置）时视为「全部允许」。
        """
        # 1) 适配器白名单（config[adapter_key].plugins）
        try:
            whitelist = (self.config.get(adapter_key) or {}).get('plugins') or []
        except Exception as _exc:
            logger.debug('读取适配器插件白名单失败，按空处理: %s', _exc)
            whitelist = []
        if whitelist and plugin_name not in whitelist:
            return False
        # 2) 插件声明适配的适配器（插件 __plugin_meta__['adapters']）
        #    必须走单插件 O(1) 查询：本方法在路由热路径上按「每消息 × 每插件」
        #    调用，get_loaded_plugins() 会重建全量插件字典（O(插件数)），
        #    叠加路由循环会退化成 O(插件数²)/消息。
        #    另外 loader 的 meta 是白名单归一化结果（只留 name/version/…），
        #    并不保留 adapters 这类自定义键，故直接读插件模块自身的声明。
        try:
            module = self.plugin_loader.get_plugin_module(plugin_name)
            meta = getattr(module, '__plugin_meta__', None) or {}
            padapters = meta.get('adapters') or []
        except Exception as _exc:
            logger.debug('读取插件适配器声明失败，按空处理: %s', _exc)
            padapters = []
        if padapters and adapter_key not in padapters:
            return False
        return True

    def _format_uptime(self):
        """格式化运行时间"""
        import time
        seconds = time.time() - self._start_time if hasattr(self, '_start_time') else 0
        days = int(seconds // 86400)
        hours = int((seconds % 86400) // 3600)
        mins = int((seconds % 3600) // 60)
        secs = int(seconds % 60)
        parts = []
        if days > 0:
            parts.append(f"{days}天")
        if hours > 0:
            parts.append(f"{hours}小时")
        if mins > 0:
            parts.append(f"{mins}分钟")
        if secs > 0 or not parts:
            parts.append(f"{secs}秒")
        return "".join(parts)
    @property
    def api_caller(self):
        return self.services.get('api_caller')
    @property
    def protocol_adapter(self):
        """当前主协议接入端（services['protocol_adapter']）"""
        primary = self.services.get('protocol_adapter')
        return primary if primary is not None and hasattr(primary, 'get_connected_bots') else None
    @property
    def ws_server(self):
        """兼容旧调用：优先取接入端自报的 ws_server，否则回落服务注册表"""
        primary = self.services.get('protocol_adapter')
        ws = getattr(primary, 'ws_server', None)
        if ws is not None:
            return ws
        return self.services.get('ws_server')
    @property
    def scheduler(self):
        return self.services.get('scheduler')
    @property
    def web_server(self):
        return self.services.get('web_server')

    def _migrate_legacy_data_dirs(self):
        """
        数据目录统一迁移：将旧版分散在项目根的 logs/、plugins_dat/ 迁移到 data/ 下。
        仅当目标目录不存在时执行一次，避免覆盖新数据。
        """
        from framework.config import get_home
        project_root = get_home()
        data_dir = os.path.join(project_root, 'data')
        os.makedirs(data_dir, exist_ok=True)

        for old_name, new_name in (('logs', 'logs'), ('plugins_dat', 'plugins_dat')):
            old_path = os.path.join(project_root, old_name)
            new_path = os.path.join(data_dir, new_name)
            if os.path.isdir(old_path) and not os.path.exists(new_path):
                try:
                    shutil.move(old_path, new_path)
                    logger.info(f"数据目录迁移: {old_path} → {new_path}")
                except Exception as e:
                    logger.warning(f"数据目录迁移失败 [{old_name}]: {e}")
        # 旧位置若只剩空壳（目标 data/ 下已有同名目录、旧目录搬迁后无内容），
        # 清掉残留空目录，避免用户看到根目录下的空 plugins/ logs/ plugins_dat/
        try:
            from framework.paths import cleanup_empty_legacy_dirs
            removed = cleanup_empty_legacy_dirs(project_root)
            if removed:
                logger.info("已清理残留空目录: %s", ", ".join(removed))
        except Exception as e:
            logger.debug("清理残留空目录失败: %s", e)

    def _setup_logging(self):
        """配置日志（统一存放于 data/logs/ 下）"""
        from framework.config import get_home
        project_root = get_home()
        log_level = self.config.get('log', {}).get('level', 'INFO')

        # 日志文件路径：优先配置 log.file，默认 data/logs/zcbot.log
        log_file = self.config.get('log', {}).get('file') or os.path.join('data', 'logs', 'zcbot.log')
        if not os.path.isabs(log_file):
            log_file = os.path.join(project_root, log_file)
        log_file = os.path.abspath(log_file)
        os.makedirs(os.path.dirname(log_file), exist_ok=True)

        # 控制台日志
        console = logging.StreamHandler(sys.stdout)
        console.setFormatter(logging.Formatter(
            '[%(asctime)s] %(levelname)s%(zcbot_eid)s %(message)s',
            datefmt='%H:%M:%S'
        ))

        # 文件日志（按大小轮转，保留历史，不手动删除旧日志）
        file_handler = logging.handlers.RotatingFileHandler(
            log_file,
            maxBytes=10 * 1024 * 1024,  # 10MB
            backupCount=5,
            encoding='utf-8',
            delay=True  # 延迟打开文件，避免初始化时文件锁问题
        )
        file_handler.setFormatter(logging.Formatter(
            '[%(asctime)s] %(levelname)s [%(name)s]%(zcbot_eid)s %(message)s'
        ))

        root = logging.getLogger()
        root.setLevel(getattr(logging, log_level.upper(), logging.INFO))
        root.addHandler(console)
        root.addHandler(file_handler)

        # 桥接框架日志到 LogBroker
        root.addHandler(FrameworkLogHandler(log_broker))

        # 事件关联 ID 注入：每条日志记录带当前事件 eid（handler.filter 对全部来源生效）
        _eid_filter = _EventIdFilter()
        for _h in root.handlers:
            _h.addFilter(_eid_filter)

        # 结构化日志：log.format=json 时控制台与文件改为 JSON Lines。
        # 桥接 handler 自带格式化，不会被替换（否则后台日志页会显示成 JSON 字符串）。
        try:
            from framework import jsonlog
            _fmt = jsonlog.apply_format(self.config.get('log', {}).get('format', 'text'))
            if _fmt == jsonlog.FORMAT_JSON:
                logger.info("日志输出格式: JSON Lines（log.format=json）")
        except Exception as e:
            logger.warning(f"日志格式设置失败，保持文本格式: {e}")

        # 日志合并（自动止刷屏）：对归一化后相同的 WARNING+ 日志在滑动窗口内合并计数，
        # 只发首条、窗口到期再发一条「该错误重复 N 次」汇总；INFO/DEBUG 不参与合并。
        # 高并发下同一错误被每条消息/连接重复触发，不合并会直接刷爆日志文件与 WebUI。
        log_cfg = self.config.get('log', {})
        if log_cfg.get('coalesce', True):
            from framework.coalesce_log import LogCoalescer
            lvl_name = str(log_cfg.get('coalesce_level', 'WARNING')).upper()
            lvl = getattr(logging, lvl_name, logging.WARNING)
            coalescer = LogCoalescer(
                window=float(log_cfg.get('coalesce_window', 10)),
                min_level=lvl,
            )
            # 纳入框架生命周期：stop() 时统一停止后台 flush 线程
            self._log_coalescers.append(coalescer)
            # 挂在每个下游 handler 上（logging 的 logger.filter 不会作用于 ancestor，
            # 只有 handler.filter 会对流经的每条记录生效）；同一 record 实例经多个 handler
            # 时由合并器内部缓存决策，保证 console / 文件 / WebUI 三端一致。
            for _h in root.handlers:
                _h.addFilter(coalescer)
            logger.info(
                f"[日志] 已启用日志合并（窗口 {coalescer.window:.0f}s，级别 >= {lvl_name}）："
                f"高并发重复错误将自动汇总，防止刷屏"
            )

        # 降低第三方库日志级别
        logging.getLogger('apscheduler').setLevel(logging.WARNING)
        logging.getLogger('websocket').setLevel(logging.WARNING)

    def _get_plugins_dir(self) -> str:
        """用户插件代码目录：新布局 <home>/data/plugins，旧布局 <home>/plugins。

        ``plugin.dir`` 的相对路径以**状态目录**为基准（``plugins`` = ``data/plugins``），
        旧根目录存在同名目录时回退兼容；解析细节见 ``framework.paths``。
        """
        from framework.paths import resolve_user_plugins_dir
        plugin_dir = self.config.get('plugin', {}).get('dir', '')
        return resolve_user_plugins_dir(plugin_dir)

    def _get_core_plugins_dir(self) -> str:
        """内核自带插件目录（代码资产，非可写状态），统一走 framework.paths。"""
        from framework.paths import core_plugins_dir
        return core_plugins_dir()

    def _get_plugins_dat_dir(self) -> str:
        """插件数据/配置目录（始终在 data/ 下），统一走 framework.paths。"""
        from framework.config import get_home
        from framework.paths import plugins_dat_dir
        dat_dir = self.config.get('plugin', {}).get('dat_dir', '')
        if dat_dir:
            if os.path.isabs(dat_dir):
                return dat_dir
            return os.path.join(get_home(), dat_dir)
        return plugins_dat_dir()

    async def start(self, wait_ready: bool = True):
        """启动框架（异步）

        wait_ready=True ：等待核心/用户插件全部加载完成、路由表预热后才返回
                         （默认，保持原同步启动行为）。
        wait_ready=False：立即返回，不等待插件加载；核心/用户插件加载与路由
                         预热在后台异步执行（事件队列/心跳/终端等基础服务
                         已先就绪），可后续 await self.wait_ready(timeout=...)
                         等待全部就绪。
        """
        self.loop = asyncio.get_running_loop()
        self._running = True

        logger.info("=" * 50)
        logger.info(i18n.t('framework.starting'))
        logger.info("=" * 50)

        # 安全提示
        self._warn_insecure_config()

        # 遥测（默认关闭；开启时创建后台周期任务，不影响启动耗时）
        try:
            from framework import telemetry
            telemetry.start(self)
        except Exception as e:
            logger.debug('遥测启动失败: %s', e)

        # 1. 启动路由表周期刷新任务（首次预热在插件加载完成后进行）
        self.router.start(self.loop)

        # 2. 启动事件队列消费者。workers=1 → worker 直连事件缓冲（零额外开销）；
        #    workers>1 → 按会话分片并行（同群/同用户事件保序、跨会话并行处理）
        if self._event_workers_count > 1:
            self._shard_queues = [
                asyncio.Queue(maxsize=max(64, self._event_queue_maxsize))
                for _ in range(self._event_workers_count)]
            self._event_distributor_task = asyncio.create_task(
                self._event_distributor_loop(), name="event-distributor")
        for i in range(self._event_workers_count):
            self._event_workers.append(
                asyncio.create_task(
                    self._event_worker_loop(i), name=f"event-worker-{i}")
            )

        # 2.5 启动 L4 写缓冲后台 flush 任务（事件溢出层批量落 L2 的驱动）
        try:
            self._event_buffer.start_l4(self.loop)
        except Exception as e:
            logger.warning(f"L4 写缓冲 flush 任务启动失败（事件溢出将直写 L2）: {e}")

        # 3. 启动统计批量写库器 + 操作审计写库器
        self.stats_writer.start()
        try:
            self.audit.start()
        except Exception as e:
            logger.warning(f"操作审计写库器启动失败（审计记录将不入库）: {e}")

        # 4. 启动群成员同步批量写库任务
        self._member_sync_task = asyncio.create_task(
            self._member_sync_loop(), name="member-sync")

        # 5. 启动心跳
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop(), name="heartbeat")

        # 6. 启动内存看门狗
        self._memory_watchdog_task = asyncio.create_task(
            self._memory_watchdog_loop(), name="memory-watchdog"
        )

        # 7. 终端命令注册（核心/宿主两个进程都注册，命令绑定到本进程的 fw，供跨进程转发执行）；
        #    交互输入只在非宿主进程启动（宿主子进程无交互 stdin，避免与核心抢控制台）
        register_builtins(self)
        if getattr(self, '_role', 'standard') != 'host':
            self.terminal.start()
        self.start_console_server()
        # 7.2 WebSocket 交互终端（真 PTY）。独立于 waitress 的 WS 服务，
        # 只绑回环；失败只告警，不影响框架主流程。
        if getattr(self, '_role', 'standard') != 'host':
            self._start_ws_terminal()

        # 7.5 自动备份线程。宿主进程跳过：双进程模式下库在另一侧，
        #     两个进程各备一份会互相抢 VACUUM 且浪费磁盘。
        if getattr(self, '_role', 'standard') != 'host':
            try:
                svc = getattr(self, 'backup_service', None)
                if svc is not None:
                    svc.start()
            except Exception as e:
                logger.warning("自动备份线程启动失败（不影响主流程）: %s", e)

        # 8. 插件加载：wait_ready=True 同步等待（原行为）；False 后台异步执行不阻塞启动
        if wait_ready:
            try:
                loaded = await asyncio.to_thread(self._load_plugins_sync)
                await self._finalize_startup(loaded)
            except BaseException:
                # 插件加载/收尾失败时不能留下已起的后台任务与半启动标记；
                # 清理失败不得掩盖原始异常。
                try:
                    await self.stop()
                except BaseException as cleanup_exc:
                    logger.warning(f"启动失败后清理异常: {cleanup_exc}")
                raise
        else:
            self._startup_load_task = asyncio.create_task(
                self._background_startup_load(), name="startup-plugin-load")
            logger.info(
                "异步启动模式：插件加载已在后台执行，"
                "可 await framework.wait_ready() 等待全部就绪")

    def _load_plugins_sync(self) -> list:
        """同步加载全部插件（core_plugins + 用户插件 + 依赖自愈 + register）。

        独立成同步函数，供 start(wait_ready=False) 放入后台线程执行，
        避免长时间 import/register 阻塞事件循环与启动返回。
        """
        import time
        t0 = time.perf_counter()

        # 0. 启动期插件预检：整目录扫一遍同步阻塞 / 同步等待 / 同步退出写法。
        #    只写日志不阻断（拦截由 plugins.source_scan.mode=block 决定），
        #    放在加载之前，插件 import 卡住时日志里已经有线索。
        try:
            from framework.loader import plugin_preflight
            plugin_preflight.run(self.config)
        except Exception as e:
            logger.debug('插件预检未执行: %s', e)

        # 1. 加载官方插件（core_plugins/）— 必须最先加载，提供基础服务
        self._load_core_plugins()
        # WebUI 未启用时补一个零 Flask 依赖的轻量探针，保持 /healthz /readyz /metrics 可用
        self.ensure_lightweight_probe()
        t_core = time.perf_counter()

        # 2. 确保 plugins_dat 目录存在
        os.makedirs(self.plugin_loader.plugins_dat_dir, exist_ok=True)
        self.plugin_loader.migrate_legacy_configs()

        # 3. 加载用户插件（plugins/）
        loaded = self.plugin_loader.load_all()
        logger.info(f"已加载 {len(loaded)} 个用户插件: {loaded}")
        t_user = time.perf_counter()

        # 4. 插件依赖自愈
        self._auto_heal_plugin_deps()
        if hasattr(self.plugin_loader, '_missing_deps'):
            with self.plugin_loader._lock:
                healed_candidates = list(self.plugin_loader._missing_deps.keys())
            for plugin_name in healed_candidates:
                if plugin_name not in loaded and self.plugin_loader.is_plugin_active_in_db(plugin_name):
                    if self.plugin_loader.load_plugin(plugin_name):
                        loaded.append(plugin_name)
            if loaded:
                logger.info(f"自愈后共加载 {len(loaded)} 个插件: {loaded}")
        t_heal = time.perf_counter()

        # 5. 对每个已加载的插件执行 register
        for plugin_name in loaded:
            self.plugin_loader.register_commands(plugin_name)
        t_reg = time.perf_counter()

        logger.info(
            f"插件加载耗时: core {t_core - t0:.2f}s / user {t_user - t_core:.2f}s "
            f"/ 自愈 {t_heal - t_user:.2f}s / register {t_reg - t_heal:.2f}s / 合计 {t_reg - t0:.2f}s")
        return loaded

    async def _finalize_startup(self, loaded: list):
        """插件加载完成后收尾：路由预热 + 系统事件 + 启动扩展点 + 置就绪标记"""
        # 0. 适配器层（adapt/）：config.adapters 段非空时按实例启动。
        #    插件已加载完毕（旧 core_plugins 适配器可能已注册 protocol_adapter），
        #    新层只按 adapter:<id> 注册，不覆盖单键；空配置时零行为改变。
        try:
            from adapt.manager import bootstrap as _adapt_bootstrap

            mgr = _adapt_bootstrap(self, self.config)
            if mgr is not None:
                self.adapter_manager = mgr
                await mgr.load_all()
        except Exception as e:
            reason = f'适配器层启动失败: {e}'
            logger.exception(reason)
            self.startup_degraded.append(reason)

        # 0.5 版本拉取检查（只读）：开机拉一次 + 周期拉，日志/控制台打印，不更新代码
        try:
            from framework import version_check as _vc

            _vc.start(self.config)
        except Exception as e:
            logger.debug('[版本检查] 启动失败（不影响框架）: %s', e)

        # 1. 路由表预热（重建热路径内存快照）
        try:
            await asyncio.to_thread(self.router._rebuild_routes)
        except Exception as e:
            reason = f"路由表预热失败: {e}"
            logger.error(reason)
            self.startup_degraded.append(reason)

        # 2. 触发系统事件
        await self.event_bus.aemit('system.plugin.loaded', {'plugins': loaded})

        # 3. 触发启动扩展点（插件可在此预热/注册后台任务/挂载资源）
        try:
            await self.hooks.trigger_async(HookPoints.LIFECYCLE_STARTUP)
        except Exception as e:
            reason = f"启动扩展点异常: {e}"
            logger.exception(reason)
            self.startup_degraded.append(reason)

        # 4. 就绪标记：降级时不报就绪，但仍唤醒等待方使其立即拿到 False
        self._ready = not self.startup_degraded
        self._ready_event.set()
        import time
        logger.info(i18n.t('framework.started',
                           elapsed="%.2f" % (time.time() - self._start_time)))

        # 5. 启动本地控制通道。插件加载与路由预热已结束，此时对外提供黑匣子现场。
        await self._start_control_channel()

    async def _background_startup_load(self):
        """异步启动模式的后台插件加载任务"""
        try:
            loaded = await asyncio.to_thread(self._load_plugins_sync)
            await self._finalize_startup(loaded)
        except asyncio.CancelledError:
            logger.warning("后台插件加载被取消（框架停机）")
            raise
        except Exception as e:
            logger.exception(f"后台插件加载异常: {e}")
            self.startup_degraded.append(f"后台插件加载异常: {e}")
            self._ready = False
            self._ready_event.set()  # 唤醒 wait_ready，避免等待方永久挂起

    async def wait_ready(self, timeout: float | None = None) -> bool:
        """等待框架完全就绪（插件加载 + 路由预热完成）。

        start(wait_ready=False) 后调用；timeout 为 None 时无限等待。
        返回 True 表示就绪，False 表示超时、后台加载失败或启动降级
        （原因见 startup_degraded）。
        """
        if self._ready and not self.startup_degraded:
            return True
        try:
            await asyncio.wait_for(self._ready_event.wait(), timeout)
        except TimeoutError:
            return False
        return self._ready and not self.startup_degraded

    async def terminal_exec(self, name: str, args: str = '') -> str:
        """执行一条终端命令并捕获其输出（供双进程另一侧经 IPC 调用）。

        终端命令 handler 用 print 输出；这里把 stdout 重定向后把文本回传，
        让核心进程的终端能展示宿主侧命令（plugins / tasks 等）的真实结果。
        """
        import contextlib
        import io
        handler = terminal_commands.get(name)
        if handler is None:
            return f"未知命令: {name}"
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                if asyncio.iscoroutinefunction(handler):
                    await handler(args)
                else:
                    await asyncio.to_thread(handler, args)
        except Exception as e:
            logger.debug('[terminal_exec] 捕获异常后按降级路径继续: %s', e)
            return f"命令 [{name}] 执行失败: {e}"
        out = buf.getvalue()
        return out if out.strip() else f"[{name}] 已执行"

    def _start_ws_terminal(self):
        """启动 WebSocket 交互终端（真 PTY），失败不影响框架。"""
        try:
            from framework.terminal import ws_terminal
            cfg = (self.config.get('console') or {})
            if cfg.get('ws_terminal', True) is False:
                logger.info('WebSocket 交互终端已禁用（console.ws_terminal: false）')
                return
            # 浏览器要直连这个端口，必须固定并放行防火墙；默认 18082。
            # 传 0 则由系统分配（适合本机单用户测试，外网访问需自行反代）。
            try:
                ws_port = int(cfg.get('ws_terminal_port', 18082) or 0)
            except (TypeError, ValueError):
                ws_port = 18082
            # 绑定地址可配：默认 0.0.0.0 保持旧行为（浏览器直连 + 远程面板），
            # 只想本机用时设 console.ws_terminal_host: 127.0.0.1。
            ws_host = str(cfg.get('ws_terminal_host') or '0.0.0.0').strip() or '0.0.0.0'
            host, port = ws_terminal.start(host=ws_host, port=ws_port)
            logger.info(f'WebSocket 交互终端已就绪: {ws_terminal.public_url()}'
                        f'（一次性票据经 POST /api/terminal/ws-ticket 签发）')
            if ws_host in ('0.0.0.0', '::'):
                logger.warning(
                    'WebSocket 交互终端监听 %s:%s，非本机也可尝试连接（仅凭一次性票据'
                    '拦截）。若只在本机使用，建议设 console.ws_terminal_host: 127.0.0.1，'
                    '或在防火墙/安全组放行前先确认这是有意暴露。', ws_host, port)
        except Exception as exc:
            logger.warning(f'WebSocket 交互终端启动失败（不影响主流程）: {exc}')

    def start_console_server(self):
        """启动本地调试控制台（端口 + 超长 token 自动生成并存入数据库）。

        systemd 等无 TTY 场景下，本地执行 `python startup.py attach` 即可接入，
        无需重启。由 config.yaml 的 console 段控制（默认开启、仅回环地址）。
        """
        cfg = self.config.get('console', {}) or {}
        if cfg.get('enabled', True) is False:
            logger.info("调试控制台已禁用（console.enabled: false）")
            return None
        try:
            from framework.console_server import ConsoleServer
            self.console_server = ConsoleServer(
                self,
                host=str(cfg.get('host', '127.0.0.1') or '127.0.0.1'),
                port=int(cfg.get('port', 0) or 0),
                token_bits=int(cfg.get('token_bits', 16384) or 16384),
                backlog=int(cfg.get('backlog', 8) or 8),
                read_timeout=int(cfg.get('read_timeout', 3600) or 3600))
            self.console_server.start()
        except Exception as e:
            logger.warning(f"调试控制台启动异常: {e}")
            self.console_server = None
        return self.console_server

    async def _start_control_channel(self):
        """启动本地控制通道；失败只告警，不影响框架主流程。"""
        fw_cfg = self.config.get('framework', {}) or {}
        cfg = fw_cfg.get('control', {}) or {}
        if cfg.get('enabled', True) is False:
            logger.info('本地控制通道已禁用（framework.control.enabled: false）')
            return None
        try:
            from framework.control.server import start_control
            from framework.paths import state_dir

            self.control_server = await start_control(
                state_dir=state_dir(), cfg=cfg)
        except Exception as exc:
            logger.warning('本地控制通道启动失败（不影响主流程）: %s', exc)
            self.control_server = None
        return self.control_server

    def build_ssl_context(self):
        """构建服务端 SSLContext（Web HTTPS 与 OneBot WSS 共用 config['ssl']）。

        cert/key 支持绝对路径或相对基准目录（由 framework.paths 统一解析，
        新布局下 config.yaml 位于 <ZCBOT_HOME>/data/）；生产建议用绝对路径。
        未启用 ssl 时返回 None；已启用但证书缺失会抛异常（调用方负责降级/报错）。
        """
        from framework.tls import build_server_ssl_context
        return build_server_ssl_context(
            self.config.get('ssl', {}), os.path.dirname(self.config_path))

    async def stop(self):
        """停止框架（异步）"""
        logger.info(i18n.t('framework.stopping'))
        self._running = False

        # 控制通道先停：确保正常退出时删除 control.json。
        if getattr(self, 'control_server', None) is not None:
            try:
                await self.control_server.stop()
            except Exception as exc:
                logger.debug('本地控制通道停止异常: %s', exc)
            self.control_server = None

        # 先停备份线程：它可能正在 VACUUM/压缩，晚停会跟库关闭抢文件句柄。
        try:
            svc = getattr(self, 'backup_service', None)
            if svc is not None:
                svc.stop(timeout=5.0)
        except Exception as e:
            logger.debug("自动备份线程停止异常: %s", e)

        # 取消异步启动模式下仍在进行的后台插件加载任务
        if self._startup_load_task:
            self._startup_load_task.cancel()
            try:
                await self._startup_load_task
            except (asyncio.CancelledError, Exception) as _exc:
                logger.debug('退出时等待插件异步加载任务结束: %s', _exc)
            self._startup_load_task = None

        # 触发关闭扩展点（插件可在此释放资源/落盘/断开外部连接）
        try:
            await self.hooks.trigger_async(HookPoints.LIFECYCLE_SHUTDOWN)
        except Exception as e:
            logger.warning(f"关闭扩展点异常: {e}")

        # 停止版本拉取检查的后台任务
        try:
            from framework import version_check as _vc

            await _vc.stop()
        except Exception as e:
            logger.debug('[版本检查] 停止异常: %s', e)

        # 关闭适配器层（adapt/）：停掉每个实例的连接，注销 adapter:<id> 服务
        if self.adapter_manager is not None:
            try:
                await self.adapter_manager.shutdown()
            except Exception as e:
                logger.warning(f'适配器层关闭异常: {e}')
            self.adapter_manager = None

        # 停止终端交互
        try:
            await asyncio.to_thread(self.terminal.stop)
        except Exception as e:
            logger.debug(f"终端交互停止异常: {e}")
        if getattr(self, 'console_server', None) is not None:
            try:
                # 控制台 stop() 内部要 join accept 线程（最多 5s）。
                # 在事件循环线程里直接调会把整个框架冻住，
                # 看门狗就会打「阻塞约 4.8s」——而那时其实正在正常退出。
                await asyncio.to_thread(self.console_server.stop)
            except Exception as _exc:
                logger.warning('控制台服务停止失败（线程可能未释放）: %s', _exc)
            self.console_server = None

        # 停止 L4 写缓冲后台任务并收尾 flush（先于事件缓冲排空，确保 L4 残留落 L2）
        try:
            await self._event_buffer.stop_l4()
        except Exception as e:
            logger.warning(f"L4 写缓冲停止异常: {e}")

        # 停止事件缓冲消费者（限时排空三层缓冲，超时丢弃并取消 worker）。
        # 分片模式下 wait_drained 的统一在途计数已覆盖分片在途事件（worker 处理完
        # 才 task_done），返回后分片队列必空，此时才取消分发器与 worker。
        if self._event_workers:
            if not await self._event_buffer.wait_drained(self._event_drain_timeout):
                logger.warning(
                    f"事件缓冲排空超时，丢弃剩余 "
                    f"L1={self._event_buffer.stats()['l1_items']}条 "
                    f"sqlite={self._event_buffer.sqlite_count()}条")
            if self._event_distributor_task is not None:
                self._event_distributor_task.cancel()
            for w in self._event_workers:
                w.cancel()
            cancel_tasks = list(self._event_workers)
            if self._event_distributor_task is not None:
                cancel_tasks.append(self._event_distributor_task)
            await asyncio.gather(*cancel_tasks, return_exceptions=True)
            self._event_workers = []
            self._event_distributor_task = None
            self._shard_queues = None
            self._event_buffer.close()

        # 停止统计批量写库器
        try:
            await self.stats_writer.stop()
        except Exception as e:
            logger.warning(f"统计写库器停止异常: {e}")

        # 停止操作审计写库器（先 flush 再退，停机前的操作不能丢）
        try:
            await self.audit.stop()
        except Exception as e:
            logger.warning(f"审计写库器停止异常: {e}")

        # 停止群成员同步批量写库任务（最后一次 flush 收尾）
        if self._member_sync_task:
            self._member_sync_task.cancel()
            try:
                await self._member_sync_task
            except (asyncio.CancelledError, Exception) as _exc:
                logger.debug('退出时等待群成员同步任务结束: %s', _exc)
            self._member_sync_task = None
        try:
            await asyncio.to_thread(self._flush_member_sync)
        except Exception as e:
            logger.warning(f"群成员同步收尾落库异常: {e}")

        # 停止路由表刷新任务
        try:
            await self.router.stop()
        except Exception as e:
            logger.warning(f"路由表刷新任务停止异常: {e}")

        # 停止插件心跳任务
        if self._heartbeat_task:
            self._heartbeat_task.cancel()
            try:
                await self._heartbeat_task
            except (asyncio.CancelledError, Exception) as _exc:
                logger.debug('退出时等待心跳任务结束: %s', _exc)
            self._heartbeat_task = None

        # 停止内存看门狗
        if self._memory_watchdog_task:
            self._memory_watchdog_task.cancel()
            try:
                await self._memory_watchdog_task
            except (asyncio.CancelledError, Exception) as _exc:
                logger.debug('退出时等待内存看门狗结束: %s', _exc)
            self._memory_watchdog_task = None

        # 停止插件加载器的内存监控线程（旧实现停机后线程仍活着并继续打告警）
        try:
            await asyncio.to_thread(self.plugin_loader._stop_memory_monitor)
        except Exception as e:
            logger.warning(f"插件内存监控线程停止异常: {e}")

        # 停止官方插件（通过服务注册表；协议接入端优先，兼容旧 ws_server 键）
        for name in ('protocol_adapter', 'ws_server', 'web_server', 'probe_server', 'scheduler'):
            svc = self.services.get(name)
            if svc is not None:
                try:
                    if asyncio.iscoroutinefunction(svc.stop):
                        await svc.stop()
                    else:
                        # 同步 stop 内部普遍 join 服务线程（webserver 是 5s），
                        # 直接在循环里调 = 退出时白卡 5 秒，故挪到线程里等。
                        await asyncio.to_thread(svc.stop)
                except Exception as e:
                    logger.warning(f"服务 [{name}] 停止异常: {e}")

        # 关闭数据库专用线程池
        try:
            self._db_executor.shutdown(wait=False)
        except Exception as e:
            logger.warning(f"数据库线程池关闭异常: {e}")

        # 回收插件共享异步线程池（审计 D-4-4）：否则卡住的任务会拖住 atexit
        try:
            from framework.ctx.base import shutdown_async_executor
            shutdown_async_executor()
        except Exception as e:
            logger.warning(f"插件异步线程池关闭异常: {e}")

        # 真正关闭连接池。运行期任何地方调 db.close() 都只释放本线程连接
        # （防止插件误调把全进程的库关掉），池只能由停机路径显式 shutdown。
        try:
            closer = getattr(self.db, 'shutdown', None)
            if callable(closer):
                closer()
        except Exception as e:
            logger.warning(f"数据库连接池关闭异常: {e}")

        # 触发系统事件
        await self.event_bus.aemit('system.plugin.unloaded', {})

        # 停止日志合并器后台 flush 线程（置信号 → 唤醒 → 有限等待退出；
        # 合并决策不受影响，停止后仅缺少周期性兜底汇总）
        for coalescer in getattr(self, '_log_coalescers', None) or []:
            try:
                coalescer.stop()
            except Exception as e:
                logger.warning(f"日志合并器停止异常: {e}")

        logger.info(i18n.t('framework.stopped'))
