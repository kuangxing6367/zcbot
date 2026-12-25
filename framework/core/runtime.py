"""Framework 核心插件加载 / 依赖自愈 / 心跳·内存看门狗 / 内置任务（自 core.py 剥离的 mixin）"""
import ast
import asyncio
import gc
import importlib.util
import logging
import os
import sys
import time

from framework import i18n
from framework.deps import classify_load_error
from framework.loader.source_scan import scan_mode, scan_plugin
from framework.memory import log_malloc_hint, process_memory_snapshot, trim_memory

logger = logging.getLogger('zcbot')


def _mark_startup_degraded(host, reason: str) -> None:
    """记录一条启动降级原因（失败即降级，不再无条件就绪）。

    调用点几乎都在 except 分支里：宿主若没有 startup_degraded（替身对象、
    或将来换了实现），直接 host.startup_degraded.append 会抛 AttributeError，
    把「一个插件加载失败」放大成「剩余插件全部不加载」。因此按可选字段处理。
    """
    bucket = getattr(host, 'startup_degraded', None)
    if isinstance(bucket, list):
        bucket.append(reason)


class FrameworkRuntimeMixin:
    """核心插件加载 / 依赖自愈 / 心跳·内存看门狗 / 内置任务"""

    # 以下方法依赖 Framework.__init__ 建立的实例字段

    def ensure_lightweight_probe(self):
        """WebUI 未启用时启动零 Flask 依赖的轻量探针，保证可观测性与管理界面解耦。

        判定依据是服务表里是否存在「真实 WebServer」（有 Flask app）：
        - webui 正常启用 → WebServer.app 非空 → 探针端点由 Flask 版提供，不重复监听；
        - web.enabled: false → WebServerStub.app 为 None → 启动轻量探针；
        - core_plugins.yaml 整个关掉 webui → 服务表无 web_server → 启动轻量探针。

        双进程宿主进程（role='host'）不监听，避免与核心进程抢端口；探针仅在
        核心 / 单进程侧起。幂等，重复调用不重复绑定端口。
        """
        if getattr(self, '_role', 'standard') == 'host':
            return None
        if getattr(self, '_probe_server', None) is not None:
            return self._probe_server
        web_svc = self.services.get('web_server')
        if web_svc is not None and getattr(web_svc, 'app', None) is not None:
            return None
        try:
            from framework.api.probe_server import ProbeServer

            probe = ProbeServer(self)
            if probe.start():
                self.services.register('probe_server', probe)
                self._probe_server = probe
                return probe
        except Exception as e:
            logger.warning(f"[轻量探针] 启动失败（不影响框架）: {e}")
        return None

    def _load_core_plugins(self, only=None):
        """加载官方插件（core_plugins/ 目录）

        :param only: 只加载这些插件名（依赖自愈后重试单个插件用）；None = 全部。
                     已加载的插件一律跳过，保证可重复调用而不重复 register。
        """
        from framework.paths import core_plugins_dir as _core_plugins_dir
        core_plugins_dir = _core_plugins_dir()
        if not os.path.isdir(core_plugins_dir):
            logger.warning(f"core_plugins 目录不存在: {core_plugins_dir}")
            return

        core_cfg = self.config.get('core_plugins', {})

        # 双进程角色过滤（按插件 __plugin_meta__['process'] 自动分派，不再硬编码名单）：
        #  - process='core'：协议/Web 基础设施，只在核心进程与单进程加载，宿主进程排除
        #  - 其余（插件侧能力）：单进程与宿主进程加载，纯核心进程排除
        # 仍兼容 dual_process.core_plugins 显式名单覆盖（配置了就以配置为准）。
        dual = self.config.get('dual_process', {})
        _explicit_core = dual.get('core_plugins')
        if isinstance(_explicit_core, list) and _explicit_core:
            _explicit_core = set(_explicit_core)
        else:
            _explicit_core = None
        _role = getattr(self, '_role', 'standard')

        for name in os.listdir(core_plugins_dir):
            if name.startswith('_'):
                continue
            if only is not None and name not in only:
                continue
            # 幂等：自愈后会带着 only= 再调一次，已加载的不能重复 register
            if name in self.plugin_loader._loaded_plugins:
                continue
            plugin_dir = os.path.join(core_plugins_dir, name)
            main_file = os.path.join(plugin_dir, 'main.py')
            if not os.path.isfile(main_file):
                continue

            # 双进程角色分派（单进程 standard 不过滤，全部加载）
            if _role in ('core', 'host'):
                _core_side = self._core_plugin_is_core_side(name, main_file, _explicit_core)
                if _role == 'core' and not _core_side:
                    continue
                if _role == 'host' and _core_side:
                    continue

            # 检查配置开关。core_plugins.yaml（经 _autoload_core_plugins 合并）
            # 是唯一权威：未在清单中列出的插件视为未配置——一律禁用并提示
            # 运行扫描工具，杜绝"未列出自动启用"的误加载（历史缺省 True 之坑）。
            enabled = core_cfg.get(name)
            if enabled is None:
                logger.warning(
                    f"官方插件 [{name}] 未在 core_plugins.yaml 中配置，不加载；"
                    "如需启用请运行: python tools/scan_core_plugins.py --enable "
                    f"{name}")
                continue
            # 兼容两种配置形态：{name: bool}（_autoload_core_plugins 合并产物）
            # 与 {name: {enabled: ...}}（手写配置块 / 非标准注入路径），
            # 以及 'false'/'0'/None 等非布尔值——缺失一律按禁用处理，
            # 避免 enabled:false 的插件被 eager import 白白占用内存（约 10MB/个）。
            if isinstance(enabled, dict):
                enabled = enabled.get('enabled', True)
            if isinstance(enabled, str):
                enabled = enabled.strip().lower() in ('1', 'true', 'yes', 'on', 'y')
            if not enabled:
                logger.info(i18n.t('plugin.disabled', name=name, enabled=enabled))
                continue

            try:
                scan_issues = scan_plugin(name, main_file, self.config)
                if scan_issues:
                    detail = '；'.join(str(i) for i in scan_issues[:5])
                    if scan_mode(self.config) == 'block':
                        reason = f"官方插件 [{name}] 源码静态检查未通过，跳过加载：{detail}"
                        logger.error(reason)
                        _mark_startup_degraded(self, reason)
                        continue
                    logger.warning(
                        f"官方插件 [{name}] 源码静态检查命中 {len(scan_issues)} 处可疑写法，"
                        f"按 warn 模式继续加载：{detail}")
                spec = importlib.util.spec_from_file_location(
                    f"core_plugin_{name}", main_file,
                    submodule_search_locations=[plugin_dir])
                module = importlib.util.module_from_spec(spec)
                sys.modules[f"core_plugin_{name}"] = module
                spec.loader.exec_module(module)

                # 调用 register(ctx)
                from framework.ctx import PluginContext
                ctx = PluginContext(f"core:{name}", self)
                module.ctx = ctx
                meta = getattr(module, '__plugin_meta__', {})
                _prio = meta.get('priority', 50)
                try:
                    ctx._plugin_priority = int(_prio)
                except (TypeError, ValueError):
                    ctx._plugin_priority = 50
                # 必须先入库再 register：ctx.webui() / register_api() 会查
                # plugin_loader._loaded_plugins[plugin_name]，晚放会导致官方插件
                # 的 WebUI / API 注册被静默丢弃。
                with self.plugin_loader._lock:
                    self.plugin_loader._loaded_plugins[name] = {
                        'module': module,
                        'path': plugin_dir,
                        'meta': meta,
                        'priority': _prio,
                        'yaml': {},
                    }

                if hasattr(module, 'register'):
                    module.register(ctx)
                    # 应用官方插件模块级装饰器登记的注册项（@command/@on/@hook/...）
                    try:
                        from framework.plugin import flush as _flush_plugin
                        _report = _flush_plugin(module.__name__, ctx)
                        _failed = _report.get('failed', []) if isinstance(_report, dict) else []
                        if _failed:
                            _detail = '; '.join(
                                f"{e.get('kind')}/{e.get('handler')}: {e.get('error')}"
                                for e in _failed[:3])
                            logger.warning(
                                f"官方插件 [{name}] 装饰器注册失败 {len(_failed)} 项: {_detail}")
                    except Exception as e:
                        logger.warning(f"官方插件 [{name}] 装饰器 flush 失败: {e}")

                    # 黑匣子：记录官方插件加载期调用的 ctx 函数（与用户插件 register_commands
                    # 行为对齐——回答"加载时调了哪些 ctx 函数 / 订阅了哪些事件 / 注册了哪些命令任务"）。
                    # module.register(ctx) 与 flush 已完成，此刻 ctx._register_journal 仅含加载期调用；
                    # 读完即清空，避免运行时调用混入。
                    _journal = list(getattr(ctx, '_register_journal', []) or [])
                    # 快照后立即关记录并清空（放到 finally，避免记录过程抛错时
                    # 不清空导致加载期条目混入运行期无限增长——审计 D-9-2）
                    try:
                        ctx._register_journal = []
                        ctx._journal_enabled = False
                        if _journal:
                            from framework.blackbox import record as _bb_record
                            _counts = {}
                            for _e in _journal:
                                _counts[_e['kind']] = _counts.get(_e['kind'], 0) + 1
                            _summary = ' '.join(f"{k}×{v}" for k, v in _counts.items())
                            _bb_record('plugin_loaded', plugin=name, fn='register',
                                       msg=f"v{meta.get('version', '?')} 加载成功；注册: {_summary}")
                            for _e in _journal:
                                _bb_record('load_ctx', plugin=name, fn=_e['kind'],
                                           msg=_e['detail'][:120])
                    except Exception as _exc:
                        logger.debug('[_load_core_plugins] 捕获异常后按降级路径继续: %s', _exc)

                    logger.info(f"官方插件 [{name}] 已加载")

                    # 同步命令 / 定时任务 / 原始消息处理器到路由与调度。
                    # 关键修复：此前核心插件只 import + register，却漏了这步，
                    # 导致核心插件命令不进 commands 表、不进入路由排序——形如虚设
                    #（/render_card、/llmload、/echo 等命令永远路由不到）。
                    # 此处对齐用户插件的 register_commands 行为，使核心插件命令可路由。
                    _cmds = ctx._get_commands()
                    _tasks = ctx._get_tasks()
                    _raw = ctx._get_raw_message_handlers()
                    if _cmds:
                        for _c in _cmds:
                            _c['plugin_name'] = name  # 与 _loaded_plugins 键一致，路由才能匹配
                        try:
                            self.plugin_loader._sync_commands(name, _cmds)
                        except Exception as e:
                            logger.warning(f"官方插件 [{name}] 命令同步失败: {e}")
                    if _tasks:
                        for _t in _tasks:
                            _t['plugin_name'] = name
                        try:
                            self.plugin_loader._sync_tasks(name, _tasks)
                        except Exception as e:
                            logger.warning(f"官方插件 [{name}] 定时任务同步失败: {e}")
                    if _raw:
                        for _h in _raw:
                            try:
                                self.register_raw_message_handler(name, _h, _prio)
                            except Exception as e:
                                logger.warning(
                                    f"官方插件 [{name}] 原始消息处理器注册失败: {e}")

                else:
                    logger.warning(f"官方插件 [{name}] 无 register 函数")
            except Exception as e:
                # 加载失败时回滚半初始化的模块：sys.modules 里的名字仍指向只
                # 执行到一半的 module，其它插件按公开契约取它会拿到残缺对象
                # （审计 D-9-1）。自愈重试前也必须先清掉。
                try:
                    sys.modules.pop(f"core_plugin_{name}", None)
                    with self.plugin_loader._lock:
                        self.plugin_loader._loaded_plugins.pop(name, None)
                except Exception:
                    pass
                info = classify_load_error(e)
                if info['kind'] == 'missing_module':
                    # 依赖缺失是**预期内**的可恢复状态：登记后由启动自愈
                    # （_auto_heal_plugin_deps）安装依赖再重试加载。
                    # 原实现在这里打 ERROR + exc_info=True，于是 pip 安装态
                    # 首次启动必刷一屏红色堆栈——而最终结果是自愈成功、插件
                    # 正常加载。把正常流程呈现成故障，用户第一印象就是"装坏了"。
                    logger.warning(
                        f"官方插件 [{name}] 依赖未安装：{info['hint']}\n"
                        f"  原始错误：{e!s}"
                    )
                    logger.debug(f"官方插件 [{name}] 依赖缺失堆栈", exc_info=True)
                    try:
                        with self.plugin_loader._lock:
                            bucket = self.plugin_loader._missing_deps.setdefault(name, [])
                            mod = info.get('module')
                            if mod and mod not in bucket:
                                bucket.append(mod)
                    except Exception as _exc:
                        logger.debug('[_load_core_plugins] 捕获异常后按降级路径继续: %s', _exc)
                else:
                    if info['kind']:
                        logger.error(
                            f"官方插件 [{name}] 加载失败：{info['hint']}\n"
                            f"  原始错误：{e!s}"
                        )
                    logger.exception(f"官方插件 [{name}] 加载失败: {e}")
                _mark_startup_degraded(self, f"官方插件 [{name}] 加载失败: {e}")

    @staticmethod
    def _read_plugin_process_tag(main_file: str):
        """不执行插件，静态解析 __plugin_meta__ 里的 process 进程归属标记。
        解析失败返回 None（按插件侧能力处理）。"""
        try:
            with open(main_file, encoding='utf-8') as f:
                tree = ast.parse(f.read(), filename=main_file)
        except Exception as _exc:
            logger.debug('[_read_plugin_process_tag] 捕获异常后按降级路径继续: %s', _exc)
            return None
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == '__plugin_meta__':
                        try:
                            meta = ast.literal_eval(node.value)
                        except Exception as _exc:
                            logger.debug('[_read_plugin_process_tag] 捕获异常后按降级路径继续: %s', _exc)
                            return None
                        if isinstance(meta, dict):
                            return meta.get('process')
        return None

    def _core_plugin_is_core_side(self, name: str, main_file: str, explicit_core) -> bool:
        """判断官方插件是否属于核心进程侧（协议/Web 基础设施）"""
        if explicit_core is not None:
            return name in explicit_core
        return self._read_plugin_process_tag(main_file) == 'core'

    def _register_builtin_jobs(self):
        """注册框架内置定时任务（与插件任务互不干扰）"""
        try:
            from framework import perm as perm_mod

            def _cleanup_expired_perms():
                try:
                    perm_mod.cleanup_expired(self.db)
                except Exception as e:
                    logger.warning(f"权限过期清理任务异常: {e}")

            sched = getattr(self.scheduler, '_scheduler', None)
            if sched is None:
                return

            async def _cleanup_job():
                # 内置任务同样不能占事件循环：清理会扫全表，库大时同步跑会把
                # 整条事件管线冻住（与插件同步 handler 走同一套线程池）。
                runner = getattr(self.scheduler, 'run_blocking', None)
                if runner is None:
                    _cleanup_expired_perms()
                    return
                try:
                    await runner(_cleanup_expired_perms)
                except Exception as e:
                    logger.warning(f"权限过期清理任务异常: {e}")

            sched.add_job(
                _cleanup_job,
                'cron', minute=17, id='builtin_perm_cleanup',
                timezone=getattr(self.scheduler, 'timezone', None),
                replace_existing=True, misfire_grace_time=600,
            )
            logger.debug("内置定时任务已注册: 权限过期清理（每小时第 17 分钟）")
        except Exception as e:
            logger.warning(f"注册内置定时任务失败: {e}")

    def _warn_insecure_config(self):
        """启动安全提示（协议中立；各接入端自身的令牌提示由适配器注册时给出）"""
        web_cfg = self.config.get('web', {})
        web_host = web_cfg.get('host', '0.0.0.0')
        if web_host in ('0.0.0.0', '::'):
            logger.warning(
                "⚠ 安全提示: Web 面板监听 0.0.0.0，公网部署请确认已设置访问凭据，"
                "并按需将 web.host 改为 127.0.0.1。"
            )

    async def _heartbeat_loop(self):
        """插件注册心跳：周期性检查插件文件变更并重新注册（不阻塞事件循环）"""
        while self._running:
            try:
                await asyncio.sleep(self._heartbeat_interval)
                if not self._running:
                    break
                await asyncio.to_thread(self.plugin_loader.heartbeat_register)
                # 每分钟自检：清理不应存在的孤儿任务/命令（插件已删除时自动校正）
                await asyncio.to_thread(self.plugin_loader.self_check_orphans)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"插件注册心跳异常: {e}")

    async def _memory_watchdog_loop(self):
        """内存看门狗：自动内存回收策略（无需任何手动配置）。

        三层防御，全部后台自动运行：
        1. 超限硬清：RSS 超过 memory_limit_mb 时清框架级缓存 + GC + trim；
        2. 峰值回落主动 trim：大峰值（如解闸 50w）排空后趁释放窗口把空闲块还 OS；
        3. 自动回收模式：跟踪运行基线，一旦检测到「内存地板」（RSS 持续高于基线且
           不回落），进入持续回收模式，周期性 GC + trim 直到内存回到基线附近，
           全程无需人工干预。
        """
        import psutil  # 延迟导入：psutil 导入较慢，仅在启用看门狗时加载
        process = psutil.Process()
        while self._running:
            try:
                await asyncio.sleep(self._memory_check_interval)
                if not self._running:
                    break
                rss_mb, commit_mb = process_memory_snapshot(process)
                # 懒初始化：基线 / 峰值 / 节流时间戳 / 回收状态机 / 分配器提示
                if not hasattr(self, '_baseline_rss'):
                    self._baseline_rss = rss_mb
                    self._baseline_until = time.monotonic() + 120.0  # 基线采样窗口 120s
                    self._peak_rss = rss_mb
                    self._last_trim = 0.0
                    self._reclaim_mode = False
                    self._reclaim_since = 0.0
                    self._reclaim_cooldown = 0.0
                    self._last_reclaim = 0.0
                    # 超限状态钉住 / 节流：防止 trim 把 RSS 压低后看门狗自我抑制
                    self._sticky_over_mb = 0.0
                    self._last_hard_clean = 0.0
                    self._last_over_warning = 0.0
                    log_malloc_hint(logger)
                now = time.monotonic()
                self._peak_rss = max(self._peak_rss, rss_mb)
                # Windows 工作集裁剪会让 RSS 假性暴跌，但私有提交字节不降（对象仍持有）。
                # 用 commit 把「仍超限」钉住，直到真实占用回落到阈值内。
                if self._sticky_over_mb:
                    if commit_mb < self._memory_limit_mb * 0.9:
                        self._sticky_over_mb = 0.0
                        logger.info("[内存看门狗] 提交内存已回落到限制内，解除超限钉住")
                        effective_rss = rss_mb
                    else:
                        effective_rss = max(rss_mb, self._sticky_over_mb)
                else:
                    effective_rss = rss_mb
                # 基线采样：启动后前 120s 取 RSS 滚动最低值作为「健康基线」
                if now < self._baseline_until:
                    self._baseline_rss = min(self._baseline_rss, rss_mb)
                # 内存地板阈值：高于基线 1.5 倍 或 高出 100MB 即视为异常残留
                floor = max(self._baseline_rss * 1.5, self._baseline_rss + 100.0)

                # —— 层 3：自动回收模式（地板检测 + 持续回收）——
                if not self._reclaim_mode:
                    if effective_rss > floor:
                        if self._reclaim_since == 0.0:
                            self._reclaim_since = now
                        elif now - self._reclaim_since > 30.0:  # 持续 30s 高于地板才判定
                            self._reclaim_mode = True
                            logger.info(
                                f"[内存看门狗] 检测到内存地板（基线 {self._baseline_rss:.0f}MB，"
                                f"当前 {rss_mb:.0f}MB），进入自动回收模式"
                            )
                    else:
                        self._reclaim_since = 0.0
                else:
                    # 回收模式：每 60s 强制 GC + trim，持续把空闲内存还 OS
                    if now - self._last_reclaim > 60.0:
                        collected = gc.collect()
                        trimmed = trim_memory()
                        after_rss = process.memory_info().rss / 1024 / 1024
                        self._last_reclaim = now
                        logger.info(
                            f"[内存看门狗] 自动回收中：GC {collected} 对象，trim={trimmed}，"
                            f"RSS {rss_mb:.1f}→{after_rss:.1f}MB"
                        )
                    # 退出条件：RSS 回落到基线 1.2 倍内持续 60s
                    if effective_rss < self._baseline_rss * 1.2:
                        if self._reclaim_cooldown == 0.0:
                            self._reclaim_cooldown = now
                        elif now - self._reclaim_cooldown > 60.0:
                            self._reclaim_mode = False
                            self._reclaim_cooldown = 0.0
                            logger.info("[内存看门狗] 内存已回落到基线，退出自动回收模式")
                    else:
                        self._reclaim_cooldown = 0.0

                # —— 层 1：超限硬清（独立于回收模式的兜底）——
                if effective_rss > self._memory_limit_mb:
                    # 全量清理有成本（GC + 系统调用），冷却期内不重复执行；
                    # 但「持续超限」不能被静默，按 30s 节流如实告警。
                    if now - self._last_hard_clean > 60.0:
                        logger.warning(
                            f"[内存看门狗] RSS {rss_mb:.1f}MB / 提交内存 {commit_mb:.1f}MB "
                            f"超过限制 {self._memory_limit_mb}MB，触发清理"
                        )
                        from framework.messaging.event import clear_role_caches
                        # 与角色查询共用锁，避免看门狗清空时撞上 move_to_end
                        cache_before = clear_role_caches()
                        if hasattr(self, 'stats_writer'):
                            self.stats_writer._cmd_hits.clear()
                            self.stats_writer._kw_hits.clear()
                        collected = gc.collect()
                        trimmed = trim_memory()
                        after_rss, after_commit = process_memory_snapshot(process)
                        self._last_trim = now
                        self._last_hard_clean = now
                        # 不再把「工作集换出」写成「节省 XX MB」：只看提交内存的变化
                        logger.info(
                            f"[内存看门狗] 清理完成：缓存 {cache_before} 条，GC 回收 {collected} 对象，"
                            f"trim={trimmed}，RSS {rss_mb:.1f}→{after_rss:.1f}MB，"
                            f"提交内存 {commit_mb:.1f}→{after_commit:.1f}MB"
                        )
                        rss_drop = max(0.0, rss_mb - after_rss)
                        commit_drop = max(0.0, commit_mb - after_commit)
                        if rss_drop > 5.0 and commit_drop < rss_drop * 0.5:
                            self._sticky_over_mb = max(after_commit, effective_rss)
                            logger.warning(
                                f"[内存看门狗] 工作集收缩 {rss_drop:.1f}MB 但提交内存仅下降 "
                                f"{commit_drop:.1f}MB：对象未释放（仅页面换出），超限状态保持"
                            )
                    elif now - self._last_over_warning > 30.0:
                        self._last_over_warning = now
                        logger.warning(
                            f"[内存看门狗] 仍超限（提交内存 {commit_mb:.1f}MB > "
                            f"{self._memory_limit_mb}MB），等待清理冷却"
                        )
                else:
                    # —— 层 2：峰值回落后主动归还（趁释放窗口）——
                    fallen = self._peak_rss - rss_mb
                    if (fallen > max(50.0, self._peak_rss * 0.25)
                            and rss_mb > self._memory_limit_mb * 0.6
                            and now - self._last_trim > 60.0):
                        trimmed = trim_memory()
                        self._last_trim = now
                        after_rss = process.memory_info().rss / 1024 / 1024
                        logger.debug(
                            f"[内存看门狗] 峰值回落主动 trim：{trimmed}，"
                            f"RSS {rss_mb:.1f}→{after_rss:.1f}MB"
                        )
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"[内存看门狗] 异常: {e}")

    def _auto_heal_plugin_deps(self):
        """
        插件依赖自愈：启动时为缺失依赖的插件尝试自动安装
        - 默认开启，可通过 config.yaml → plugin.auto_install_deps_on_startup: false 关闭
        - 只处理 missing 依赖，不处理版本冲突（避免覆盖全局包）
        - 安装失败不影响框架启动，仅记录警告
        """
        cfg = self.config.get('plugin', {})
        auto_install = cfg.get('auto_install_deps_on_startup', True)
        if not auto_install:
            logger.info("插件依赖自愈已关闭 (plugin.auto_install_deps_on_startup: false)")
            return

        with self.plugin_loader._lock:
            missing_snapshot = {
                name: list(deps)
                for name, deps in self.plugin_loader._missing_deps.items()
                if deps
            }

        if not missing_snapshot:
            return

        logger.info(
            f"检测到 {len(missing_snapshot)} 个插件依赖缺失，"
            f"启动自愈流程: {list(missing_snapshot.keys())}"
        )

        healed = []
        for plugin_name, deps in missing_snapshot.items():
            try:
                logger.info(f"[{plugin_name}] 自愈：尝试自动安装缺失依赖: {deps}")
                result = self.plugin_loader.install_missing_deps(plugin_name)
                if result['success']:
                    healed.append(plugin_name)
                    if result.get('installed'):
                        logger.info(
                            f"[{plugin_name}] 自愈完成，已安装: "
                            f"{', '.join(result['installed'])}"
                        )
                    else:
                        logger.info(f"[{plugin_name}] 自愈完成，依赖已满足")
                else:
                    failed = result.get('failed', [])
                    conflicts = result.get('conflicts', [])
                    if failed:
                        logger.warning(
                            f"[{plugin_name}] 自愈部分失败，未能安装: "
                            f"{', '.join(failed)}。请在 Web UI 手动处理。"
                        )
                    if conflicts:
                        logger.warning(
                            f"[{plugin_name}] 存在版本冲突（不会自动覆盖全局包），"
                            f"请在 Web UI 创建隔离虚拟环境: "
                            f"{', '.join(c['name'] + ' ' + c['required'] + ' (已安装 ' + c['installed'] + ')' for c in conflicts)}"
                        )
            except Exception as e:
                logger.error(f"[{plugin_name}] 依赖自愈异常: {e}")

        # 依赖装好了就立刻重试加载官方插件，不必等下一次重启。
        # 用户插件由 base.load_all 之后的重试覆盖，这里只补 core 侧。
        if healed:
            try:
                logger.info(f"依赖自愈完成，重试加载官方插件: {healed}")
                self._load_core_plugins(only=set(healed))
            except Exception as e:
                logger.error(f"依赖自愈后重试加载官方插件失败: {e}")
