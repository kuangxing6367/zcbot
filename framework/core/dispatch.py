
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

"""Framework 事件分发 / 回复 / 原始消息 / notice·request / 群成员同步（自 core.py 剥离的 mixin）"""
import asyncio
import logging
import time

from framework.blackbox import new_event_id
from framework.blackbox import record as _bb_record
from framework.hooks import HookPoints
from framework.log_broker import log_broker
from framework.messaging.adapter_registry import namespace_identity
from framework.messaging.protocol import ProtocolAdapter
from framework.runtime import current_event_id_var

logger = logging.getLogger('zcbot')

# 逃逸出 worker 的通知型任务（after_message_sent / 非短路扩展点）在途上限。
# 命中时只丢弃通知，不丢弃消息本身；告警按 60s 节流，避免突发时刷屏。
PENDING_TASK_CAP = 500
_PENDING_WARN_INTERVAL = 60.0
_BIGINT_MIN = -(1 << 63)
_BIGINT_MAX = (1 << 63) - 1


def _member_identity(value):
    """群成员身份键收敛：只接受 int/str 且 int 在 BIGINT 范围内。

    与 stats_writer.register_user 同口径：dict/list 会让 key 无法哈希，
    超大 int 会让 executemany 抛 OverflowError，二者都会带崩整批正常项。
    """
    if isinstance(value, str):
        return value
    if isinstance(value, int) and _BIGINT_MIN <= value <= _BIGINT_MAX:
        return value
    return None


def _invalid_member_identity(value) -> bool:
    """None / 0 / 空串保持旧行为（由落库侧跳过）；类型或范围非法才拦。"""
    return value is not None and _member_identity(value) != value


def _warn_pending_cap(framework, point: str, count: int):
    """告警节流沿用 stats_writer 的写法：首次立即报，之后每 60s 一次。"""
    dropped = getattr(framework, '_pending_cap_dropped', 0) + 1
    framework._pending_cap_dropped = dropped
    now = time.monotonic()
    last = getattr(framework, '_last_pending_warn', 0.0)
    if dropped == 1 or now - last >= _PENDING_WARN_INTERVAL:
        framework._last_pending_warn = now
        logger.warning(
            f"在途通知任务已达上限 {PENDING_TASK_CAP}（当前 {count}，点位 {point}），"
            "本次通知被丢弃（消息本身不受影响）")


def schedule_pending_task(framework, factory, point: str):
    """在统一上限内创建并登记 fire-and-forget 任务，超限返回 None。

    factory 只在有配额时调用：超限路径不会留下未 await 的 coroutine。
    """
    pending = getattr(framework, '_pending_tasks', None)
    if pending is None:
        return factory()  # 无统一容器（测试替身）时保持原有派发行为
    if len(pending) >= PENDING_TASK_CAP:
        _warn_pending_cap(framework, point, len(pending))
        return None
    task = factory()
    pending.add(task)
    task.add_done_callback(pending.discard)
    return task


class FrameworkDispatchMixin:
    """事件分发 / 回复 / 原始消息 / notice·request / 群成员同步"""

    # 以下方法依赖 Framework.__init__ 建立的实例字段

    def _on_message_sent(self, bot_name: str, action: str, params: dict, resp: dict):
        """消息发送成功后的生命周期钩子（转发为 after_message_sent 事件）"""
        try:
            def _create():
                return self.loop.create_task(self.event_bus.aemit('after_message_sent', {
                    'bot': bot_name,
                    'action': action,
                    'params': params,
                    'response': resp,
                }))
            # 保存任务引用防止被 GC 提前回收（完成后自动移除）；超限只丢通知
            schedule_pending_task(self, _create, 'after_message_sent')
        except Exception as e:
            logger.debug(f"after_message_sent 事件派发失败: {e}")

    async def reply_text(self, target, text: str):
        """
        协议中立的"框架自动回复一条文本"统一入口（权限不足提示、关键词回复等）。
        - target 可以是内部 Event 对象或归一化事件 dict；
        - 优先调用当前接入端实现的 ProtocolAdapter.send_text（协议翻译在适配器内）；
        - 向后兼容：仅注册 api_caller、未覆写 send_text 的旧接入端，退回通用 send_msg。
        """
        def _g(key):
            if isinstance(target, dict):
                return target.get(key)
            return getattr(target, key, None)

        group_id = _g('group_id')
        user_id = _g('user_id')
        is_group = _g('is_group')
        if is_group is None:
            is_group = bool(group_id)
        source = _g('bot_name')

        # 黑匣子：准备发送（send）—— 记录发给谁（group/user/私聊），事件流第 15 步
        try:
            from framework.runtime import current_event_id_var
            _eid = current_event_id_var.get()
        except Exception as _exc:
            logger.debug('[reply_text] 捕获异常后按降级路径继续: %s', _exc)
            _eid = None
        _to = (f"群{group_id}" if group_id else f"私聊{user_id}")
        _bb_record('send', plugin='dispatch', fn='reply_text',
                   event_id=_eid, to=_to, adapter=source,
                   msg=f"准备发送文本({len(text)}字)")

        payload = {'text': text, 'group_id': group_id,
                   'user_id': user_id, 'source': source}
        # 发送前扩展点（返回 False 取消本次发送）
        try:
            if False in (await self.hooks.trigger_async(
                    HookPoints.MESSAGE_BEFORE_SEND, payload)):
                logger.warning("消息发送被扩展点 message.before_send 取消（来源=%s）" % source)
                return None
        except Exception as e:
            logger.error(f"message.before_send 扩展点异常: {e}")

        # 按事件来源选接入端（多接入端并存时不串线）；找不到再退回主接入端
        adapter = None
        try:
            adapter = self.services.adapter_for_source(source)
        except Exception as _exc:
            logger.debug('[reply_text] 捕获异常后按降级路径继续: %s', _exc)
            adapter = None
        if adapter is None:
            adapter = self.services.get('protocol_adapter')
        result = None
        # 仅当接入端确实覆写了 send_text（而非基类 unsupported 默认）时走适配器
        if adapter is not None and type(adapter).send_text is not ProtocolAdapter.send_text:
            try:
                result = await adapter.send_text(
                    text,
                    group_id=group_id if is_group else None,
                    user_id=None if is_group else user_id,
                    source=source,
                )
            except Exception as e:
                logger.warning(f"接入端 send_text 失败，回退通用调用: {e}")

        # 适配器未返回（不支持/失败）→ 回退到通用 API 调用
        if result is None:
            # 向后兼容：未实现中立 send_text 的旧接入端
            caller = self.services.get('api_caller')
            if caller is None:
                logger.debug("无可用接入端，框架自动回复被跳过")
                return None
            tgt = {'group_id': group_id} if is_group else {'user_id': user_id}
            result = await caller.acall('send_msg', **tgt, message=text)

        # 发送后扩展点
        try:
            await self.hooks.trigger_async(
                HookPoints.MESSAGE_AFTER_SEND, {**payload, 'result': result})
        except Exception as e:
            logger.error(f"message.after_send 扩展点异常: {e}")
        return result

    # 群名解析缓存：OneBot 11 的群消息事件 sender 里只有 nickname/card/role，
    # 没有 group_name（那是 get_group_info 才有的字段）。不补这一步，
    # groups_info.group_name 会一直落空，群组管理里群名整列都是空的。
    _GROUP_NAME_TTL = 1800          # 命中后缓存时长（秒）
    _GROUP_NAME_TTL_MISS = 300      # 没取到名字时的重试间隔（秒）
    _GROUP_NAME_CACHE_MAX = 2000    # 条目上限，防长期运行无界增长
    _GROUP_NAME_TIMEOUT = 3.0       # 单次查询超时（秒），不能拖慢消息分发

    async def _resolve_group_name(self, bot_name: str, group_id, adapter_key: str) -> str:
        """取群名：先查缓存，再向适配器要 get_group_info。

        全程吞异常并返回空串——群名只是展示用的附带信息，任何查询失败
        都不该影响消息分发本身。
        """
        if group_id is None:
            return ''
        cache = getattr(self, '_group_name_cache', None)
        if cache is None:
            cache = self._group_name_cache = {}

        key = (str(adapter_key or ''), str(group_id))
        now = time.time()
        hit = cache.get(key)
        if hit is not None and hit[1] > now:
            return hit[0]

        name = ''
        try:
            adapter = self.services.adapter_for_source(bot_name)
            if adapter is not None and hasattr(adapter, 'acall'):
                info = await asyncio.wait_for(
                    adapter.acall('get_group_info', bot=bot_name,
                                  group_id=group_id, no_cache=False),
                    timeout=self._GROUP_NAME_TIMEOUT)
                if isinstance(info, dict):
                    # 兼容 {"data": {...}} 与已解包的扁平两种返回形状
                    data = info.get('data') if isinstance(info.get('data'), dict) else info
                    name = str(data.get('group_name') or '')[:200]
        except Exception as e:
            logger.debug(f"查询群名失败 group={group_id}: {e}")

        # 缓存清理：先清过期项，仍超限就整体重置（比逐条淘汰简单且够用）
        if len(cache) >= self._GROUP_NAME_CACHE_MAX:
            alive = {k: v for k, v in cache.items() if v[1] > now}
            if len(alive) >= self._GROUP_NAME_CACHE_MAX:
                alive = {}
            self._group_name_cache = cache = alive
        cache[key] = (name, now + (self._GROUP_NAME_TTL if name else self._GROUP_NAME_TTL_MISS))
        return name

    async def dispatch_event(self, event: dict, wait: bool = False):
        """
        协议适配器入口：将转换后的内部事件送入分层缓冲，由后台 worker 异步处理。
        - 入队即返回，适配器回调不被慢处理阻塞；
        - L1 512KB 内存主缓冲满 → 溢出到 sqlite 持久化缓冲（data/event_buffer.db）；
          sqlite 写不过来 → L3 4MB 内存兜底；全满 → 日志告警并丢弃新事件（保老弃新）
        - wait=True：等待该事件处理完成（测试 / 终端同步语义用，阻塞进 L1 保持背压）
        - worker 未启动（单元测试直接调用 / 停机后新事件）时退化为同步处理，保持向后兼容
        """
        # 【踩坑保佑】v1.15.0 入站重放去重
        # 坑：归一化之后入队之前拦截，被拦事件不占缓冲槽  →  dispatch_event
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

        bot_name = event.get('bot_name', 'default')

        # 黑匣子：在契约补齐（归一化会浅拷贝成新对象）之前，先在原始事件上嵌入稳定
        # 事件代号。normalize_event 的 out = dict(raw) 浅拷贝会把该键带过去，于是
        # 归一化前后的对象共用同一 event_id，整条事件流链路恒不断链。
        if '_bb_eid' not in event:
            event['_bb_eid'] = new_event_id()

        # 接入端契约补齐：接入端只交出有把握的字段，这里补成标准形状
        # （消息段规范归一、sender 补全、notice_type 别名归位…）。
        # 幂等：已合规的事件二次归一化不改变内容。
        try:
            from framework.messaging.contract import normalize_event as _normalize_event
            adapter = self.services.adapter_for_source(event.get('bot_name'))
            event = _normalize_event(event, adapter)
            bot_name = event.get('bot_name') or 'default'
        except Exception as e:
            logger.debug(f"事件契约补齐失败，按原样分发: {e}")

        # 入站可靠性守卫：断线重连重放去重 + 消息流限流（详见 docs/进阶/可靠性与限流.md）。
        # 放在入队前——被拦掉的事件不占用分层缓冲槽；守卫自身异常必须放行，绝不吞事件。
        try:
            guard = getattr(self, '_inbound_guard', None)
            if guard is None:
                from framework.messaging.inbound_guard import InboundGuard
                guard = InboundGuard(getattr(self, 'config', {}).get('reliability', {}) or {})
                self._inbound_guard = guard
            allowed, reason, notify = guard.check(event, bot_name)
            if not allowed:
                if reason == 'dedup':
                    logger.debug("入站消息去重：跳过重放事件（bot=%s, message_id=%s）",
                                 bot_name, event.get('message_id'))
                else:
                    logger.warning("入站消息限流：丢弃事件（bot=%s, %s）", bot_name, reason)
                    if notify:
                        try:
                            await self.reply_text(event, guard.rl_notify)
                        except Exception as e:
                            logger.debug("限流提示回复失败（不影响限流判定）: %s", e)
                return
        except Exception as e:
            logger.error("入站可靠性守卫异常，已放行事件: %s", e)

        # 多源去重：与上面的重放去重正交、默认关。开启后，同一条消息被多份配置/
        # 多个 bot 各收到一次时只处理首条；默认逐个处理，绝不误伤。
        # 只登记「已通过重放去重与限流」的事件，语义上只对真正要处理的消息去重。
        # 风险见 docs/进阶/可靠性与限流.md（内容相同的真实消息可能被误判丢弃）。
        try:
            _ms_guard = getattr(self, '_inbound_guard', None)
            if _ms_guard is not None and not _ms_guard.check_multisource(event):
                logger.warning(
                    "多源去重：丢弃跨实例重复事件（bot=%s, message_id=%s）。"
                    "若这是两条不同用户发的相同内容，请关闭 reliability.multisource_dedup.enabled",
                    bot_name, event.get('message_id'))
                return
        except Exception as e:
            logger.error("多源去重异常，已放行事件: %s", e)

        # 事件进入内核前的扩展点（任何 handler 返回 False 即丢弃该事件）
        try:
            if False in (await self.hooks.trigger_async(
                    HookPoints.EVENT_BEFORE_DISPATCH, event, bot_name)):
                # 运维可见：该扩展点会真正丢弃事件，生产默认 INFO/WARNING 下必须能看到，
                # 否则会出现"消息凭空消失却查不到任何线索"的隐性吞。
                logger.warning(
                    "事件被扩展点 event.before_dispatch 拦截并丢弃（bot=%s）："
                    "若怀疑消息消失，请排查该扩展点的注册方" % bot_name)
                return
        except Exception as e:
            logger.error(f"event.before_dispatch 扩展点异常: {e}")

        # worker 未启动（单元测试 / 停机收尾）→ 直接同步处理
        if not self._event_workers or not self._running:
            await self._process_event(event)
            return

        # 黑匣子：事件进入内核（ingest）—— 记录类型与来源，作为事件流第 1 步
        _bb_record('ingest', plugin='dispatch', fn='dispatch_event',
                   event_id=event.get('_bb_eid'),
                   adapter=bot_name,
                   src=f"群{event.get('group_id')}" if event.get('group_id')
                       else f"私聊{event.get('user_id')}",
                   msg=f"type={event.get('type') or event.get('post_type')} seq={event.get('_seq')}")

        # 黑匣子：入队前记录缓冲水位（是否在等待 / 溢出）—— 事件流第 2 步，wait 与否都记录。
        # 必须在 put 之前写入：wait=True 时 put 后的 await done 会一直阻塞到 worker 处理完、
        # 其 dequeue/done 等帧都已落盘，若 enqueue 写在 await 之后会被排到 dequeue 之后，
        # 既破坏 ingest→enqueue→dequeue 的链路顺序，也会让 stuck_at 误判"卡在入队"。
        try:
            bs = self._event_buffer.stats()
            l1_full = bs.get('l1_bytes', 0) >= bs.get('l1_max_bytes', 1)
            waiting = l1_full or bs.get('l1_items', 0) >= (self._event_buffer.l1_max_items or 1)
            queue_summary = (f"L1={bs.get('l1_items')}/{self._event_buffer.l1_max_items}"
                             f" L3={bs.get('l3_items')} L2={bs.get('l2_pending')}"
                             f" drop={bs.get('dropped')}")
        except Exception as _exc:
            logger.debug('[dispatch_event] 捕获异常后按降级路径继续: %s', _exc)
            waiting = False
            queue_summary = ''
        _bb_record('enqueue', plugin='dispatch', fn='dispatch_event',
                   event_id=event.get('_bb_eid'),
                   waiting=waiting, queue=queue_summary,
                   msg=f"已入队{'（缓冲满，溢出/等待）' if waiting else ''}")

        if wait:
            done = asyncio.get_running_loop().create_future()
            await self._event_buffer.put(event, done)
            await done
        else:
            await self._event_buffer.put(event, None)

    async def _event_worker_loop(self, worker_id: int):
        """事件缓冲消费者：取事件并处理（单个事件异常不影响 worker 存活）。

        event_queue.workers=1 → 直连事件缓冲（零额外开销）；
        workers>1 → 从本 worker 的会话分片队列取（同群/同用户事件保序、
        跨会话并行），队列由 _event_distributor_loop 投递。
        """
        # 【踩坑保佑】v1.8.1 事件按会话分片并行
        # 坑：停机以_event_pipeline_empty判定，不丢在途事件  →  _event_worker_loop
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

        shard_q = (self._shard_queues[worker_id]
                   if self._shard_queues is not None else None)
        while True:
            if not self._running and self._event_pipeline_empty():
                break  # 停机信号 + 管线已空 → 退出
            try:
                if shard_q is not None:
                    event, done, source = await shard_q.get()
                else:
                    event, done, source = await self._event_buffer.get_async()
            except asyncio.CancelledError:
                raise
            cancelled = False
            try:
                # 黑匣子：worker 取出事件（dequeue）—— 记录取自哪一层与队列剩余
                try:
                    bs = self._event_buffer.stats()
                    remain = bs.get('l1_items', 0) + bs.get('l3_items', 0) + bs.get('l2_pending', 0)
                except Exception as _exc:
                    logger.debug('[_event_worker_loop] 捕获异常后按降级路径继续: %s', _exc)
                    remain = None
                _bb_record('dequeue', plugin='dispatch', fn='worker',
                           event_id=event.get('_bb_eid'), msg=f"worker={worker_id} 层={source} 在途≈{remain}")
                await self._process_event(event)
            except asyncio.CancelledError:
                cancelled = True
                raise
            except Exception as e:
                logger.error(f"事件处理异常（worker {worker_id}）: {e}", exc_info=True)
            finally:
                # 停机取消不等于处理成功：不能给 wait=True 的调用方假回执（round_06 P0）
                if not cancelled and done is not None and not done.done():
                    done.set_result(True)
                self._event_buffer.task_done(source)

    def _shard_of(self, event) -> int:
        """会话分片路由：同群/同私聊/同 bot（无会话信息的通知等）固定同一分片。

        保证同会话事件 FIFO 保序（session/防刷/命令状态机依赖顺序）；
        不同会话打散到各 worker 并行处理。返回 worker 下标。

        先做 64 位黄金比例乘散列再异或折叠低位：整数会话号直接用 `n % w`
        会让 111/222/333 这类同余群号全挤进一个分片、并行退化回单 worker。
        """
        if isinstance(event, dict):
            key = event.get('group_id') or event.get('user_id') \
                or event.get('self_id') or 0
        else:
            key = 0
        if isinstance(key, int):
            h = (key * 0x9E3779B97F4A7C15) & 0xFFFFFFFFFFFFFFFF
        else:
            # 攻击者可把 user_id/group_id 塞成 dict/list 等不可哈希值；
            # 直接 hash(key) 会抛 TypeError 且逃逸出分发器循环，静默打死整个事件管线。
            try:
                h = hash(key) & 0xFFFFFFFFFFFFFFFF
            except TypeError:
                h = hash(repr(key)) & 0xFFFFFFFFFFFFFFFF
        h ^= h >> 32
        h ^= h >> 16
        return h % len(self._shard_queues)

    async def _event_distributor_loop(self):
        """事件分发器：从事件缓冲逐条取出，按会话分片投入对应 worker 队列。

        - 每事件盖内部唯一代号 event['_seq']（0~9_999_999 轮转，追踪/对账用）；
        - 分片队列满时 await put 背压（传导回 L1 → 触发溢出分层），不丢事件；
        - task_done 记账仍由 worker 处理完调用：wait_drained 的统一在途计数
          覆盖「已出 L1、在分片队列/处理中」的事件，停机不丢。
        """
        # 【踩坑保佑】v1.8.1 事件按会话分片并行
        # 坑：_seq按会话键哈希投worker，同群同用户FIFO保序  →  _event_distributor_loop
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

        while True:
            try:
                event, done, source = await self._event_buffer.get_async()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                # 分发器是常驻任务：任何非取消异常都不能让它退出，否则后续事件
                # 全部滞留缓冲、wait=True 永久挂起且日志没有任何线索。
                logger.error("事件分发器取事件失败，已重试: %s", e, exc_info=True)
                await asyncio.sleep(0)
                continue
            self._event_seq = (self._event_seq + 1) % 10_000_000
            if isinstance(event, dict):
                event['_seq'] = self._event_seq
            try:
                await self._shard_queues[self._shard_of(event)].put(
                    (event, done, source))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                # 单条畸形事件投递失败：记日志 + 立刻回执该事件，让调用方和
                # task_done 都能收尾；分发器继续跑下一条，绝不整条管线停摆。
                logger.error("事件分发器投递失败，已跳过该事件: %s", e, exc_info=True)
                if done is not None and not done.done():
                    done.set_result(True)
                self._event_buffer.task_done(source)

    def _event_pipeline_empty(self) -> bool:
        """事件管线是否已空（缓冲三层 + 全部分片队列，worker 停机判定用）"""
        if not self._event_buffer.empty_all():
            return False
        if self._shard_queues is not None:
            return all(q.empty() for q in self._shard_queues)
        return True

    async def _process_event(self, event: dict):
        """
        事件处理主体：按类型分流 meta / message / notice / request。
        （原 dispatch_event 核心逻辑，入队改造后由 worker 调用）
        """
        event_type = event.get('type', '') or event.get('post_type', '')
        bot_name = event.get('bot_name', 'default')

        # 事件关联 ID：把事件的稳定标识注入 contextvar，使本次事件处理跨度内
        # （router 路由、event_bus 派发、插件 handler 内的日志）都能按 event_id 串联。
        # _bb_eid 在 dispatch_event 入队时生成；为空时（极早期事件）不注入。
        _eid = event.get('_bb_eid')
        _eid_token = current_event_id_var.set(_eid) if _eid else None
        try:
            # 黑匣子：事件分类（classify）—— 事件流第 4 步，记录类型与文本预览
            _bb_record('classify', plugin='dispatch', fn='_process_event',
                       event_id=event.get('_bb_eid'),
                       msg=f"type={event_type} msg_type={event.get('message_type','')}")
            logger.debug("dispatch_event: type=%s bot=%s msg_type=%s",
                         event_type, bot_name, event.get('message_type', ''))

            # 元事件 → 广播
            if event_type == 'meta_event':
                meta_type = event.get('sub_type', 'unknown')
                await self.event_bus.aemit(f'meta.{meta_type}', event)
                return

            # 消息事件 → 路由
            if event_type == 'message':
                if await self._dispatch_raw_message_handlers(event, bot_name):
                    return

                from framework.messaging.event import _extract_text
                raw_message = _extract_text(event.get('message', ''))
                # 预提取文本随事件携带：router 构造 Event 时直接复用，
                # 避免同一消息段数组被遍历两次（热路径优化）
                event['_msg_text'] = raw_message
                message_type = event.get('message_type', 'unknown')
                user_id = event.get('user_id', 0)
                group_id = event.get('group_id')
                # sender 键存在但值为 None（或非 dict）时 event.get 不会回退，
                # 后续 .get()/dict(sender) 会崩掉整条消息（审计 D-6-1）
                sender = event.get('sender')
                if not isinstance(sender, dict):
                    sender = {}

                log_raw = self.config.get('log', {}).get('log_raw_message', True)
                if log_raw:
                    log_broker.log_message(bot_name, message_type, user_id, group_id,
                                           raw_message, event.get('message_id'))
                else:
                    source = f"群{group_id}" if group_id else f"私聊{user_id}"
                    log_broker.log('message', 'INFO',
                                   f"[{bot_name}] {message_type} {source}: (原始内容未记录)",
                                   {'bot': bot_name, 'message_type': message_type,
                                    'user_id': user_id, 'group_id': group_id})

                adapter_key = event.get('adapter') or bot_name
                # 群名回填：事件里没有就问适配器要一次（带缓存），否则群组管理
                # 的群名一列永远是空。回填后同步写回 event，路由层也能读到。
                if message_type == 'group' and not sender.get('group_name'):
                    gname = await self._resolve_group_name(bot_name, group_id, adapter_key)
                    if gname:
                        sender = {**sender, 'group_name': gname}
                        event['sender'] = sender
                self.stats_writer.register_user(
                    user_id, sender, message_type, group_id, adapter_key=adapter_key)
                # 注：message.classified 扩展点由 router.route() 内部发出——
                # Event 对象在路由内构造、分类也只在那里回填，本层拿不到 ev
                # （此处 event 仍是原始 dict，直接读 .category 会 AttributeError）。
                await self.router.route(event, bot_name)

            elif event_type == 'notice':
                await self._handle_notice(event, bot_name)
            elif event_type == 'request':
                await self._handle_request(event, bot_name)
        finally:
            # 事件处理后扩展点（无论是否提前返回都会触发）
            try:
                await self.hooks.trigger_async(
                    HookPoints.EVENT_AFTER_DISPATCH, event, bot_name)
            except Exception as e:
                logger.error(f"event.after_dispatch 扩展点异常: {e}")
            finally:
                if _eid_token is not None:
                    current_event_id_var.reset(_eid_token)

    def register_raw_message_handler(self, plugin_name: str, handler, priority: int = 50):
        """注册插件原始消息处理器（同插件同 handler 去重，按优先级升序）"""
        for item in self._raw_message_handlers:
            if item['plugin_name'] == plugin_name and item['handler'] == handler:
                return
        self._raw_message_handlers.append({
            'plugin_name': plugin_name,
            'priority': priority,
            'handler': handler,
        })
        self._raw_message_handlers.sort(key=lambda x: x['priority'])

    def unregister_raw_message_handlers(self, plugin_name: str):
        """移除某插件的全部原始消息处理器（插件卸载时调用）"""
        self._raw_message_handlers = [
            item for item in self._raw_message_handlers
            if item['plugin_name'] != plugin_name
        ]

    def _raw_handler_timeout(self):
        """原始消息处理器超时（秒，None=不限制）

        配置：framework.raw_handler_timeout，默认 10s，<=0 表示不限制。
        这些 handler 是串行按优先级调用的，任一卡住会阻塞整条消息链，
        故统一加超时保护（超时后跳过该插件，继续下一个）。
        """
        try:
            cfg = (self.config or {}).get('framework', {})
            timeout = float(cfg.get('raw_handler_timeout', 10.0))
        except (TypeError, ValueError, AttributeError):
            return 10.0
        return timeout if timeout > 0 else None

    def _workflow_resolve_timeout(self):
        """工作流解析超时（秒，None=不限制）

        配置：framework.workflow_resolve_timeout，默认 2s，<=0 表示不限制。
        解析本身是同步内存操作，正常毫秒级完成；一旦 store 卡在 IO 或超大
        快照上，必须给消息分发设上界，避免拖住整个事件循环。
        """
        try:
            cfg = (self.config or {}).get('framework', {})
            timeout = float(cfg.get('workflow_resolve_timeout', 2.0))
        except (TypeError, ValueError, AttributeError):
            return 2.0
        return timeout if timeout > 0 else None

    async def _dispatch_raw_message_handlers(self, data: dict, bot_name: str) -> bool:
        """
        按插件优先级分发原始消息事件（未提取纯文本、含全部消息段）
        任一 handler 返回 True 表示"已接管"（框架跳过该消息的后续处理，选择性使用）；
        返回 None/False 表示未处理，消息继续走正常流程。单个 handler 异常不影响其他。
        单个 handler 超时（默认 10s）同样只跳过该插件，不拖垮后续 handler。
        """
        if not self._raw_message_handlers:
            return False
        # 黑匣子：原始消息处理器评估（raw_handlers）—— 列出订阅了原始消息的插件
        _bb_record('raw_handlers', plugin='dispatch', fn='_dispatch_raw_message_handlers',
                   event_id=data.get('_bb_eid'),
                   subscribers=','.join(it['plugin_name'] for it in self._raw_message_handlers),
                   msg=f"{len(self._raw_message_handlers)} 个原始消息处理器候选")
        timeout = self._raw_handler_timeout()

        # 工作流：按 QQ 过滤原始消息处理器。无工作流时全部放行。
        _wf_store = getattr(self, 'workflow_store', None)
        _wf_plan = None
        if _wf_store is not None:
            wf_timeout = self._workflow_resolve_timeout()
            try:
                from framework.workflow import resolve as _wf_resolve
                if wf_timeout is None:
                    _wf_plan = _wf_resolve(
                        _wf_store, data.get('user_id'), data.get('group_id'))
                else:
                    # 解析是同步调用：放到线程里跑，超时只放弃等待结果，
                    # 不再让卡住的 store 阻塞事件循环（线程本身无法强制终止）。
                    _wf_plan = await asyncio.wait_for(
                        asyncio.to_thread(
                            _wf_resolve, _wf_store,
                            data.get('user_id'), data.get('group_id')),
                        timeout=wf_timeout)
            except (asyncio.TimeoutError, TimeoutError):
                logger.warning('原始消息工作流解析超时（>%.2fs），按全部放行继续',
                               wf_timeout)
            except Exception as _wf_exc:
                logger.warning('原始消息工作流解析失败（按全部放行继续）: %s', _wf_exc)

        for item in list(self._raw_message_handlers):
            if _wf_plan is not None and not _wf_plan.allows(item['plugin_name']):
                continue
            # 多平台接入：适配器↔插件双向绑定白名单（不受当前适配器允许的插件直接跳过）
            # 注：本 mixin 的 self 即 Framework 本体（同 self.hooks / self.router 的用法），
            #     不是 self.framework；用 getattr 取以兼容没有该方法的桩/老实例。
            _allowed = getattr(self, 'adapter_plugin_allowed', None)
            if _allowed is not None and not _allowed(
                    item['plugin_name'], data.get('adapter') or bot_name):
                continue
            handler = item['handler']
            try:
                if asyncio.iscoroutinefunction(handler):
                    result = await asyncio.wait_for(
                        handler(data, bot_name), timeout=timeout)
                else:
                    # 注意：wait_for 超时不会终止已在线程中执行的同步 handler
                    # （线程池任务无法强制取消），仅保证事件循环不被拖住
                    result = await asyncio.wait_for(
                        asyncio.to_thread(handler, data, bot_name), timeout=timeout)
                if result is True:
                    _bb_record('handler_exit', plugin=item['plugin_name'],
                               fn='raw_message', event_id=data.get('_bb_eid'),
                               msg='原始消息接管，后续流程跳过')
                    log_broker.log_plugin(item['plugin_name'], '原始消息接管', {
                        'bot': bot_name,
                        'message_type': data.get('message_type', ''),
                        'user_id': data.get('user_id', 0),
                        'group_id': data.get('group_id'),
                    })
                    return True
            except (asyncio.TimeoutError, TimeoutError):
                logger.error(
                    f"[{item['plugin_name']}] 原始消息处理器超时"
                    f"（>{timeout}s），已跳过该插件继续执行后续处理器")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"[{item['plugin_name']}] 原始消息处理器异常: {e}", exc_info=True)
        return False

    async def _handle_notice(self, data: dict, bot_name: str = 'default'):
        """处理通知事件

        广播两次：协议原名 + 规范名。
        原名（notice.group_increase）保住既有插件的订阅；
        规范名（notice.group_member_increase）让新插件能跨协议订阅同一事件。
        两者同名时只广播一次。
        """
        notice_type = data.get('notice_type', '')
        await self.event_bus.aemit(f'notice.{notice_type}', data)
        canonical = data.get('notice_type_canonical')
        if canonical and canonical != notice_type:
            await self.event_bus.aemit(f'notice.{canonical}', data)

        # 群成员增加/减少：进入批量同步队列（后台合并写库，热路径零线程切换零 DB）
        if notice_type == 'group_increase':
            self._enqueue_member_sync('join', data)
        elif notice_type == 'group_decrease':
            self._enqueue_member_sync('leave', data)

    def _member_sync_drop_invalid(self, reason: str):
        self._member_sync_invalid = getattr(self, '_member_sync_invalid', 0) + 1
        # 坏 notice 可高频到达：告警节流，避免把日志通道打爆
        now = time.monotonic()
        last = getattr(self, '_member_sync_invalid_warn', 0.0)
        if self._member_sync_invalid == 1 or now - last >= 60.0:
            self._member_sync_invalid_warn = now
            logger.warning("群成员同步%s，已丢弃（累计 %d 条）", reason,
                           self._member_sync_invalid)

    def _enqueue_member_sync(self, kind: str, data: dict):
        """群成员同步入队（非阻塞，队列满时丢弃并计数）

        额外携带 adapter_key（事件来源连接标识），供落库时按多平台接入命名空间改写
        group/user 身份键，与 stats_writer 自动注册、Event.role 查询保持一致。
        """
        raw_group_id = data.get('group_id')
        raw_user_id = data.get('user_id')
        adapter_key = data.get('adapter') or ''
        if not isinstance(adapter_key, str):
            self._member_sync_drop_invalid('请求 adapter_key 非法')
            return
        if _invalid_member_identity(raw_group_id) or _invalid_member_identity(raw_user_id):
            self._member_sync_drop_invalid('请求身份键非法')
            return
        try:
            self._member_sync_queue.put_nowait(
                (kind, raw_group_id, raw_user_id, adapter_key))
        except asyncio.QueueFull:
            self._member_sync_dropped += 1
            now = time.monotonic()
            last = float(getattr(self, '_member_sync_last_drop_warn', 0.0) or 0.0)
            if self._member_sync_dropped == 1 or now - last >= 60.0:
                self._member_sync_last_drop_warn = now
                logger.warning(
                    f"群成员同步队列已满，累计丢弃 {self._member_sync_dropped} 条同步请求")

    async def _member_sync_loop(self):
        """后台批量写库任务：周期性把队列中的群成员同步合并落库（DB 在线程中执行）"""
        while True:
            try:
                await asyncio.sleep(self._member_sync_interval)
                await asyncio.to_thread(self._flush_member_sync)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"群成员同步批量写库异常: {e}")
                await asyncio.sleep(1)

    def _flush_member_sync(self):
        """合并队列中的群成员同步请求并批量落库（在线程中执行，语义同原来单条 SQL）

        多平台接入命名空间开启时，group_id/user_id 按 ``<uuid>@<id>`` 改写，
        与 stats_writer 自动注册、Event.role 查询完全对齐（关闭时键不变，旧行为等价）。
        """
        joins = {}   # (group_id, user_id) -> True（INSERT IGNORE 幂等）
        leaves = set()
        ns_enabled = self.multi_platform_namespace()
        reg = getattr(self, 'adapter_registry', None) if ns_enabled else None
        while True:
            try:
                kind, group_id, user_id, adapter_key = self._member_sync_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            # 队列里可能残留旧版本/其他生产者放入的坏键：逐行收敛并隔离，
            # 不让一条坏 notice 带崩同批正常成员（P0）。
            if (_invalid_member_identity(group_id) or _invalid_member_identity(user_id)
                    or not isinstance(adapter_key, str)):
                self._member_sync_drop_invalid('队列项身份键非法')
                continue
            if not user_id:
                continue       # 与旧行为一致：空用户不入批
            group_id = _member_identity(group_id)
            user_id = _member_identity(user_id)
            try:
                if ns_enabled:
                    group_id = namespace_identity(reg, adapter_key, True, group_id)
                    user_id = namespace_identity(reg, adapter_key, True, user_id)
                key = (group_id, user_id)
                if kind == 'join':
                    joins[key] = True
                    leaves.discard(key)
                elif kind == 'leave':
                    leaves.add(key)
                    joins.pop(key, None)
            except Exception as e:
                self._member_sync_drop_invalid('单行入批失败')
                logger.debug('群成员同步单行入批异常: %r', e)
        if joins:
            self._write_member_rows(
                "INSERT IGNORE INTO group_members (group_id, user_id) VALUES (%s, %s)",
                list(joins.keys()), '批量同步群成员加入')
        if leaves:
            self._write_member_rows(
                "DELETE FROM group_members WHERE group_id = %s AND user_id = %s",
                list(leaves), '批量同步群成员离开')

    def _write_member_rows(self, sql: str, rows: list, label: str):
        """批量写群成员；整批失败时逐行隔离，坏行不影响同批正常项。

        与 stats_writer._execute_many_resilient 同策略：正常路径仍是一次
        execute_many，只在失败时退化为逐行（坏身份键 / 超大整数不再清空整批）。
        """
        if not rows:
            return
        try:
            self.db.execute_many(sql, rows)
            return
        except Exception as e:
            logger.warning(f"{label} 整批写入失败（{len(rows)} 行），转为逐行隔离: {e!r}")
        ok = bad = 0
        first_error = None
        for row in rows:
            try:
                self.db.execute_many(sql, [row])
                ok += 1
            except Exception as row_exc:
                bad += 1
                if first_error is None:
                    first_error = repr(row_exc)
                if bad >= 20 and ok == 0:
                    logger.error(f"{label} 连续 {bad} 行失败，疑似数据库不可用，中止本批")
                    break
        if bad:
            logger.error(f"{label} 逐行完成：成功 {ok} 行，丢弃 {bad} 行，首个错误 {first_error}")

    async def _handle_request(self, data: dict, bot_name: str = 'default'):
        """处理请求事件"""
        request_type = data.get('request_type', '')
        await self.event_bus.aemit(f'request.{request_type}', data)
