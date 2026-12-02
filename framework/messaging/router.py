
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
消息路由器（高性能版）
按插件优先级顺序分发消息，匹配静态命令
- 插件注册的动态命令（is_dynamic=1）仅用于展示，不参与命令匹配
- 系统级动态命令（dynamic_commands 表，关键词自动回复）在插件未命中时兜底匹配
- 文本消息统一监听通道：插件命令未命中时广播 `message` 事件（内容监听型插件可用 ctx.on('message')）

异步模型：
- 后台刷新任务周期性（默认 5s）从 DB 构建纯内存路由表（插件序 + 预编译命令 + 关键词规则），
  路由热路径零 DB 查询、零线程切换（内存路由思路）
- 命令/关键词命中计数交给 framework.core.stats_writer 批量落库，不阻塞事件循环
- handler 支持 async def（直接 await）和普通 def（转线程执行）
"""
import asyncio
import logging
import re
import threading
import time
from collections import OrderedDict
from typing import Optional

from framework.hooks import HookPoints
from framework.log_broker import log_broker
from framework.messaging.event import _has_text_segment, normalize_match_text
from framework.messaging.router_keywords import KeywordReplyMixin, _KeywordRule

logger = logging.getLogger('zcbot')



class _RouteCommand:
    """预编译后的路由命令（构建一次，热路径直接复用）"""

    __slots__ = ('id', 'pattern', 'handler_name', 'require_level', 'require_perm',
                 'rx', 'simple', 'aliases')

    def __init__(self, id, pattern, handler_name, require_level,
                 rx, simple, aliases, require_perm=''):
        self.id = id
        self.pattern = pattern
        self.handler_name = handler_name
        self.require_level = require_level
        self.require_perm = require_perm  # 权限节点要求（节点式），空=不限制
        self.rx = rx          # 编译后的正则，或 None
        self.simple = simple  # 简单前缀匹配 pattern，或 None
        self.aliases = aliases


from framework.blackbox import record as _bb_record
from framework.messaging.router_match import (
    RouterMatchMixin,
    SimpleMatch,
    _PluginRoute,
    build_command_index,
)


class _PermissionDecisionCache:
    """命令权限判定的进程内缓存（TTL + 容量上限 + 线程安全 + 显式失效）。

    缓存值是一次权限解析的不可变快照 ``(role, PermissionSet)``：route() 把它
    预注入 Event，使 ``ev.role`` / ``ev.has_perm`` 在热路径上零 DB、零线程切换。

    设计取舍：
      - TTL 用 ``time.monotonic()``，不受系统时钟回拨影响；默认与路由表刷新
        间隔同量级，即便外部未接失效入口，权限变更最多一个 TTL 生效。
      - 容量上限用 OrderedDict LRU，put 时严格淘汰，避免长期运行无界增长。
      - 所有访问持 RLock；锁内只做内存字典操作，绝不 await / 查库，避免与
        ``asyncio.to_thread`` 互等造成死锁。
      - 失效由 ``MessageRouter.invalidate_permissions()`` 统一触发（清本缓存
        + 清底层 Event / perm 缓存），权限变更、权限引擎 reload、插件重载都会
        走到（插件重载 / Web 改命令经 ``_invalidate_cache()`` 联动）。
    """

    def __init__(self, ttl: float = 5.0, maxsize: int = 4096):
        self.ttl = ttl
        self.maxsize = maxsize
        self._data = OrderedDict()   # key -> (role, pset, ts_monotonic)
        self._lock = threading.RLock()
        # 单调递增的失效代数：to_thread 解析跨越 await，期间失效的旧快照
        # 不能带着新时间戳回写，否则撤销的权限会在 TTL 内继续放行。
        self._generation = 0

    @property
    def generation(self):
        with self._lock:
            return self._generation

    def get(self, key):
        now = time.monotonic()
        with self._lock:
            ent = self._data.get(key)
            if ent is None:
                return None
            role, pset, ts = ent
            if now - ts > self.ttl:
                self._data.pop(key, None)
                return None
            self._data.move_to_end(key)
            return role, pset

    def put(self, key, role, pset):
        with self._lock:
            self._data[key] = (role, pset, time.monotonic())
            self._data.move_to_end(key)
            while len(self._data) > self.maxsize:
                self._data.popitem(last=False)

    def invalidate(self, user_id=None):
        with self._lock:
            self._generation += 1
            if user_id is None:
                self._data.clear()
                return
            uid = str(user_id)
            for k in [k for k in self._data if k[0] == uid]:
                self._data.pop(k, None)

    def __len__(self):
        with self._lock:
            return len(self._data)


def invalidate_permission_cache(framework, user_id=None):
    """模块级失效入口：供 ``framework/api/**`` 等其它修改线在权限变更后调用。

    ``framework`` 传 Framework 实例或任何带 ``.router`` 的对象即可；找不到
    router（测试桩 / 未启动）时静默跳过，不抛异常。
    """
    router = getattr(framework, 'router', None)
    fn = getattr(router, 'invalidate_permissions', None)
    if fn is not None:
        fn(user_id)


def _norm_priority(value, default: int = 50) -> int:
    """把插件优先级收敛成可比较的 int。

    路由表按 (priority, created_at) 排序。库里/插件元数据里这个值可能是
    字符串（SQLite 不校验列类型、插件 __plugin_meta__ 也可能写成 "high"），
    一旦混入 int 里，sorted() 会抛
    ``TypeError: '<' not supported between instances of 'str' and 'int'``，
    整个路由表重建直接失败 —— 所有命令永远 unmatched。

    注意不能用 ``value or default``：合法的 priority=0（最高优先级）
    会被 falsy 判成 default。
    """
    # 【踩坑保佑】v1.21.0 路由表签名
    # 坑：字符串priority让sorted抛TypeError打死整张表  →  _norm_priority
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

    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class MessageRouter(RouterMatchMixin, KeywordReplyMixin):
    """消息路由分发器（纯内存路由表）"""

    def __init__(self, framework):
        self.framework = framework
        self.db = framework.db
        self._command_conflicts = []

        # ── 内存路由表（后台任务构建，热路径只读）──
        self._routes: dict = {}      # plugin_name -> _PluginRoute
        self._plugin_order: list = []  # 有序插件名列表
        self._keyword_rules: list = []  # 系统关键词自动回复规则（dynamic_commands 表）
        self._routes_lock = threading.Lock()  # 兜底锁（保护快照交换）
        self._refresh_interval = 5.0  # 路由表刷新间隔（秒）
        self._refresh_task = None
        self._force_refresh = False   # 外部置位后立即重建（插件变更等）
        self._routes_signature = None  # 路由表轻量签名，未变动则跳过重建
        self._last_group_cache_refresh = 0.0  # 群级插件开关缓存刷新时间戳（30s 节流）
        # 命令权限判定缓存：事件循环零同步 DB IO（见 _prepare_permissions）
        self._perm_cache = _PermissionDecisionCache()

    def start(self, loop):
        """启动后台路由表刷新任务（在主事件循环内调用）"""
        if self._refresh_task is None:
            self._refresh_task = loop.create_task(
                self._refresh_loop(), name="router-refresh")

    async def stop(self):
        """停止后台刷新任务"""
        if self._refresh_task:
            self._refresh_task.cancel()
            try:
                await self._refresh_task
            except (asyncio.CancelledError, Exception) as _exc:
                logger.debug('退出时等待路由刷新任务结束: %s', _exc)
            self._refresh_task = None

    async def _refresh_loop(self):
        """周期性重建内存路由表（DB 访问在线程中，不阻塞事件循环）"""
        while True:
            try:
                await asyncio.to_thread(self._rebuild_routes)
                if self._force_refresh:
                    self._force_refresh = False
                    continue  # 外部有变更，跳过休眠立即再建一次
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"路由表刷新异常: {e}")
                await asyncio.sleep(1)
                continue
            await asyncio.sleep(self._refresh_interval)

    def _compute_signature(self):
        """轻量签名：捕获路由表变化的几种来源（避免每 5s 全量重编译正则）。

        commands 表无 updated_at 列，故用 COUNT(*)/SUM(is_active)/MAX(id) 组合判定；
        插件启用集用 COUNT + MAX(created_at)；关键词规则同理。三者任一变化即触发重建。
        """
        # 【踩坑保佑】v1.21.0 路由表签名
        # 坑：只装核心插件时签名恒等，路由表构建被跳过  →  _compute_signature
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

        try:
            p = self.db.query_one(
                "SELECT COUNT(*) AS n, COALESCE(MAX(created_at), 0) AS m FROM plugins "
                "WHERE is_active = 1 AND has_register = 1 AND status = 'running'")
            c = self.db.query_one(
                "SELECT COUNT(*) AS n, COALESCE(SUM(is_active), 0) AS a, "
                "COALESCE(MAX(id), 0) AS m FROM commands WHERE is_dynamic = 0")
            k = self.db.query_one(
                "SELECT COUNT(*) AS n, COALESCE(MAX(id), 0) AS m FROM dynamic_commands")
            return (p['n'], p['m'], c['n'], c['a'], c['m'], k['n'], k['m'])
        except Exception as _exc:
            logger.debug('路由签名查询失败，本次按全量重建处理: %s', _exc)
            return None

    def _rebuild_routes(self):
        """从 DB 构建纯内存路由表（在 to_thread 中执行）"""
        # 1. 群级插件开关缓存刷新（最多 30s 一次，热路径无需再查库）
        now = time.monotonic()
        if now - self._last_group_cache_refresh >= 30.0:
            try:
                self.framework.plugin_loader._refresh_group_plugin_cache()
            except Exception as _exc:
                logger.debug('群插件开关缓存刷新失败: %s', _exc)
            self._last_group_cache_refresh = now

        # 2. 轻量签名：路由表未变动则跳过完整重建（省去命令全量加载 + 正则重编译）。
        #    外部变更经 _invalidate_cache() 置 _force_refresh，仍会强制重建。
        #
        #    注意：签名必须包含「已加载插件集」。核心插件（core_plugins/）**不入
        #    plugins 表**，所以「插件加载完成」不会改变任何 DB 签名。若只靠 DB 三表
        #    判定，会出现：启动早期那次重建时 loaded 还是空 → 建出空路由表；随后插件
        #    加载完，签名不变 + force=False → 永远跳过重建 → 所有命令 unmatched。
        #    （plugins/ 目录为空、只装核心插件的部署必踩，实测 ROUTES=[] 而 LOADED 有四个）
        loaded = self.framework.plugin_loader.get_loaded_plugins()
        loaded_key = tuple(sorted(loaded))
        sig = self._compute_signature()
        if sig is not None:
            sig = (sig, loaded_key)
        if (sig is not None and sig == self._routes_signature
                and not self._force_refresh):
            return
        # 本次重建是否遇到明细查询失败：失败时保留上一份已知完好的命令/规则，
        # 且不落签名，让下一次刷新继续重试（不能把空结果当成功缓存）。
        build_failed = False

        try:
            rows = self.db.query(
                "SELECT plugin_name, COALESCE(priority_override, priority) AS priority, "
                "created_at FROM plugins "
                "WHERE is_active = 1 AND has_register = 1 AND status = 'running' "
                "ORDER BY priority ASC, created_at ASC"
            )
        except Exception:
            # 迁移前老库：还没有 priority_override 列，按声明值排序
            rows = self.db.query(
                "SELECT plugin_name, priority, created_at FROM plugins "
                "WHERE is_active = 1 AND has_register = 1 AND status = 'running' "
                "ORDER BY priority ASC, created_at ASC"
            )

        # 合并排序来源：
        #  - 用户插件：plugins 表（含 is_active/has_register/status 过滤），带真实 priority/created_at
        #  - 核心插件：已加载但未入 plugins 表（core_plugins/），用其 meta priority
        #    此前核心插件命令漏同步、也不进路由排序，需纳入使其命令可路由。
        plugin_order_meta = {}
        for r in rows:
            # created_at 在库里是字符串时间戳，统一转 str 以保证跨来源可比较排序
            plugin_order_meta[r['plugin_name']] = (
                _norm_priority(r.get('priority')), str(r.get('created_at') or 0))
        for _n in loaded:
            if _n not in plugin_order_meta:
                plugin_order_meta[_n] = (_norm_priority(loaded[_n].get('priority')), "0")

        table = {}
        order = []
        for name in sorted(plugin_order_meta,
                           key=lambda n: (plugin_order_meta[n][0],
                                          plugin_order_meta[n][1], n)):
            # 过滤掉内存中未加载的插件（防止 DB 残留导致路由到已卸载/加载失败的插件）
            if name not in loaded:
                continue
            module = self.framework.plugin_loader.get_plugin_module(name)
            if module is None:
                continue
            table[name] = _PluginRoute(module=module)
            order.append(name)

        # 冲突结果随本次重建刷新（解决后不应残留旧告警）
        self._command_conflicts = []

        if table:
            # 3. 一次性加载全部已启用命令（is_dynamic 仅展示，不路由）
            base_where = (
                "WHERE is_dynamic = 0 "
                "AND (is_active = 1 OR (is_active = 0 AND alias IS NOT NULL AND alias != '')) "
                "ORDER BY priority ASC, created_at ASC"
            )
            try:
                cmds = self.db.query(
                    "SELECT id, plugin_name, pattern, alias, handler, "
                    "require_level, require_perm, is_active FROM commands " + base_where
                )
            except Exception:
                # 极老库没有 require_perm 列 → 回退基础查询并补空值
                try:
                    cmds = self.db.query(
                        "SELECT id, plugin_name, pattern, alias, handler, "
                        "require_level, is_active FROM commands " + base_where
                    )
                    for _c in cmds:
                        _c['require_perm'] = ''
                except Exception as e:
                    logger.error(f"构建路由表失败（命令查询），保留旧命令: {e}")
                    build_failed = True
                    cmds = []

            by_plugin = {}
            for c in cmds:
                compiled = self._compile_command(c)
                if compiled is not None:
                    by_plugin.setdefault(c['plugin_name'], []).append(compiled)
            for name in order:
                cmds = by_plugin.get(name)
                if cmds:
                    table[name].commands = cmds
                    # 首字符倒排索引（一次性构建，热路径剪枝用）
                    table[name].index = build_command_index(cmds)
            if build_failed:
                # 查询失败不能让全部命令变 unmatched：沿用上一份已知完好的命令与索引。
                for name in order:
                    old = self._routes.get(name)
                    if old is not None and old.commands:
                        table[name].commands = old.commands
                        table[name].index = old.index

            # 跨插件命令冲突检测：相同 pattern / alias 被多插件注册时，
            # 路由按 plugin_order 第一个匹配胜出，靠后者被静默遮蔽，此前无任何提示。
            self._detect_command_conflicts(by_plugin, order)

        # 4. 加载系统关键词自动回复（dynamic_commands 表，插件未命中时兜底）
        keyword_rules = self._load_keyword_rules()
        if keyword_rules is None:
            build_failed = True
            keyword_rules = self._keyword_rules   # 保留上一份已知完好的规则

        with self._routes_lock:
            self._routes = table
            self._plugin_order = order
            self._keyword_rules = keyword_rules
        # 失败时清空签名，保证下一次刷新必然重试；成功才记录本次签名。
        self._routes_signature = None if build_failed else sig

    def _compile_command(self, c: dict) -> _RouteCommand | None:
        """预编译单条命令：正则编译 + 别名预解析"""
        try:
            pattern = c['pattern'] or ''
            is_active = c.get('is_active', 1)
            rx = None
            simple = None
            # 配置/后台里粘贴进来的命令常带不可见字符或首尾空白（" /help"、"签到 "），
            # 存进 DB 就永远匹配不上消息。非正则 pattern 统一规范化；正则保留原样，
            # 空白在其中可能有语义（如 "^/echo +(.+)$"）。
            if pattern and not self._is_regex(pattern):
                pattern = normalize_match_text(pattern)
            if is_active:
                if self._is_regex(pattern):
                    try:
                        rx = re.compile(pattern)
                    except re.error as e:
                        logger.warning(
                            f"正则错误 [{c['plugin_name']}]: {pattern} - {e}")
                        return None
                else:
                    simple = pattern

            aliases = []
            alias_raw = c.get('alias') or ''
            if alias_raw:
                aliases = [a.strip() for a in alias_raw.split(',') if a.strip()]

            return _RouteCommand(
                id=c['id'],
                pattern=pattern,
                handler_name=c.get('handler', ''),
                require_level=c.get('require_level', '') or '',
                rx=rx,
                simple=simple,
                aliases=aliases,
                require_perm=(c.get('require_perm') or '').strip().lower(),
            )
        except Exception as e:
            logger.error(f"命令预编译失败 [{c.get('plugin_name')}]: {e}")
            return None

    def _detect_command_conflicts(self, by_plugin: dict, order: list):
        """跨插件命令冲突检测（路由表构建期）。

        路由按 plugin_order 遍历、首个匹配插件胜出；若多个插件注册了相同
        pattern 或 alias，靠后的插件会被静默遮蔽且无任何提示。这里扫描并告警，
        明确谁是赢家、谁被遮蔽，结果记入 self._command_conflicts 供诊断。

        仅统计实际参与路由的插件（order 内），未加载/未入序的插件不计入。
        仅检测「同字符串」冲突（pattern 完全相同、alias 完全相同），避免把
        不同正则但可能重叠匹配的情形误报为冲突。
        """
        def _rank(name):
            return order.index(name) if name in order else 10 ** 9

        pat_owners = {}
        alias_owners = {}
        for name, cmds in by_plugin.items():
            if name not in order:
                continue
            for c in cmds:
                if c.pattern:
                    pat_owners.setdefault(c.pattern, set()).add(name)
                for a in c.aliases:
                    if a:
                        alias_owners.setdefault(a, set()).add(name)

        conflicts = []
        for key, owners in pat_owners.items():
            if len(owners) > 1:
                ranked = sorted(owners, key=_rank)
                winner, losers = ranked[0], ranked[1:]
                conflicts.append({'type': 'pattern', 'key': key,
                                 'winner': winner, 'losers': losers})
                logger.warning(
                    f"命令冲突[pattern]: '{key}' 被 {sorted(owners)} 同时注册，"
                    f"按 plugin_order 由 '{winner}' 命中，被遮蔽: {losers}")
        for key, owners in alias_owners.items():
            if len(owners) > 1:
                ranked = sorted(owners, key=_rank)
                winner, losers = ranked[0], ranked[1:]
                conflicts.append({'type': 'alias', 'key': key,
                                 'winner': winner, 'losers': losers})
                logger.warning(
                    f"命令冲突[alias]: '{key}' 被 {sorted(owners)} 同时注册，"
                    f"按 plugin_order 由 '{winner}' 命中，被遮蔽: {losers}")
        self._command_conflicts = conflicts

    def _invalidate_cache(self):
        """使路由表立即重建（插件重载 / Web 修改命令后调用）"""
        self._force_refresh = True
        # 插件重载 / Web 改命令可能改动命令上的 require_perm，顺带让权限
        # 判定缓存失效，避免「改了权限半天不生效」。
        self.invalidate_permissions()

    @staticmethod
    def _perm_key(ev):
        """纯内存构造缓存键：用户 / 群 / 接入端 / 上下文 / 上报身份。

        不含解析结果本身（那正是要缓存的值）；同一键下 DB 权限变更由 TTL
        与 ``invalidate_permissions()`` 兜底。``context_from_event`` 只读
        Event 属性，事件循环里调用零 DB、零 IO。
        """
        try:
            from framework import perm
            ctx = perm.context_from_event(ev)
        except Exception as _exc:
            logger.debug('权限上下文构建失败，按空上下文处理: %s', _exc)
            ctx = {}
        ctx_sig = tuple(sorted((str(k), str(v)) for k, v in ctx.items()))
        return (str(ev.user_id), str(ev.group_id or ''),
                str(getattr(ev, 'adapter', '') or ''),
                str(getattr(ev, 'bot_name', '') or ''),
                ev.sender_role, ctx_sig)

    @staticmethod
    def _resolve_permissions_sync(ev):
        """在 ``asyncio.to_thread`` 工作线程里完成首次权限解析（同步 DB 全在这里）。

        复用 ``Event.role`` / ``Event._perm_set()`` 的既有实现，保证权限判定
        语义不变：命名空间身份、群角色、上下文、内置角色组、三态节点全部照旧，
        只是把 DB 往返从事件循环线程挪到线程池，并把结果回注给 Event 供热路径用。
        """
        try:
            role = ev.role
        except Exception as _exc:
            logger.debug('读取事件角色失败，回落到 sender_role: %s', _exc)
            role = getattr(ev, 'sender_role', 'member') or 'member'
            ev._role_cache = role
        try:
            pset = ev._perm_set()
        except Exception as _exc:
            logger.debug('构建事件权限集失败，按默认角色降级: %s', _exc)
            from framework import perm
            pset = perm.PermissionSet(ev.user_id, {}, ['default'], {}, {})
            ev._perm_cache = pset
        return role, pset

    async def _prepare_permissions(self, ev):
        """路由前准备权限快照：命中缓存零 DB / 零线程切换，miss 才 to_thread。"""
        try:
            key = self._perm_key(ev)
        except Exception as _exc:
            logger.debug('权限缓存键构建失败，跳过权限预取: %s', _exc)
            return
        hit = self._perm_cache.get(key)
        if hit is not None:
            ev._role_cache, ev._perm_cache = hit
            return
        # miss 之后才记代数：若失效发生在 get 与此处之间，本次解析用的是
        # 失效后的权限，属于新快照，不应被误判为陈旧。
        gen = self._perm_cache.generation
        try:
            role, pset = await asyncio.to_thread(
                self._resolve_permissions_sync, ev)
        except Exception as _exc:
            # 线程池异常：给 Event 注入安全默认值，避免后续热路径回落到
            # 事件循环里的同步查库（与 Event 自身降级语义一致）。
            logger.warning('线程池解析权限失败，事件按默认权限处理: %s', _exc)
            from framework import perm
            ev._role_cache = getattr(ev, 'sender_role', 'member') or 'member'
            ev._perm_cache = perm.PermissionSet(
                ev.user_id, {}, ['default'], {}, {})
            return
        if self._perm_cache.generation != gen:
            # 解析期间权限被撤销/授予：这份快照是失效前的，既不写缓存也不
            # 注入事件，让该消息按当前权限重新解析，避免越权或错误拒绝。
            logger.debug('权限在解析期间失效，丢弃陈旧快照: %s', key[0])
            ev._role_cache = None
            ev._perm_cache = None
            return
        self._perm_cache.put(key, role, pset)
        ev._role_cache, ev._perm_cache = role, pset

    def invalidate_permissions(self, user_id=None):
        """权限数据变更后调用：清本缓存 + 清底层三套缓存，保证立即生效。

        覆盖：管理员改权限、权限引擎 reload、插件重载（经 ``_invalidate_cache``）。
        ``user_id`` 为 None 表示全清；给定则只清该用户的条目。
        """
        self._perm_cache.invalidate(user_id)
        try:
            from framework.messaging import event as _event_mod
            _event_mod.invalidate_user_role_cache(user_id)
            # 单用户失效时按 user_id 清群角色，不要全清（审计 D-11-2）：
            # 原实现无条件全清会让所有在线用户重新解析权限，形成 DB 风暴。
            _event_mod.invalidate_group_role_cache(user_id=user_id)
        except Exception as _exc:
            logger.debug('清理事件角色缓存失败: %s', _exc)
        try:
            from framework import perm as _perm_mod
            if user_id is None:
                _perm_mod.invalidate_all()
            else:
                _perm_mod.invalidate_user(user_id)
        except Exception as _exc:
            logger.debug('清理权限插件缓存失败: %s', _exc)

    async def route(self, event: dict, bot_name: str = 'default'):
        """
        路由一条消息事件（异步，热路径零 DB / 零线程切换）
        1. 读取内存路由表（原子快照） → 遍历插件
        2. 每个插件内按 commands.priority 匹配命令
        3. 未命中 → 记录未匹配日志
        扩展点：
        - router.before_route  路由开始前（返回 False 跳过本次路由）
        - router.after_route   路由完成后通知（携带命中结果，不短路）
        - router.message_unmatched  未命中任何命令/关键词时兜底（返回 True 视为接管）
        """
        # 【踩坑保佑】v1.8.9 主干事件分发静默吞
        # 坑：Hook一票否决仅debug日志，运维不可见  →  route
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

        post_type = event.get('post_type') or event.get('type')
        if post_type != 'message':
            return

        # 路由前扩展点（返回 False 跳过本次路由）
        try:
            if False in (await self.framework.hooks.trigger_async(
                    HookPoints.ROUTER_BEFORE_ROUTE, {'event': event, 'bot_name': bot_name})):
                # 原实现此处无日志：扩展点否决路由后消息既不处理也不报错，
                # 运维侧完全无痕迹（隐性吞）。升级为可见告警。
                logger.warning(
                    f"消息被扩展点 router.before_route 跳过路由（bot={bot_name}）："
                    f"若怀疑消息未进入命令匹配，请排查该扩展点")
                return
        except Exception as e:
            logger.error(f"router.before_route 扩展点异常: {e}")

        # 纯富媒体消息（无文本段：纯分享卡片/图片/视频等）：
        # 不走命令匹配，直接广播 message.<类型> 事件（与 message 事件互不干扰）
        if not _has_text_segment(event.get('message', '')):
            await self._broadcast_non_text(event, bot_name)
            # 该分支位于主 try 之前，旧实现直接 return，绕过分类/完成扩展点与黑匣子
            # done，形成「只有 before 没有 after」的盲区；在此显式汇流同一套收尾。
            from framework.messaging.event import Event
            _media_ev = Event(event, bot_name)
            _media_ev._framework = self.framework
            await self._emit_route_completion(
                _media_ev, '', False, None, bot_name, event.get('_bb_eid'))
            return

        from framework.messaging.event import Event
        ev = Event(event, bot_name)
        ev._framework = self.framework
        # 复用 Event 构造时已做 @机器人 前缀剥离的匹配文本（见 Event.__init__），
        # 使 "@bot 命令" 能正常命中，而非被 [@bot] 前缀污染导致命令失效。
        message = ev.message
        if not message:
            return  # 防御：存在文本段时提取结果必非空

        # 权限判定准备：命中进程内缓存则零 DB / 零线程切换；首次 miss 的
        # 同步 DB 解析放到线程池，事件循环线程绝不做同步 DB IO。
        await self._prepare_permissions(ev)

        # 黑匣子：路由开始（route_start）—— 事件流第 6 步，列出本次命令路由的候选插件队列
        _cand = getattr(self, '_plugin_order', []) or []
        _bb_record('route_start', plugin='router', fn='route',
                   event_id=event.get('_bb_eid'),
                   subscribers=','.join(_cand),
                   msg=f"候选插件 {len(_cand)} 个: {','.join(_cand)}")
        # 注入事件标识到 contextvars，使后续 handler 内的 ctx.send_msg 能关联到本事件
        from framework.runtime import current_event_id_var as _eid_var
        _eid_token = _eid_var.set(event.get('_bb_eid'))

        routes = self._routes
        plugin_order = self._plugin_order

        # 消息处理链工作流：按 QQ 号选节点链，重排/过滤本次的插件队列。
        # 没有绑定工作流时 apply_workflow 返回 no_plan()，队列保持原样。
        _wf_store = getattr(self.framework, 'workflow_store', None)
        if _wf_store is not None:
            try:
                from framework.workflow import resolve as _wf_resolve
                _plan = _wf_resolve(_wf_store, ev.user_id, ev.group_id)
                plugin_order = _plan.ordered(plugin_order)
                if _plan.workflow_id:
                    _bb_record('workflow', plugin='router', fn='route',
                               event_id=event.get('_bb_eid'),
                               msg=f"工作流 [{_plan.workflow_name}] 选中 {len(plugin_order)} 个插件")
                    if _plan.stopped:
                        logger.debug('工作流 [%s] 含 stop 节点，命令链到此结束',
                                     _plan.workflow_name)
            except Exception as _wf_exc:
                logger.warning('工作流解析失败（按原插件队列继续）: %s', _wf_exc)

        logger.debug('路由消息: "%s" → 插件队列: %s', message[:80], plugin_order)

        matched_any = False
        handled_plugin = None   # 路由结果（供 router.after_route 通知）
        try:
            for plugin_name in plugin_order:
                entry = routes.get(plugin_name)
                if entry is None:
                    continue
                # 多平台接入：适配器↔插件双向绑定白名单（不受当前适配器允许的插件直接跳过）
                # 用 getattr 取：老版本/测试桩 framework 没有该方法时不得阻断路由
                _allowed = getattr(self.framework, 'adapter_plugin_allowed', None)
                if _allowed is not None and not _allowed(plugin_name, ev.adapter or bot_name):
                    continue
                # 群级插件开关检查（私聊不限制，纯内存缓存）
                if ev.is_group:
                    if not self.framework.plugin_loader.is_plugin_enabled_for_group_cached(
                            plugin_name, ev.group_id):
                        logger.debug("跳过 [%s]：已在群 %s 中禁用", plugin_name, ev.group_id)
                        continue
                matched = await self._match_plugin_commands(entry, ev, message, plugin_name)
                if not matched:
                    continue
                matched_any = True
                handled_plugin = plugin_name
                # 黑匣子：记录命令命中（含处理插件名）—— 事件流第 8 步
                _bb_record('plugin_hit', plugin=plugin_name, fn='command',
                           event_id=event.get('_bb_eid'), step=8, msg=message[:60])
                # 插件处理了消息，记录 info 日志
                log_broker.log_plugin(plugin_name, '处理消息', {
                    'user_id': ev.user_id,
                    'group_id': ev.group_id,
                    'message': message[:100],
                })
                # handler 已返回，检查事件传播控制
                if ev.is_stopped():
                    log_broker.log_plugin(plugin_name, '终止传播', {
                        'reason': '事件传播被终止',
                    })
                    return
                logger.debug("消息由 [%s] 处理，事件继续传播给下一插件", plugin_name)

            # ── 插件命令未命中 → 广播 message 事件（文本消息统一监听通道）──
            if not matched_any:
                # 黑匣子：记录命令未命中（文本监听通道 / 关键词回复可能仍接管）—— 第 14 步
                _bb_record('unmatched', plugin='router', fn='route',
                           event_id=event.get('_bb_eid'), step=14, msg=message[:60])
                if await self._broadcast_message_event(ev, message):
                    handled_plugin = 'message'
                    return
                if not plugin_order and logger.isEnabledFor(logging.WARNING):
                    log_broker.log_system('WARN', f'无可用插件处理消息: "{message[:50]}"')

            # ── 系统级关键词自动回复（dynamic_commands 表，动态命令）──
            # 插件未命中时触发；插件命中但 ev.continue_route() 声明"允许继续"时同样触发
            if not matched_any or ev.is_continue_route():
                if await self._try_keyword_reply(ev, message):
                    handled_plugin = 'keyword'
                    return

            # ── 未命中兜底扩展点（插件可在此接管未匹配消息）──
            if not matched_any and handled_plugin is None:
                try:
                    res = await self.framework.hooks.trigger_async(
                        HookPoints.ROUTER_MESSAGE_UNMATCHED,
                        {'event': ev, 'message': message, 'bot_name': bot_name})
                    if any(r is True for r in res):
                        handled_plugin = 'unmatched_handler'
                        return
                except Exception as e:
                    logger.error(f"router.message_unmatched 扩展点异常: {e}")

            # 操作审计：消息最终没人接管（谁发的、在哪个群、内容片段）。
            # 默认关闭——闲聊消息每条都落一行会把审计表灌满；排查「机器人为什么不回复」
            # 时打开 framework.audit.unmatched_events 即可拿到完整未命中的时间线。
            if not matched_any and handled_plugin is None:
                _audit = getattr(self.framework, 'audit', None)
                if _audit is not None:
                    try:
                        _audit.message_unmatched(ev, message[:200])
                    except Exception as _exc:
                        logger.debug('[audit] 记录未匹配审计失败: %s', _exc)

            # 热路径：闲聊消息每条都会走到这里，日志级别未开启时不做字符串格式化
            if logger.isEnabledFor(logging.DEBUG):
                log_broker.log_system('DEBUG', f'消息未匹配任何命令: "{message[:80]}"')
        finally:
            # 所有返回路径统一汇流到同一套收尾（见 _emit_route_completion）。
            await self._emit_route_completion(
                ev, message, matched_any, handled_plugin, bot_name, event.get('_bb_eid'))
            # 路由结束：复位事件标识（handler 内的 ctx.send_msg 不再误关联）
            try:
                _eid_var.reset(_eid_token)
            except Exception as _exc:
                logger.debug('复位事件标识 contextvar 失败: %s', _exc)

    async def _emit_route_completion(self, ev, message, matched_any, handled_plugin,
                                     bot_name, event_id):
        """路由收尾：四类分类完成扩展点 + 完成通知 + 黑匣子 done。

        命中 / 未命中 / 终止传播 / 纯富媒体等所有 route() 返回路径共用，
        避免纯富媒体分支绕过扩展点形成「只有 before 没有 after」的盲区。
        无订阅者时 trigger_async 直接短路返回，热路径零开销。
        """
        try:
            await self.framework.hooks.trigger_async(
                HookPoints.MESSAGE_CLASSIFIED,
                {'event': ev, 'category': ev.category,
                 'categories': ev.categories, 'bot_name': bot_name})
        except Exception as e:
            logger.error(f"message.classified 扩展点异常: {e}")
        try:
            await self.framework.hooks.trigger_async(
                HookPoints.ROUTER_AFTER_ROUTE,
                {'event': ev, 'message': message, 'bot_name': bot_name,
                 'matched': matched_any, 'handler': handled_plugin})
        except Exception as e:
            logger.error(f"router.after_route 扩展点异常: {e}")
        _bb_record('done', plugin='router', fn='route',
                   event_id=event_id, step=16,
                   msg=f"路由结束 matched={matched_any} handler={handled_plugin}")

    async def _broadcast_message_event(self, ev, message: str) -> bool:
        """
        广播 message 事件（文本消息统一监听通道）
        内容监听型插件（关键词回复/违禁词/自动应答等）通过 ctx.on('message', handler) 订阅，
        handler 返回 True 视为已处理（路由终止）

        多平台接入：同样按「适配器↔插件绑定」过滤订阅者——插件声明只服务某些
        适配器（或适配器配了 plugins 白名单）时，不该收到其它适配器的消息广播。
        """
        # 黑匣子：未命中 → 广播 message 事件（broadcast）—— 列出订阅了 message 事件的插件
        try:
            subs = self.framework.event_bus.subscriber_names('message')
        except Exception as _exc:
            logger.debug('读取 message 事件订阅者失败，按空处理: %s', _exc)
            subs = []
        try:
            from framework.runtime import current_event_id_var as _eid_var
            _eid = _eid_var.get()
        except Exception as _exc:
            logger.debug('读取当前事件标识失败，黑匣子记录不带 event_id: %s', _exc)
            _eid = None
        _bb_record('broadcast', plugin='router', fn='_broadcast_message_event',
                   event_id=_eid,
                   subscribers=','.join(subs),
                   msg=f"广播 message 事件，{len(subs)} 个订阅者")
        try:
            result = await self.framework.event_bus.aemit(
                'message', ev, allow=self._plugin_allowed_fn(ev))
            return result is True
        except Exception as e:
            logger.error(f"message 事件广播异常: {e}")
            return False

    def _plugin_allowed_fn(self, ev):
        """构造本事件来源下的插件允许判定函数（供事件广播过滤订阅者）。

        framework 未提供 adapter_plugin_allowed（老版本/测试桩）时返回 None=不过滤。
        """
        allowed = getattr(self.framework, 'adapter_plugin_allowed', None)
        if allowed is None:
            return None
        adapter_key = getattr(ev, 'adapter', '') or getattr(ev, 'bot_name', '') or ''

        def _fn(plugin_name):
            try:
                return bool(allowed(plugin_name, adapter_key))
            except Exception as _exc:
                logger.warning('插件适配器判定异常，按允许广播处理（fail-open）: %s', _exc)
                return True   # 判定异常不阻断广播
        return _fn
    async def _broadcast_non_text(self, event: dict, bot_name: str = 'default'):
        """
        广播无文本消息到事件总线（供插件订阅，绕开命令匹配）
        事件名：message.<消息段类型>（如 message.share）+ 通用 message.media
        载荷：Event 对象，插件可通过 ev.segments / ev.share 等访问富媒体数据
        """
        from framework.messaging.event import Event
        ev = Event(event, bot_name)
        ev._framework = self.framework
        # 提取非文本/非回复消息段类型（text/at/reply 不参与广播）
        types = {
            s.get('type') for s in ev.segments
            if s.get('type') not in ('text', 'at', 'reply')
        }
        if not types:
            return
        allow = self._plugin_allowed_fn(ev)
        for t in types:
            await self.framework.event_bus.aemit(f'message.{t}', ev, allow=allow)
        await self.framework.event_bus.aemit('message.media', ev, allow=allow)
