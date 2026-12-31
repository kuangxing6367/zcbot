"""
多轮会话管理器（官方插件）
为插件提供内置的多轮对话能力：wait_for / create_session
"""
import asyncio
import logging
import threading
import time
from contextlib import asynccontextmanager

logger = logging.getLogger('zcbot')

__plugin_meta__ = {
    "name": "多轮会话管理器",
    "version": "1.0.0",
    "author": "ZCBOT",
    "desc": "内置多轮会话：ctx.wait_for() / ctx.create_session()",
    "priority": 0,
    "official": True,
    "process": "host",
}

_DEFAULT_TIMEOUT = 60
_MAX_SESSIONS = 5000


def _resolve_future(fut, value):
    """线程安全地给 asyncio.Future 设结果。

    on_raw_message 由框架经 asyncio.to_thread 在工作线程调用，cleanup 也可能
    在调度线程执行。直接在工作线程 fut.set_result() 不是线程安全的，也不会
    唤醒事件循环的 selector，主循环里的 await 只能干等到超时。统一转交给
    future 所属循环的 call_soon_threadsafe；若本来就在该循环线程内则直接设值。
    循环已关闭时静默放弃。
    """
    if fut is None or fut.done():
        return
    try:
        loop = fut.get_loop()
    except Exception:
        return
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if running is loop:
        if not fut.done():
            fut.set_result(value)
        return
    try:
        def _set():
            if not fut.done():
                fut.set_result(value)
        loop.call_soon_threadsafe(_set)
    except RuntimeError:
        # 事件循环已关闭，无人等待
        pass


class Session:
    """单个会话对象"""

    def __init__(self, session_id: str, framework, event, timeout: float = 60,
                 manager=None):
        self.session_id = session_id
        self._framework = framework
        self._manager = manager
        self.event = event
        self.timeout = timeout
        self.data = {}
        self._future = None
        self._expires = 0
        self._closed = False

    async def wait(self, timeout: float = None) -> dict:
        """等待用户下一条消息"""
        if self._closed:
            return None
        t = timeout if timeout is not None else self.timeout
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._future = fut
        self._expires = time.time() + t
        # 每轮 ask 都要把新的 future 注册回管理器：消息到达时 on_raw_message
        # 解析的是管理器里那条记录，旧实现只更新 self._future，管理器仍拿着
        # 上一轮的旧 future，导致 create_session 的多轮会话永远等不到回复。
        if self._manager is not None:
            with self._manager._lock:
                self._manager._sessions[self.session_id] = {
                    'future': fut,
                    'expires': self._expires,
                    'handler': None,
                    'session': self,
                }
        try:
            return await asyncio.wait_for(fut, t)
        except TimeoutError:
            if self._manager is not None:
                with self._manager._lock:
                    entry = self._manager._sessions.get(self.session_id)
                    if entry is not None and entry.get('future') is fut:
                        self._manager._sessions.pop(self.session_id, None)
            return None

    async def ask(self, prompt: str, timeout: float = None) -> dict:
        """发送提示并等待回复"""
        target = {'group_id': self.event.group_id} if self.event.is_group else {'user_id': self.event.user_id}
        await self._framework.api_caller.acall('send_msg', **target, message=prompt)
        return await self.wait(timeout)

    def close(self):
        """关闭会话"""
        self._closed = True
        _resolve_future(self._future, None)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.close()


class SessionManager:
    """会话管理器"""

    def __init__(self, framework):
        self.framework = framework
        self._sessions = {}
        self._lock = threading.Lock()

    def _session_key(self, event) -> str:
        gid = getattr(event, 'group_id', None) or 0
        uid = getattr(event, 'user_id', 0)
        return f"{uid}:{gid}"

    async def wait_for(self, ctx, event, prompt=None, timeout=_DEFAULT_TIMEOUT, handler=None):
        """
        等待用户下一条消息
        :param ctx: 插件上下文
        :param event: 当前事件
        :param prompt: 可选提示消息（自动发送）
        :param timeout: 超时秒数
        :param handler: 可选过滤 handler(raw_event) -> bool
        :return: 消息 dict 或 None（超时）
        """
        if prompt:
            target = {'group_id': event.group_id} if event.is_group else {'user_id': event.user_id}
            await self.framework.api_caller.acall('send_msg', **target, message=prompt)

        key = self._session_key(event)
        loop = asyncio.get_running_loop()
        fut = loop.create_future()

        with self._lock:
            if len(self._sessions) >= _MAX_SESSIONS:
                self._cleanup_locked()
            # 清理后仍满时必须拒绝：否则全是未过期会话时上限形同虚设，
            # 会话数会一直贴着 5000 增长。返回 None 与超时语义一致。
            if len(self._sessions) >= _MAX_SESSIONS:
                logger.warning(
                    '[session] 会话数已达上限 %d，拒绝新建会话 %s',
                    _MAX_SESSIONS, key,
                )
                return None
            self._sessions[key] = {
                'future': fut,
                'expires': time.time() + timeout,
                'handler': handler,
            }

        try:
            return await asyncio.wait_for(fut, timeout)
        except TimeoutError:
            with self._lock:
                self._sessions.pop(key, None)
            return None

    def create_session(self, ctx, event, timeout=60) -> Session:
        """创建会话对象"""
        key = self._session_key(event)
        return Session(key, self.framework, event, timeout, manager=self)

    @asynccontextmanager
    async def session_context(self, ctx, event, timeout=60):
        """会话上下文管理器"""
        sess = self.create_session(ctx, event, timeout)
        key = sess.session_id
        # 先占位但不预建 future：真正的 future 由 Session.wait() 每轮创建并
        # 注册进来；wait 开始前到达的消息按普通消息放行。
        with self._lock:
            self._sessions[key] = {
                'future': None,
                'expires': time.time() + timeout,
                'handler': None,
                'session': sess,
            }
        try:
            yield sess
        finally:
            sess.close()
            with self._lock:
                entry = self._sessions.get(key)
                if entry is not None and entry.get('session') is sess:
                    self._sessions.pop(key, None)

    def on_raw_message(self, raw_event: dict, bot_name: str) -> bool:
        """原始消息拦截：检查是否有等待中的会话"""
        uid = raw_event.get('user_id', 0)
        gid = raw_event.get('group_id') or 0
        key = f"{uid}:{gid}"

        with self._lock:
            waiter = self._sessions.get(key)

        if waiter is None:
            return False

        fut = waiter.get('future')
        if fut is None or fut.done():
            return False

        handler = waiter.get('handler')
        if handler is not None:
            try:
                if asyncio.iscoroutinefunction(handler):
                    # 本方法由框架经 asyncio.to_thread 在工作线程调用，线程内无
                    # 事件循环，异步 handler 须派发回主循环并同步等待结果
                    loop = getattr(self.framework, 'loop', None)
                    if loop is not None and loop.is_running():
                        consume = asyncio.run_coroutine_threadsafe(
                            handler(raw_event), loop).result(timeout=10)
                    else:
                        consume = True
                else:
                    consume = handler(raw_event)
            except Exception as _exc:
                logger.debug('[on_raw_message] 捕获异常后按降级路径继续: %s', _exc)
                consume = True
            if not consume:
                return False

        # 填充 Session 对象的 data（如果有）
        session = waiter.get('session')
        if session:
            session.data['_raw'] = raw_event

        with self._lock:
            self._sessions.pop(key, None)
        _resolve_future(fut, raw_event)
        return True

    def _cleanup_locked(self):
        """清理过期会话"""
        now = time.time()
        for sid in [s for s, w in self._sessions.items() if w['expires'] < now]:
            w = self._sessions.pop(sid, None)
            if w:
                _resolve_future(w.get('future'), None)

    def cleanup(self):
        """定时清理"""
        with self._lock:
            self._cleanup_locked()

    def active_count(self) -> int:
        with self._lock:
            return len(self._sessions)


_manager = None
_fw = None                # unregister() 无 ctx 入参，register 时留存框架引用
_ready_handle = None      # 调度器服务就绪回调句柄（停用时可取消）


def register(ctx):
    """注册会话管理器"""
    global _manager, _fw, _ready_handle
    fw = ctx._framework
    _fw = fw

    session_cfg = fw.config.get('session', {})
    if session_cfg.get('enabled') is False:
        ctx.log("会话管理器已禁用 (session.enabled: false)")
        fw.services.register('session_manager', None)
        return

    # 防御：重复 register（插件重载）先清理旧状态，避免旧就绪回调 / 旧原始消息处理器残留
    if _ready_handle is not None:
        fw.services.cancel_ready(_ready_handle)
        _ready_handle = None
    try:
        fw.unregister_raw_message_handlers('session_manager')
    except Exception as _exc:
        logger.debug('[register] 捕获异常后按降级路径继续: %s', _exc)

    _manager = SessionManager(fw)
    fw.services.register('session_manager', _manager)

    # 注册原始消息拦截（priority=0，最先执行）
    fw.register_raw_message_handler('session_manager', _manager.on_raw_message, priority=0)

    # 定时清理任务：等「调度器服务就绪」回调后再注册。
    # 替代旧 threading.Timer(2.0) 固定延迟——旧法存在竞态：定时器触发时调度器可能
    # 仍未就绪（清理任务丢失）；插件停用后定时器线程还会残留并在停用后迟到注册。
    # 现语义：调度器已注册则立即注册一次；未注册则挂起，待其 register 时触发一次；
    # 调度器显式禁用（register None）时同样触发一次并在此告警跳过。
    def _register_cleanup_task(scheduler):
        if scheduler is None:
            ctx.log("调度器未加载，跳过清理任务注册", level="warning")
            return
        scheduler.add_plugin_task({
            'plugin_name': 'session',
            'cron_expression': '*/5 * * * *',
            'handler': '_cleanup_task',
            'handler_name': '_cleanup_task',
            'description': '清理过期会话',
        })

    _ready_handle = fw.services.call_when_ready('scheduler', _register_cleanup_task)

    ctx.log("会话管理器已就绪")


def _cleanup_task():
    """定时清理过期会话"""
    if _manager:
        _manager.cleanup()


def unregister():
    """停用会话管理器：取消未触发的就绪回调、移除已注册的清理任务、
    摘除原始消息处理器与服务注册——停用后无残留线程、无重复任务。"""
    global _manager, _fw, _ready_handle
    fw = _fw
    if fw is not None:
        # 1) 调度器尚未就绪：取消挂起的就绪回调（停用后不再注册清理任务）
        if _ready_handle is not None:
            try:
                fw.services.cancel_ready(_ready_handle)
            except Exception as _exc:
                logger.debug('[unregister] 捕获异常后按降级路径继续: %s', _exc)
            _ready_handle = None
        # 2) 清理任务已注册：从调度器移除（幂等，未注册时为空操作）
        scheduler = fw.services.get('scheduler')
        if scheduler is not None:
            try:
                scheduler.remove_plugin_tasks('session')
            except Exception as _exc:
                logger.debug('[unregister] 捕获异常后按降级路径继续: %s', _exc)
        # 3) 摘除原始消息处理器（旧 manager 的绑定方法会把它钉在内存里）
        try:
            fw.unregister_raw_message_handlers('session_manager')
        except Exception as _exc:
            logger.debug('[unregister] 捕获异常后按降级路径继续: %s', _exc)
        # 4) 摘除服务注册：停用后 ctx.wait_for() 明确报「未加载」而非继续用死对象
        try:
            fw.services.remove('session_manager')
        except Exception as _exc:
            logger.debug('[unregister] 捕获异常后按降级路径继续: %s', _exc)
    _manager = None
    _fw = None
