"""
定时任务调度器（唯一权威实现）
基于 APScheduler AsyncIOScheduler 实现 cron 任务调度

执行模型（v1.19.0 起与命令 handler 对齐，两条路径同一套标准）：
- async def handler：在当前事件循环 await，受 `scheduler.task_timeout` 约束；
- 普通 def handler：**转专用线程池执行**，不占事件循环；同样受超时约束。
  （v1.19.0 之前文档这么写但实现没做，同步 handler 直接跑在循环线程上，
   一个 requests.get 就能冻住整个机器人，且日志里看不出任何异常。）
- 超时只是「不再等待」，Python 无法强杀线程：超时后任务记为 timeout，
  线程仍在后台跑完。要真正可中断必须写 async + 内部支持取消。
- 每次执行记录耗时与状态；超过 `slow_task_threshold` 打 warning，
  供「定时任务到底慢在哪」直接定位，而不是靠猜。

单一权威实现（核心架构债务收敛）：
- 本模块是 TaskScheduler 的唯一权威实现；官方插件 core_plugins/scheduler
  从这里导入并注册为 services['scheduler'] 服务。旧导入路径
  framework.scheduler.TaskScheduler 与 core_plugins.scheduler.main.TaskScheduler
  指向同一个类，服务名 / ctx.task / tasks 表字段 / 对外调用面均不变。
- 启动语义以官方插件「等待事件循环就绪」的异步派发为准：register 发生在
  工作线程（asyncio.to_thread），主循环未必就绪，无运行循环时由守护线程
  等待就绪后线程安全地派发（在当前线程直接 start 无运行循环必报错）。
- 保留 pause_task / resume_task 兼容面（framework.api.tasks 等旧调用点依赖）。
- stop() 置停止标志并中断等待线程；停止后迟到的启动派发为 no-op，
  保证服务停用后不残留线程、不出现「已停止又被拉起」的僵尸调度器。
"""
import asyncio
import concurrent.futures
import functools
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timezone as _dt_timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

logger = logging.getLogger('zcbot')

# 内置任务：插件缓存 TTL 清理。job_id 固定，重复注册经 replace_existing 覆盖，
# 不会因重启/重复 start 堆出两个同名任务；前缀不会与任何插件名冲突
#（remove_plugin_tasks 按 "<插件名>:" 前缀匹配，插件名不会叫 __builtin__）。
BUILTIN_CACHE_CLEANUP_JOB = '__builtin__:cache_cleanup'


def resolve_timezone(spec):
    """把配置里的时区写法解析成 tzinfo；返回 None 表示沿用系统本地时区。

    支持 `local`（默认，保持历史行为）/ `utc` / IANA 名（`Asia/Shanghai`）。
    解析失败不抛错：告警并退回本地时区——调度器不该因为一个拼错的时区名而拒绝启动。
    """
    # 【踩坑保佑】v1.19.0 任务时间差 8 小时
    # 坑：容器TZ通常UTC，日志时间戳看不出异常  →  resolve_timezone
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

    text = (spec or 'local')
    if not isinstance(text, str):
        return None
    text = text.strip()
    if not text or text.lower() in ('local', 'system', 'default'):
        return None
    if text.upper() == 'UTC':
        return _dt_timezone.utc
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(text)
    except Exception as e:
        # Windows 无 tzdata 时 ZoneInfo 会抛 ZoneInfoNotFoundError，给出可执行的修法
        hint = ''
        if e.__class__.__name__ == 'ZoneInfoNotFoundError':
            hint = '（Windows 需先 pip install tzdata，或改用 local/utc）'
        logger.warning(f"定时任务时区 '{text}' 无法解析{hint}，退回系统本地时区: {e}")
        return None


def describe_timezone(tz) -> str:
    """给日志/接口用的时区描述，让「差 8 小时」一眼可见。

    tz 为 None 时也要给出本地偏移：只说「本地时区」等于没说 ——
    部署到 TZ=UTC 的容器里，`0 9 * * *` 会在北京时间 17:00 执行，
    用户看日志依然是「本地时区」，完全发现不了。
    """
    # 【踩坑保佑】定时任务 时区
    # 坑：日志里的时间戳看不出任何异常  →  describe_timezone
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

    if tz is None:
        try:
            from datetime import datetime
            local = datetime.now().astimezone()
            total = int((local.utcoffset() or 0).total_seconds())
            sign = '+' if total >= 0 else '-'
            total = abs(total)
            return f'本地时区 (UTC{sign}{total // 3600:02d}:{total % 3600 // 60:02d})'
        except Exception as _exc:
            logger.debug('[describe_timezone] 捕获异常后按降级路径继续: %s', _exc)
            return '本地时区'
    name = getattr(tz, 'key', None) or getattr(tz, 'tzname', None) or str(tz)
    offset = None
    try:
        from datetime import datetime
        offset = datetime.now(tz).utcoffset()
    except Exception as _exc:
        logger.debug('[describe_timezone] 捕获异常后按降级路径继续: %s', _exc)
        offset = None
    if offset is None:
        return str(name)
    total = int(offset.total_seconds())
    sign = '+' if total >= 0 else '-'
    total = abs(total)
    return f"{name} (UTC{sign}{total // 3600:02d}:{total % 3600 // 60:02d})"


class TaskScheduler:
    """定时任务调度器"""

    def __init__(self, framework):
        self.framework = framework
        self._cfg = self._read_config()
        self._tz = resolve_timezone(self._cfg.get('timezone'))
        self._scheduler = AsyncIOScheduler(timezone=self._tz)
        self._plugin_tasks = {}
        # 插件加载/卸载可落在不同工作线程：任务字典的遍历与写入必须互斥，
        # 否则 remove_plugin_tasks 的推导式会撞上「dictionary changed size during iteration」
        self._plugin_tasks_lock = threading.RLock()
        self._waiting_boot = False
        self._stopped = False
        self._boot_abort = threading.Event()
        self._executor = None
        # Gap 9：优雅停机——跟踪在途任务，stop 时带超时 drain。
        # 含两类：sync handler 经 run_blocking 落地的 concurrent.futures.Future，
        # 以及 plugin async handler 的 asyncio.Task（_wrapper 内登记）。
        self._inflight = set()
        self._inflight_lock = threading.Lock()
        # label -> 正在执行的 runner task 集合。两个用途：
        #   1) 超时只是「不再等待」，底层同步线程仍在跑；label 必须留到它真正
        #      结束才释放，否则 APScheduler 释放实例后会重入同一个还在跑的
        #      handler（max_instances 只认协程生命周期，不认线程池任务）。
        #   2) 插件卸载时按 label 前缀 await 在途任务，避免模块已清、闭包仍持
        #      有旧引用继续执行。
        self._active: dict = {}
        self._active_lock = threading.Lock()
        # label -> 执行记录（最近一次耗时/状态 + 累计次数），供 get_jobs 与面板展示
        self._task_records = {}
        self._stats = {'runs': 0, 'failures': 0, 'timeouts': 0, 'slow': 0,
                       'max_duration_ms': 0}

    # ---- 配置 ----

    def _read_config(self) -> dict:
        """读 scheduler 段。框架未注入 config（单测/早期阶段）时按默认值跑。"""
        try:
            cfg = (self.framework.config or {}).get('scheduler') or {}
        except Exception as _exc:
            logger.debug('[_read_config] 捕获异常后按降级路径继续: %s', _exc)
            cfg = {}
        return dict(cfg) if isinstance(cfg, dict) else {}

    def _cfg_num(self, key, default):
        """取非负数值配置；非法值告警并回退默认。

        用 float 而不是 int：超时/阈值常写成 0.5s 这类小数，
        int() 会把它截成 0，而 0 在这里的语义是「不限」，等于静默失效。
        """
        try:
            value = float(self._cfg.get(key, default))
        except (TypeError, ValueError):
            logger.warning(f"scheduler.{key} 配置非数值，按默认值 {default} 处理")
            return float(default)
        return value if value >= 0 else float(default)

    @property
    def task_timeout(self) -> float:
        """单任务执行超时（秒），0 = 不限。与命令 handler 的熔断语义一致。"""
        return self._cfg_num('task_timeout', 300)

    @property
    def slow_threshold(self) -> float:
        """慢任务告警阈值（秒），0 = 不告警。"""
        return self._cfg_num('slow_task_threshold', 10)

    @property
    def timezone(self):
        """解析后的 tzinfo；None 表示系统本地时区。"""
        return self._tz

    def describe(self) -> dict:
        """供启动日志与 Web 面板展示的实际调度参数"""
        return {
            'timezone': describe_timezone(self._tz),
            'task_timeout': self.task_timeout,
            'slow_task_threshold': self.slow_threshold,
            'workers': max(1, int(self._cfg_num('workers', 4))),
            'running': self._scheduler.running,
            'stats': dict(self._stats),
        }

    def _ensure_executor(self):
        """同步 handler 专用线程池：独立于默认 executor，避免长任务占满
        事件循环的默认线程池（to_thread 用的那个）而拖慢命令处理。"""
        if self._executor is None:
            workers = max(1, int(self._cfg_num('workers', 4)))
            self._executor = ThreadPoolExecutor(
                max_workers=workers, thread_name_prefix='zcbot-task')
            logger.debug(f"定时任务线程池已创建: workers={workers}")
        return self._executor

    def start(self, loop=None):
        """启动调度器；插件注册发生在工作线程（asyncio.to_thread），主循环
        运行在主线程，AsyncIOScheduler.start 必须在事件循环线程上执行。
        loop 未就绪时由守护线程等待就绪后线程安全地派发。
        stop() 之后 start 为 no-op（防止等待线程迟到启动已停用的调度器）。"""
        if self._stopped:
            return
        if loop is None:
            loop = getattr(self.framework, 'loop', None)
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(self._start)
            return
        if self._waiting_boot:
            return
        self._waiting_boot = True

        def _wait():
            for _ in range(120):
                if self._stopped:
                    self._waiting_boot = False
                    return
                lp = getattr(self.framework, 'loop', None)
                if lp is not None and lp.is_running():
                    self._waiting_boot = False
                    lp.call_soon_threadsafe(self._start)
                    return
                # 等 0.5s 或被 stop() 中断（stop 时立即退出，不再等满 60s）
                if self._boot_abort.wait(0.5):
                    self._waiting_boot = False
                    return
            self._waiting_boot = False
            logger.error('scheduler 等待框架事件循环超时（60s），定时任务未启动')

        threading.Thread(target=_wait, daemon=True,
                         name='scheduler-boot-wait').start()

    def _start(self):
        if self._stopped:
            return
        if not self._scheduler.running:
            self._scheduler.start()
            logger.info("定时任务调度器已启动")
            # 时区必须打出来：容器里 TZ 默认 UTC，写到 09:00 的任务会变成 17:00 执行，
            # 而日志里此前没有任何线索能看出用的是哪个时区。
            logger.info(f"定时任务时区: {describe_timezone(self._tz)}"
                        f"（配置 scheduler.timezone，默认 local）")
            # 内置任务必须在调度器 running 之后注册，否则 add_job 拿不到 jobstore。
            self._register_builtin_tasks()

    def _register_builtin_tasks(self):
        """注册框架内置定时任务（幂等）。

        目前只有「插件缓存 TTL 清理」：插件 ``cache/<name>/`` 是可丢弃的中间产物，
        卸载时已由 loader 的 _release_plugin_api_routes 清掉；这里兜住
        「插件还装但缓存一直涨」的情况（渲染图、临时下载、缩略图）。

        契约（与 framework/plugin_paths.CACHE_CLEANUP_SPEC 一致）：
        - ``scheduler.cache_ttl_hours > 0`` 才注册；``<= 0`` 表示**禁用**，
          此时不注册任务，绝不退化成「无差别全删」；
        - 清理执行走 ``_invoke`` 的同步分支 → run_blocking 落任务线程池，
          不能直接在事件循环里 walk 文件树（与「同步 handler 一律转线程」同一条规矩）；
        - job_id 固定 + replace_existing + max_instances=1：重复调用不堆任务，
          上一轮没跑完时新一轮直接跳过（重叠清理没有意义）。
        """
        try:
            from framework import plugin_paths
            cfg = plugin_paths.resolve_cache_cleanup_config(self._cfg)
        except Exception as e:
            logger.warning(f"读取缓存清理配置失败，跳过内置清理任务: {e}")
            return
        if not cfg.get('enabled'):
            logger.info("插件缓存 TTL 清理已禁用（scheduler.cache_ttl_hours <= 0）")
            return

        ttl_hours = cfg['ttl_hours']
        interval_hours = cfg['interval_hours']
        min_age_seconds = cfg['min_age_seconds']
        label = '[内置] 插件缓存清理'

        def _do_cleanup():
            """同步清理体：被 run_blocking 丢到任务线程池执行。"""
            try:
                stats = plugin_paths.purge_expired_cache(
                    self.framework, ttl_hours=ttl_hours,
                    min_age_seconds=min_age_seconds)
            except Exception as e:  # 清理失败不该影响调度器本身
                logger.warning(f"插件缓存清理失败: {e}")
                return None
            if stats['files'] or stats['dirs']:
                logger.info(
                    f"插件缓存清理完成：删除 {stats['files']} 个文件 / "
                    f"{stats['dirs']} 个空目录，释放 {stats['freed']} 字节"
                    f"（TTL {ttl_hours:g}h）")
            else:
                logger.debug(f"插件缓存清理：无过期文件（TTL {ttl_hours:g}h）")
            return stats

        async def _job():
            await self._invoke(_do_cleanup, label)

        try:
            self._scheduler.add_job(
                _job,
                IntervalTrigger(seconds=max(30.0, interval_hours * 3600.0)),
                id=BUILTIN_CACHE_CLEANUP_JOB,
                replace_existing=True,
                max_instances=1,
                misfire_grace_time=600,
            )
            # 登记进 _plugin_tasks：get_jobs()/stats()/Web 任务面板才能看到它，
            # 否则内置任务在面板上是隐形的。plugin_name 用 __builtin__ 占位。
            record = self._task_records.setdefault(label, {'runs': 0})
            record.update({'plugin': '__builtin__', 'handler': 'cache_cleanup',
                           'cron': f'every {interval_hours:g}h'})
            with self._plugin_tasks_lock:
                self._plugin_tasks[BUILTIN_CACHE_CLEANUP_JOB] = {
                    'plugin_name': '__builtin__',
                    'handler_name': 'cache_cleanup',
                    'cron_expression': f'every {interval_hours:g}h',
                    'record': record,
                    'next_run': None,
                }
            logger.info(
                f"插件缓存 TTL 清理任务已注册：TTL {ttl_hours:g}h，"
                f"每 {interval_hours:g}h 扫描一次，最小保留 {min_age_seconds:g}s")
        except Exception as e:
            logger.error(f"注册插件缓存清理任务失败: {e}")

    def stop(self, graceful: bool = True, drain_timeout: float = None):
        """停止调度器：置停止标志（迟到派发 no-op）→ 中断等待线程 → 关闭调度器。
        幂等，可重复调用。

        graceful=True（默认）：先带超时 drain 在途任务，再关闭调度器与线程池。
        超时上限由 drain_timeout 指定，缺省取 min(单任务超时, 30s)（单任务超时
        为 0/不限时按 30s）。超时后放弃等待——在途同步任务仍在后台线程跑完
        （Python 无法强杀线程，与 task_timeout 哲学一致），但不再阻塞退出。
        graceful=False：等同旧行为，立即丢弃在途任务（wait=False）直接关。

        ⓪ stop 在插件 register/unregister 的 worker 线程调用（非事件循环线程），
        故 drain 经 run_coroutine_threadsafe 落到事件循环 await，不会死锁。
        """
        self._stopped = True
        self._boot_abort.set()

        if graceful:
            d = self._resolve_drain_timeout(drain_timeout)
            loop = getattr(self.framework, 'loop', None)
            # 不在 stop() 里取一次快照：drain 期间仍可能有新任务登记，
            # 旧实现只等快照那批就打「全部完成」，实际漏等了新任务。
            if loop is not None and loop.is_running():
                try:
                    fut = asyncio.run_coroutine_threadsafe(
                        self._drain(d), loop)
                    # 多给 1s 余量容纳调度器自身收尾，避免误判超时
                    fut.result(timeout=d + 1)
                    logger.info(f"定时任务优雅停机：在途任务已全部完成（drain {d:g}s）")
                except asyncio.TimeoutError:
                    logger.warning(
                        f"定时任务优雅停机超时（>{d:g}s），放弃等待在途任务"
                        f"（仍会在后台线程跑完，不阻塞退出）")
                except Exception as e:
                    logger.debug(f"定时任务优雅停机等待异常（继续强制关闭）: {e}")

        if self._scheduler.running:
            try:
                self._scheduler.shutdown(wait=False)
            except Exception as _exc:
                logger.debug('[stop] 捕获异常后按降级路径继续: %s', _exc)
            logger.info("定时任务调度器已停止")
        self._shutdown_executor()

    @staticmethod
    def _as_awaitables(items):
        """把 concurrent.futures.Future 转成 asyncio Future。

        `asyncio.run_coroutine_threadsafe` 返回的是 concurrent Future，
        Python 3.13 的 `asyncio.gather` 已不再自动包装它（直接抛
        "An asyncio.Future, a coroutine or an awaitable is required"）。
        _inflight 里两类都可能来自外部登记，这里统一收敛。
        """
        out = []
        for x in items:
            if isinstance(x, concurrent.futures.Future) \
                    and not isinstance(x, asyncio.Future):
                out.append(asyncio.wrap_future(x))
            else:
                out.append(x)
        return out

    async def _drain(self, timeout: float):
        """等到 _inflight 真正清空（含等待期间新登记的任务）或整体超时。

        每轮重新取快照，直到集合为空；总时限用同一个 deadline 控制，
        不会因为不断有新任务而无限等下去。
        """
        deadline = time.monotonic() + timeout
        while True:
            with self._inflight_lock:
                # 已完成但尚未摘除的成员（例如外部手工登记、回调还没跑）不能
                # 让循环一直认为「还有在途」；先清掉，再取真正待等的快照。
                for t in [x for x in self._inflight if x.done()]:
                    self._inflight.discard(t)
                pending = list(self._inflight)
            if not pending:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise asyncio.TimeoutError()
            await asyncio.wait_for(
                asyncio.gather(*self._as_awaitables(pending),
                               return_exceptions=True),
                timeout=remaining)

    # ---- 活跃 label 状态（防重入 / 卸载在途隔离）----

    def _claim_label(self, label, runner) -> bool:
        with self._active_lock:
            bucket = self._active.get(label)
            if bucket:
                return False
            self._active[label] = {runner}
            return True

    def _release_label(self, label, runner) -> None:
        with self._active_lock:
            bucket = self._active.get(label)
            if not bucket:
                return
            bucket.discard(runner)
            if not bucket:
                self._active.pop(label, None)

    def _active_tasks(self, prefix=None) -> list:
        with self._active_lock:
            out = []
            for label, bucket in self._active.items():
                if prefix is None or label.startswith(prefix):
                    out.extend(bucket)
            return out

    def _finish_runner(self, label, runner) -> None:
        """runner 真正结束时释放 label 与在途登记（幂等，可能被 finally 与
        done_callback 各调一次）。顺带消费异常，避免超时后无人 await 的
        'Task exception was never retrieved' 噪声。"""
        self._release_label(label, runner)
        with self._inflight_lock:
            self._inflight.discard(runner)
        if runner.done() and not runner.cancelled():
            try:
                exc = runner.exception()
            except Exception as _exc:
                logger.debug('[_finish_runner] 捕获异常后按降级路径继续: %s', _exc)
                exc = None
            if exc is not None:
                logger.debug(f"{label} 在途任务最终异常: {exc!r}")

    async def _drain_plugin(self, prefix: str, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while True:
            tasks = self._active_tasks(prefix)
            if not tasks:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.warning(
                    f"插件 {prefix.strip('[] ')} 在途任务 drain 超时（>{timeout:g}s），"
                    f"不再等待；Python 无法强杀线程，任务仍会在后台跑完")
                return False
            await asyncio.wait_for(
                asyncio.gather(*self._as_awaitables(tasks),
                               return_exceptions=True),
                timeout=remaining)

    def drain_plugin_tasks(self, plugin_name: str, timeout: float = 5.0) -> bool:
        """同步入口：等某插件在途任务真正结束，供 unload_plugin 在清理模块前调用。

        unload_plugin 常从 worker 线程调用，故落到事件循环 await；若恰好就在
        循环线程里（同线程 fut.result() 会死锁），直接跳过并如实返回 False。
        """
        loop = getattr(self.framework, 'loop', None)
        if loop is None or not loop.is_running():
            return False
        try:
            if asyncio.get_running_loop() is loop:
                logger.debug("插件卸载在事件循环线程内执行，跳过在途任务 drain")
                return False
        except RuntimeError:
            pass
        try:
            fut = asyncio.run_coroutine_threadsafe(
                self._drain_plugin(f'[{plugin_name}] ', timeout), loop)
            return bool(fut.result(timeout=timeout + 1))
        except Exception as e:
            logger.warning(f"[{plugin_name}] 在途任务 drain 异常: {e}")
            return False

    def _resolve_drain_timeout(self, drain_timeout) -> float:
        """drain 超时上限：显式值优先；缺省 min(单任务超时, 30s)，单任务超时不限时按 30s。"""
        if drain_timeout is not None:
            try:
                d = float(drain_timeout)
                if d >= 0:
                    return d
            except (TypeError, ValueError):
                pass
        cfg_d = self._cfg.get('stop_drain_timeout')
        if cfg_d is not None:
            try:
                d = float(cfg_d)
                if d >= 0:
                    return d
            except (TypeError, ValueError):
                pass
        t = self.task_timeout
        if t and t < 30:
            return t
        return 30.0

    def _shutdown_executor(self):
        """关闭任务线程池。在途同步任务已在 stop 的 drain 阶段 await 完，
        这里 wait=False 即可安全收尾；若 drain 超时未等完，线程仍在后台跑完。"""
        ex, self._executor = self._executor, None
        if ex is not None:
            try:
                ex.shutdown(wait=False)
            except Exception as e:
                logger.debug(f"关闭定时任务线程池失败: {e}")

    # ---- 执行（唯一入口：插件任务与内置任务共用）----

    async def run_blocking(self, func, *args, **kwargs):
        """把同步可调用丢到任务线程池执行并 await 结果。

        内置任务（如权限过期清理）与同步插件 handler 都走这里，
        避免直接占用事件循环线程。在途 future 入 _inflight，供优雅停机 drain。
        """
        loop = asyncio.get_running_loop()
        ex = self._ensure_executor()
        fut = loop.run_in_executor(ex, functools.partial(func, *args, **kwargs))
        with self._inflight_lock:
            self._inflight.add(fut)
        try:
            return await fut
        finally:
            with self._inflight_lock:
                self._inflight.discard(fut)

    async def _execute(self, func):
        """真正跑一次 handler：协程直接 await，同步转任务线程池。"""
        # 【踩坑保佑】定时任务 超时语义
        # 坑：超时是止损不是资源回收  →  _execute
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

        if asyncio.iscoroutinefunction(func):
            return await func()
        return await self.run_blocking(func)

    @staticmethod
    def _silence_task(task):
        """消费被取消 / 被跳过的 runner 异常，避免 'never retrieved' 噪声。"""
        if not task.cancelled():
            try:
                task.exception()
            except Exception as _exc:
                logger.debug('[_silence_task] 捕获异常后按降级路径继续: %s', _exc)

    async def _invoke(self, func, label: str):
        """统一的执行入口：协程 await、同步转线程、超时、耗时统计、慢告警。

        label 形如 `[插件名] handler名` / `[内置] 任务名`，出现在所有日志里，
        保证「谁的定时任务出问题」不需要靠猜。

        超时语义：wait_for 只停止「等待」，shield 保证底层线程任务继续跑完；
        label 与 _inflight 登记一直留到 runner 真正结束，这样 APScheduler
        即便释放了实例，下一次触发也会因 label 被占用而跳过，不会重入。
        """
        # 【踩坑保佑】v1.19.0 scheduler 文档与实现不符
        # 坑：同步handler直接调用，慢请求让机器人停摆  →  _invoke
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

        started = time.monotonic()
        timeout = self.task_timeout
        status = 'ok'
        error = None
        runner = asyncio.ensure_future(self._execute(func))
        if not self._claim_label(label, runner):
            runner.cancel()
            runner.add_done_callback(self._silence_task)
            logger.warning(
                f"{label} 上一次执行尚未真正结束，跳过本次触发（防重入）")
            return 'skipped'
        with self._inflight_lock:
            self._inflight.add(runner)
        try:
            try:
                if timeout:
                    await asyncio.wait_for(asyncio.shield(runner), timeout=timeout)
                else:
                    await runner
            except (asyncio.TimeoutError, TimeoutError):
                status = 'timeout'
                error = f'超时（>{timeout:g}s）'
                self._stats['timeouts'] += 1
                logger.error(f"{label} 定时任务执行超时（>{timeout:g}s）；"
                             f"注意：超时只是不再等待，线程仍会在后台跑完，"
                             f"该任务结束前不会再次触发")
                runner.add_done_callback(
                    lambda _t, l=label, r=runner: self._finish_runner(l, r))
            except asyncio.CancelledError:
                runner.add_done_callback(
                    lambda _t, l=label, r=runner: self._finish_runner(l, r))
                raise
            except Exception as e:
                status = 'error'
                error = str(e)
                self._stats['failures'] += 1
                logger.error(f"{label} 定时任务异常: {e}", exc_info=True)
        finally:
            # runner 尚未结束（超时/被取消）时，label 由 done_callback 释放，
            # 此处绝不能提前清，否则重入保护立即失效。
            if runner.done():
                self._finish_runner(label, runner)
            duration_ms = int((time.monotonic() - started) * 1000)
            self._stats['runs'] += 1
            if duration_ms > self._stats['max_duration_ms']:
                self._stats['max_duration_ms'] = duration_ms
            if status == 'ok' and self.slow_threshold and \
                    duration_ms >= self.slow_threshold * 1000:
                self._stats['slow'] += 1
                logger.warning(
                    f"{label} 定时任务执行缓慢: {duration_ms}ms"
                    f"（阈值 {self.slow_threshold:g}s）")
            # 回写到任务记录（任务可能已被卸载移除；缺失时补一条，便于排查
            # 「注册失败但仍被执行」这类异常状态）
            rec = self._task_records.setdefault(label, {'runs': 0})
            rec.update({
                'last_run': time.strftime('%Y-%m-%d %H:%M:%S'),
                'last_duration_ms': duration_ms,
                'last_status': status,
                'last_error': error,
            })
            rec['runs'] = rec.get('runs', 0) + 1
        return status

    def add_plugin_task(self, task: dict) -> bool:
        """注册插件定时任务（job_id 为 `plugin:handler`，重复注册自动替换，
        同一任务不会因插件重载而重复堆积）。

        返回是否真正挂到了调度器；失败返回 False，调用方据此回滚已写入的
        tasks 行，避免 DB 里留下一个永远不会触发的任务。
        """
        plugin_name = task['plugin_name']
        handler_name = task['handler_name']
        cron_expr = task['cron_expression']
        job_id = f"{plugin_name}:{handler_name}"
        label = f"[{plugin_name}] {handler_name}"
        record = None
        new_record = False

        try:
            parts = (cron_expr or '').split()
            if len(parts) != 5:
                logger.error(
                    f"[{plugin_name}] 定时任务 cron 表达式必须是 5 段"
                    f"（分 时 日 月 周），实际 {len(parts)} 段: {cron_expr!r}")
                return False
            trigger_kwargs = {
                'minute': parts[0],
                'hour': parts[1],
                'day': parts[2],
                'month': parts[3],
                'day_of_week': parts[4],
            }

            module = self.framework.plugin_loader.get_plugin_module(plugin_name)
            handler = getattr(module, handler_name, None) if module else None
            if handler is None:
                logger.warning(f"[{plugin_name}] 定时任务 handler 不存在: {handler_name}")
                return False

            # 先构造 CronTrigger 再写记录：非法 cron 在这里抛 ValueError，
            # 失败时不会留下「有执行记录、没有 job」的僵尸条目。
            trigger = CronTrigger(**trigger_kwargs, timezone=self._tz)

            new_record = label not in self._task_records
            record = self._task_records.setdefault(label, {'runs': 0})
            record.update({'cron': cron_expr, 'plugin': plugin_name,
                           'handler': handler_name, 'job_id': job_id})

            async def _wrapper(_fn=handler, _label=label):
                t = asyncio.current_task()
                with self._inflight_lock:
                    self._inflight.add(t)
                try:
                    await self._invoke(_fn, _label)
                finally:
                    with self._inflight_lock:
                        self._inflight.discard(t)

            self._scheduler.add_job(
                _wrapper, trigger,
                id=job_id, replace_existing=True, misfire_grace_time=600)
            task = dict(task)
            task['record'] = record
            task['next_run'] = None
            with self._plugin_tasks_lock:
                self._plugin_tasks[job_id] = task
            try:
                job = self._scheduler.get_job(job_id)
                nxt = getattr(job, 'next_run_time', None) if job else None
                task['next_run'] = str(nxt) if nxt else None
            except Exception as _exc:
                logger.debug('[add_plugin_task] 捕获异常后按降级路径继续: %s', _exc)
            logger.debug(f"[{plugin_name}] 定时任务已注册: {cron_expr} -> "
                         f"{handler_name}（下次 {task['next_run']}）")
            return True
        except Exception as e:
            logger.error(f"[{plugin_name}] 注册定时任务失败: {handler_name} - {e}")
            if new_record and record is not None:
                self._task_records.pop(label, None)
            return False

    def remove_plugin_tasks(self, plugin_name: str):
        """移除某插件的全部任务（冒号分隔的 job_id 前缀不会误伤同名前缀插件）"""
        with self._plugin_tasks_lock:
            # 先做不可变快照再摘除：迭代共享 dict 时别的线程 add 会抛
            # RuntimeError，卸载侧吞掉后 job 残留、插件闭包继续按旧逻辑触发。
            to_remove = [jid for jid, _task in list(self._plugin_tasks.items())
                         if jid.startswith(f"{plugin_name}:")]
            for jid in to_remove:
                try:
                    self._scheduler.remove_job(jid)
                except Exception as _exc:
                    logger.debug('[remove_plugin_tasks] 捕获异常后按降级路径继续: %s', _exc)
                self._forget_task(self._plugin_tasks.pop(jid, None))

    def remove_task(self, job_id: str):
        """移除单个任务"""
        try:
            self._scheduler.remove_job(job_id)
        except Exception as _exc:
            logger.debug('[remove_task] 捕获异常后按降级路径继续: %s', _exc)
        with self._plugin_tasks_lock:
            task = self._plugin_tasks.pop(job_id, None)
        self._forget_task(task)

    def _forget_task(self, task):
        """任务移除后一并丢掉执行记录，避免面板上留着已卸载插件的僵尸条目"""
        if not task:
            return
        rec = task.get('record')
        if isinstance(rec, dict):
            for key, value in list(self._task_records.items()):
                if value is rec:
                    self._task_records.pop(key, None)
                    break

    def get_jobs(self) -> list:
        """获取所有任务（含下次执行时间、最近一次耗时与状态）"""
        jobs = []
        for job in self._scheduler.get_jobs():
            item = {
                'id': job.id,
                'next_run': str(job.next_run_time) if job.next_run_time else None,
            }
            task = self._plugin_tasks.get(job.id)
            if task is not None:
                item['plugin'] = task.get('plugin_name')
                item['handler'] = task.get('handler_name')
                item['cron'] = task.get('cron_expression')
            rec = (task or {}).get('record')
            if isinstance(rec, dict):
                for key in ('last_run', 'last_duration_ms', 'last_status',
                            'last_error', 'runs'):
                    if key in rec:
                        item[key] = rec[key]
            jobs.append(item)
        return jobs

    def stats(self) -> dict:
        """调度器运行统计（供 /metrics 与运行时面板）"""
        data = dict(self._stats)
        data['timezone'] = describe_timezone(self._tz)
        data['running'] = self._scheduler.running
        data['jobs'] = len(self._plugin_tasks)
        return data

    # ---- 兼容调用面（framework.api.tasks 等旧 framework 侧调用点）----

    def pause_task(self, task_key: str) -> bool:
        """暂停指定任务，返回是否真的暂停成功（调用方据此回滚 DB 状态）"""
        try:
            self._scheduler.pause_job(task_key)
            logger.debug(f"定时任务已暂停: {task_key}")
            return True
        except Exception as e:
            logger.warning(f"暂停任务失败 {task_key}: {e}")
            return False

    def resume_task(self, task_key: str) -> bool:
        """恢复指定任务，返回是否真的恢复成功（调用方据此回滚 DB 状态）"""
        try:
            self._scheduler.resume_job(task_key)
            logger.debug(f"定时任务已恢复: {task_key}")
            return True
        except Exception as e:
            logger.warning(f"恢复任务失败 {task_key}: {e}")
            return False
