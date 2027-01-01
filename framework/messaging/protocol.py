"""
协议适配器接口 + 服务注册表
框架核心通过此模块定义服务契约，官方/第三方插件实现并注册。

设计目标：framework 核心不认识任何具体协议（OneBot/HTTP/自定义…），
它只面向 ProtocolAdapter 抽象与 ServiceRegistry 编程。
"""
import asyncio
import logging
import threading
from abc import ABC, abstractmethod
from typing import Any

from framework.hooks import HookPoints
from framework.messaging.contract import (
    CAP_TEXT,
    Capabilities,
    as_capabilities,
    contract_report,
    normalize_event,
    validate_adapter,
)
from framework.messaging.segments import (
    normalize_message,
    segments_to_text,
    to_outgoing,
)

logger = logging.getLogger('zcbot')


class ProtocolAdapter(ABC):
    """协议适配器抽象基类（OneBot/HTTP/自定义协议等）"""
    # 【踩坑保佑】可靠性与限流 出站闸门
    # 坑：不挂在插件API上  →  ProtocolAdapter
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


    # 接入端唯一 id（连接页/多接入端场景按此引用；子类可覆写）
    adapter_id: str = ''

    @abstractmethod
    async def handle_event(self, raw_event: dict, bot_name: str) -> dict | None:
        """
        将原始协议事件转换为框架内部事件格式
        :return: 内部事件 dict，或 None 表示丢弃
        """
        ...

    @abstractmethod
    async def call_api(self, action: str, bot: str = None, **params) -> dict:
        """调用协议 API（异步，协议侧必须实现）"""
        ...

    @abstractmethod
    def get_connected_bots(self) -> list:
        """返回已连接的来源/实例列表"""
        ...

    def get_known_bots(self) -> list:
        """返回本接入端已知的来源标识（含当前在线）。

        默认等同在线列表。连接断开 / 重连抖动时，积压事件可能晚于连接关闭
        才被处理；适配器可覆写保留历史来源（如 OneBot 的 bot_1..bot_n），
        供 ServiceRegistry.adapter_for_source 在在线匹配落空时仍归属到本
        适配器，避免消息响应因查不到来源适配器而失败（也不会跨协议端串线）。
        """
        try:
            return list(self.get_connected_bots() or [])
        except Exception as _exc:
            logger.debug('[get_known_bots] 捕获异常后按降级路径继续: %s', _exc)
            return []

    @abstractmethod
    def start(self):
        """启动适配器"""
        ...

    @abstractmethod
    async def stop(self):
        """停止适配器"""
        ...

    # ─────────────────────────────────────────────────────────────
    # 消息契约（可选实现，基类给全套兜底）
    #
    # 内核对"一条消息"只有一种形状：规范消息段列表
    # [{'type': 'text'|'image'|'voice'|..., 'data': {...}}].
    # 接入端只需在两个方向各做一个翻译，其余由基类兜底：
    #
    #   原生协议 ──normalize_incoming──▶ 规范段 ──▶ ev.segments（插件）
    #   插件 message ──▶ 规范段 ──to_native──▶ 原生协议（发送）
    #
    # 不实现也能跑：基类默认把入站消息交给通用归一化器（能识别 OneBot 段
    # 数组与 CQ 码），出站原样透传规范段。但那样附件/语音多半会丢，
    # 所以接入端应当实现这两个方法——契约自检会点名没实现的。
    # ─────────────────────────────────────────────────────────────

    def capabilities(self) -> Capabilities:
        """
        能力自述：本接入端能收/能发什么。

        默认只声明"文本"；子类应当如实声明，插件据此决定要不要发图片、
        要不要挂按钮，而不是发出去才发现协议不支持。
        """
        return Capabilities(inbound=[CAP_TEXT], outbound=[CAP_TEXT])

    def supports(self, cap: str, direction: str = 'out') -> bool:
        """能力查询：`adapter.supports('voice', 'in')`"""
        try:
            return as_capabilities(self.capabilities()).supports(cap, direction)
        except Exception as _exc:
            # 适配器故障不等于「能力不支持」：DEBUG 级默认不可见，插件会
            # 静默去掉图片/语音能力（审计 D-12-1）。提升到 WARNING 并保持
            # 返回 False 的兼容性。
            logger.warning('[supports] 能力查询失败（按不支持处理）: %s', _exc)
            return False

    def normalize_incoming(self, raw_message) -> list:
        """
        入站翻译：协议原生消息 → 规范消息段列表。

        默认实现交给通用归一化器（OneBot 段数组 / CQ 码 / 纯文本）。
        子类应覆写以保留本协议的附件、语音、贴纸等语义。
        """
        return normalize_message(raw_message)

    def to_native(self, segments: list):
        """
        出站翻译：规范消息段 → 协议原生消息结构。

        默认原样返回（OneBot 系接入端可直接吃规范段）。
        QQ 官方这类需要 msg_type+media 结构的应当覆写。
        """
        return segments

    def finalize_event(self, raw_event: dict, bot_name: str) -> dict:
        """
        接入端在 handle_event() 尾部调用：按契约补齐事件形状。

        只补缺失项，不覆盖接入端已给出的字段。返回新 dict（不改原对象）。
        """
        return normalize_event(raw_event, self, self._connection_id())

    def incoming_text(self, raw_message) -> str:
        """入站消息 → 纯文本（接入端拼事件时省得自己提取）"""
        return segments_to_text(self.normalize_incoming(raw_message))

    def outgoing(self, message):
        """出站消息 → 协议原生结构（统一入口，内部走 to_native）"""
        return to_outgoing(message, self)

    # ─────────────────────────────────────────────────────────────
    # 连接自描述（可选）：WebUI /api/connection 据此动态渲染配置表单，
    # 内核不再写死任何具体协议的字段/文案。
    # ─────────────────────────────────────────────────────────────

    def get_connection_info(self) -> dict | None:
        """
        返回本接入端的连接描述；None 表示无可配置端点。

        约定形状：
        {
            "id": "onebot",                 # 唯一 id（缺省用 adapter_id/类名）
            "name": "OneBot 11 反向 WS",     # 显示名
            "config_section": "onebot",      # config.yaml 段名（可编辑配置所在）
            "fields": [                      # 可编辑字段（顺序即表单顺序）
                {"key": "listen_host", "label": "监听地址", "type": "string"},
                {"key": "listen_port", "label": "监听端口", "type": "number"},
                {"key": "access_token", "label": "Access Token", "type": "password"},
            ],
            "restart_keys": ["listen_host", "listen_port"],  # 改动需重启才生效
            "endpoint_hint": "ws://{host}:{port}/ws",        # 可选：接入地址提示
            "guide": "……接入说明……",                         # 可选：多行指引
            "status_extra": {"ws_port": 6830},                # 可选：并入 status
        }
        """
        return None

    def _connection_id(self) -> str:
        info = None
        try:
            info = self.get_connection_info()
        except Exception as _exc:
            logger.debug('[_connection_id] 捕获异常后按降级路径继续: %s', _exc)
            info = None
        if isinstance(info, dict) and info.get('id'):
            return str(info['id'])
        return self.adapter_id or type(self).__name__

    # ─────────────────────────────────────────────────────────────
    # api_caller 服务统一契约
    # 接入端把自己注册为 services['api_caller'] 后，ctx.api()/aapi() 会调用
    # 下面的 call/acall。基类提供"转发到 call_api"的默认实现，使任何适配器
    # 无需重复样板即可满足契约（同步 call 自动桥接到框架主事件循环）。
    # ─────────────────────────────────────────────────────────────

    async def acall(self, action: str, bot: str = None, **params) -> dict:
        """异步动作调用（默认转发到 call_api，发送类动作经出站闸门）"""
        fw = getattr(self, 'framework', None)
        if fw is not None and getattr(fw, 'hooks', None) is not None:
            try:
                await fw.hooks.trigger_async(
                    HookPoints.ACTION_BEFORE, action, params, bot)
            except Exception as e:
                logger.error(f"action.before 扩展点异常: {e}")
        from framework.messaging.outbound_guard import gate as _out_gate
        result = await _out_gate.execute_async(
            action, bot, params, lambda: self.call_api(action, bot, **params))
        if fw is not None and getattr(fw, 'hooks', None) is not None:
            try:
                await fw.hooks.trigger_async(
                    HookPoints.ACTION_AFTER, action, params, bot, result)
            except Exception as e:
                logger.error(f"action.after 扩展点异常: {e}")
        return result

    def call(self, action: str, bot: str = None, **params) -> dict:
        """同步动作调用（供 Web/executor 线程使用，内部桥接到主事件循环）"""
        fw = getattr(self, 'framework', None)
        if fw is not None and getattr(fw, 'hooks', None) is not None:
            try:
                fw.hooks.trigger_sync(HookPoints.ACTION_BEFORE, action, params, bot)
            except Exception as e:
                logger.error(f"action.before 扩展点异常: {e}")

        def _invoke():
            coro = self.call_api(action, bot, **params)
            loop = getattr(fw, 'loop', None) if fw else None
            if loop is not None and loop.is_running():
                try:
                    running = asyncio.get_running_loop()
                except RuntimeError:
                    running = None
                if running is loop:
                    # 同步 call() 在 async handler 内被调用：run_coroutine_threadsafe
                    # 会把协程投回「正阻塞在 result(15) 上的同一个循环」，必然等满
                    # 15 秒再超时，且期间整个消息处理冻结。立即拒绝并给出改法。
                    coro.close()
                    return {"status": "failed", "retcode": -1,
                            "msg": "同步 call() 不能在 async handler 内使用，请改用 await acall()"}
                try:
                    return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=15)
                except TimeoutError as e:
                    # 这 15s 是「等结果」的超时：协程可能已经把消息发出去了。
                    # 按错误码契约属于 -2（超时/可能已送达，不重试）。旧实现
                    # 把包括超时在内的所有异常统一标成 -3（确定没发出去才重试），
                    # 闸门据此重发，产生重复消息。
                    return {"status": "failed", "retcode": -2,
                            "msg": f"调用结果等待超时: {e}"}
                except Exception as e:
                    logger.debug('[_invoke] 捕获异常后按降级路径继续: %s', e)
                    return {"status": "failed", "retcode": -3, "msg": str(e)}
            # 没有可复用的运行循环时，在本线程临时运行（极少路径）
            try:
                return asyncio.run(coro)
            except Exception as e:
                logger.debug('[_invoke] 捕获异常后按降级路径继续: %s', e)
                return {"status": "failed", "retcode": -3, "msg": str(e)}

        from framework.messaging.outbound_guard import gate as _out_gate
        result = _out_gate.execute_sync(action, bot, params, _invoke)
        if fw is not None and getattr(fw, 'hooks', None) is not None:
            try:
                fw.hooks.trigger_sync(HookPoints.ACTION_AFTER, action, params, bot, result)
            except Exception as e:
                logger.error(f"action.after 扩展点异常: {e}")
        return result

    # ─────────────────────────────────────────────────────────────
    # 协议中立的"主动发送一条文本"能力
    # 框架自身需要发文本时（如权限不足提示、关键词自动回复）统一走这里，
    # 由具体协议把它翻译成本协议动作；无主动发送能力的接入端（如纯事件
    # 注入端 http_inject）沿用默认实现，返回 unsupported 而不是抛异常。
    # ─────────────────────────────────────────────────────────────

    async def send_text(self, text: str, *, user_id=None, group_id=None,
                        source: str = None) -> dict:
        """
        发送一条纯文本消息（协议中立）。
        :param text: 文本内容
        :param user_id: 私聊目标
        :param group_id: 群目标
        :param source: 来源实例名（多账号场景）
        :return: 协议返回；默认表示当前接入端不支持主动发送
        """
        return {"status": "unsupported", "retcode": -10,
                "msg": "当前接入端不支持主动发送文本"}


class ActionProxy:
    """
    协议中立的动作调用代理（兜底用）。

    当接入端没有注册专用的 API 封装对象（如 services['onebot_api']）时，
    ctx.actions / ctx.onebot / 其它便捷面通过本代理把"任意属性访问"翻译成
    一次 api_caller 动作调用。它本身不含任何协议知识，只是机械转发。
    """

    def __init__(self, caller, default_bot=None):
        object.__setattr__(self, '_caller', caller)
        object.__setattr__(self, '_default_bot', default_bot)

    def _resolve_bot(self, bot):
        return bot or object.__getattribute__(self, '_default_bot')

    def call(self, action: str, bot=None, **params):
        return self._caller.call(action, bot=self._resolve_bot(bot), **params)

    async def acall(self, action: str, bot=None, **params):
        return await self._caller.acall(action, bot=self._resolve_bot(bot), **params)

    def __getattr__(self, action: str):
        # 以"动作名"动态生成同步调用方法
        def _method(bot=None, **params):
            return self._caller.call(action, bot=self._resolve_bot(bot), **params)
        _method.__name__ = action
        return _method


class ServiceRegistry:
    """
    服务注册表：官方插件注册自身为核心能力
    核心框架通过 get() 获取服务，不直接 import 官方插件代码
    """

    def __init__(self):
        self._services: dict[str, Any] = {}
        self._adapters: dict[str, ProtocolAdapter] = {}
        # 适配器表与来源归属表的并发保护：注册/卸载可能在别的线程执行
        # （热重载、适配器管理器），而 routing 热路径会并发读。
        self._adapters_lock = threading.RLock()
        # 来源 → (adapter_id, adapter 实例)：来源曾明确归属某适配器后记住，
        # 在线列表抖动期间按归属兜底（仍限定同一适配器，不跨协议端串线）。
        self._source_owners: dict[str, tuple[str, ProtocolAdapter]] = {}
        # 服务就绪回调（一次性）：name -> [handle, ...]
        # handle 为不透明 dict：{'name', 'callback', 'state'}
        self._ready_callbacks: dict[str, list] = {}
        self._ready_lock = threading.Lock()
        # 适配器注册回调（多平台接入）：每注册一个协议适配器即触发一次，
        # 由 Framework 注入，负责把适配器登记进 drive 表并绑定稳定 uuid。
        # 异常不向外抛，避免阻断适配器注册流程。
        self.on_adapter_registered = None  # Optional[Callable[[ProtocolAdapter], None]]

    def register(self, name: str, service: Any):
        """注册服务（官方插件调用）；同名服务的就绪回调在此同步触发"""
        if name in self._services:
            logger.warning(f"服务 [{name}] 已注册，将被覆盖")
        self._services[name] = service
        # 协议适配器按 adapter_id 汇总（多接入端可并存；protocol_adapter 键仍取最后注册者）
        if isinstance(service, ProtocolAdapter):
            self._register_adapter(service)
        logger.debug(f"服务已注册: [{name}]")
        # 触发等待该服务就绪的一次性回调（如 session 等调度器服务）。
        # service 为 None 也触发——显式 register(None) 表示「插件已处理但被禁用」，
        # 等待方据此给出警告而非无限挂起。回调在注册线程同步执行，异常不外抛。
        self._fire_ready(name, service)

    def _register_adapter(self, adapter: ProtocolAdapter) -> str:
        """登记一个协议适配器进来源路由表（不占服务键）。

        供 register() 与单插件多实例（register_adapter）共用：按
        _connection_id() 汇总，清掉被替换实例的陈旧来源归属，再做契约自检
        并通知 Framework 登记 drive 表。
        """
        aid = adapter._connection_id()
        with self._adapters_lock:
            self._adapters[aid] = adapter
            stale = [s for s, (o_aid, o_ad) in self._source_owners.items()
                     if o_aid == aid and o_ad is not adapter]
            for s in stale:
                self._source_owners.pop(s, None)
        self._check_contract(adapter, aid)
        # 多平台接入：通知 Framework 把该适配器登记进 drive 表（自动分配稳定 uuid）
        cb = self.on_adapter_registered
        if callable(cb):
            try:
                cb(adapter)
            except Exception as e:
                logger.warning(f"适配器注册回调异常 [{aid}]: {e}")
        return aid

    def register_adapter(self, adapter: ProtocolAdapter) -> str:
        """登记额外的协议适配器实例（不占服务键、不与主适配器互斥）。

        单插件多实例（如 onebot.instances[]）时，主实例仍占 protocol_adapter
        单键；其余实例经此登记，使 adapter_for_source 能按来源命中任一实例。
        """
        if not isinstance(adapter, ProtocolAdapter):
            raise TypeError('register_adapter 需要 ProtocolAdapter 实例')
        return self._register_adapter(adapter)

    @staticmethod
    def _check_contract(adapter, aid: str):
        """
        接入端契约自检：加载时跑一遍，缺能力/翻译器不合规直接点名告警。

        只告警不拦人——第三方接入端可能是最小实现，拦了直接起不来；
        但问题必须在日志里看得见，别等线上出了怪事才排查。
        """
        try:
            issues = validate_adapter(adapter)
        except Exception as e:
            logger.warning(f"接入端 [{aid}] 契约自检异常: {e}")
            return
        if not issues:
            return
        for issue in issues:
            logger.warning(f"接入端契约 [{aid}]: {issue}")

    def get(self, name: str, default=None):
        """获取服务（核心框架/插件调用）"""
        return self._services.get(name, default)

    def has(self, name: str) -> bool:
        """检查服务是否已注册"""
        return name in self._services

    def remove(self, name: str):
        """移除服务"""
        svc = self._services.pop(name, None)
        if isinstance(svc, ProtocolAdapter):
            aid = svc._connection_id()
            with self._adapters_lock:
                if self._adapters.get(aid) is svc:
                    self._adapters.pop(aid, None)
                    stale = [s for s, (_, owner) in self._source_owners.items()
                             if owner is svc]
                    for s in stale:
                        self._source_owners.pop(s, None)

    def all(self) -> dict:
        """返回所有已注册服务"""
        return dict(self._services)

    # ---- 服务就绪回调（明确的“服务就绪”机制，替代固定延迟重试）----

    def call_when_ready(self, name: str, callback) -> dict:
        """登记一次性服务就绪回调：服务已注册时立即同步执行 callback(service)，
        否则挂起，待 register(name, ...) 时在注册线程同步触发（每个句柄只触发一次）。

        :param name: 服务名（如 'scheduler'）
        :param callback: callback(service)，service 可能为 None（服务方显式禁用）
        :return: 不透明句柄，供 cancel_ready 取消（停用时清理，避免迟到注册）
        """
        if not callable(callback):
            raise TypeError(f"服务 [{name}] 的就绪回调必须可调用")
        handle = {'name': name, 'callback': callback, 'state': 'pending'}
        with self._ready_lock:
            if name in self._services:
                handle['state'] = 'fired'
            else:
                self._ready_callbacks.setdefault(name, []).append(handle)
        if handle['state'] == 'fired':
            self._run_ready_callback(handle, self._services.get(name))
        return handle

    def cancel_ready(self, handle) -> bool:
        """取消尚未触发的就绪回调（插件停用时调用，防止停用后迟到注册任务）。
        已触发 / 已取消的句柄返回 False。"""
        if not isinstance(handle, dict):
            return False
        with self._ready_lock:
            if handle.get('state') != 'pending':
                return False
            handle['state'] = 'cancelled'
            pending = self._ready_callbacks.get(handle.get('name'))
            if pending:
                try:
                    pending.remove(handle)
                except ValueError:
                    pass
                if not pending:
                    self._ready_callbacks.pop(handle.get('name'), None)
        return True

    def _fire_ready(self, name: str, service: Any):
        """register 时触发该服务挂起中的就绪回调（锁内摘除、锁外执行，避免死锁）"""
        with self._ready_lock:
            handles = self._ready_callbacks.pop(name, None)
            if not handles:
                return
            for h in handles:
                h['state'] = 'fired'
        for h in handles:
            self._run_ready_callback(h, service)

    @staticmethod
    def _run_ready_callback(handle: dict, service: Any):
        """执行就绪回调：异常仅记录日志，绝不影响注册流程"""
        try:
            handle['callback'](service)
        except Exception as e:
            logger.exception(
                f"服务 [{handle.get('name')}] 就绪回调异常: {e}")

    def protocol_adapters(self) -> dict[str, ProtocolAdapter]:
        """全部已注册协议适配器 {adapter_id: adapter}（连接页/状态聚合用）"""
        with self._adapters_lock:
            out = dict(self._adapters)
        # protocol_adapter 键上的当前主适配器兜底（未走过 register 的场景）
        primary = self._services.get('protocol_adapter')
        if isinstance(primary, ProtocolAdapter):
            out.setdefault(primary._connection_id(), primary)
        return out

    def adapter_contracts(self) -> dict[str, dict]:
        """全部接入端的契约摘要 {adapter_id: 能力/翻译器/问题}，面板与排错用"""
        return {aid: contract_report(ad)
                for aid, ad in self.protocol_adapters().items()}

    def primary_adapter(self) -> ProtocolAdapter | None:
        """当前主接入端（services['protocol_adapter']）"""
        primary = self._services.get('protocol_adapter')
        return primary if isinstance(primary, ProtocolAdapter) else None

    def adapter_for_source(self, source: str | None) -> ProtocolAdapter | None:
        """
        按事件来源名（event.bot_name / current_source_var）找到对应适配器。
        多接入端并存时，自动回复/ctx.actions 应走事件来源那一侧，避免串线。
        """
        # 【踩坑保佑】v1.7.0 多接入端串线
        # 坑：按事件来源选适配器，不再固定onebot或后加载者  →  adapter_for_source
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

        if not source:
            return None
        with self._adapters_lock:
            adapters = list(self._adapters.values())
        primary = self._services.get('protocol_adapter')
        if isinstance(primary, ProtocolAdapter) and \
                all(a is not primary for a in adapters):
            adapters.append(primary)

        # 1) 当前在线来源匹配（多接入端并存时精确命中）
        for adapter in adapters:
            if source in self._bots_of(adapter, 'get_connected_bots'):
                self._remember_source(source, adapter)
                return adapter
        # 2) 适配器自身的 bot_name 固定标识
        for adapter in adapters:
            if getattr(adapter, 'bot_name', None) == source:
                self._remember_source(source, adapter)
                return adapter
        # 3) 已知历史来源：连接关闭/重连抖动后积压事件仍归属原适配器
        for adapter in adapters:
            if source in self._bots_of(adapter, 'get_known_bots'):
                self._remember_source(source, adapter)
                return adapter
        # 4) 之前明确归属过的同一适配器兜底（绝不放宽到其它协议端）
        entry = self._source_owners.get(source)
        if entry is not None:
            aid, owner = entry
            alive = self._is_adapter_alive(aid, owner, primary)
            if alive:
                logger.debug(
                    '[adapter_for_source] 来源 [%s] 当前不在线，按已记录归属 [%s] 兜底',
                    source, aid)
                return owner
        return None

    @staticmethod
    def _bots_of(adapter, attr: str) -> list:
        """安全读取适配器的来源列表；适配器异常按空列表处理。"""
        try:
            fn = getattr(adapter, attr, None)
            if not callable(fn):
                return []
            return list(fn() or [])
        except Exception as _exc:
            logger.debug('[adapter_for_source] %s 异常: %s', attr, _exc)
            return []

    def _remember_source(self, source: str, adapter: ProtocolAdapter):
        """记录来源的适配器归属（带容量上限，防长期运行无限增长）。"""
        try:
            aid = adapter._connection_id()
        except Exception as _exc:
            logger.debug('[adapter_for_source] 读取 adapter_id 失败: %s', _exc)
            return
        with self._adapters_lock:
            self._source_owners[source] = (aid, adapter)
            if len(self._source_owners) > 4096:
                self._source_owners.pop(next(iter(self._source_owners)), None)

    def _is_adapter_alive(self, aid: str, owner, primary) -> bool:
        """归属缓存是否仍指向登记中的实例（被移除/替换后失效）。"""
        with self._adapters_lock:
            current = self._adapters.get(aid)
        if current is owner:
            return True
        return isinstance(primary, ProtocolAdapter) and primary is owner
