"""
OneBot 11 协议适配器（官方插件）
将 OneBot WS 事件转换为框架内部格式，提供 API 调用能力

本模块是 OneBot 协议专属实现，框架核心（framework/）不包含任何 OneBot 代码：
- WebSocket 接入 / 连接管理 / API 调用通道都在本插件内；
- 标准动作封装见同目录 onebot_api.py；
- 通过 framework.messaging.protocol.ProtocolAdapter 抽象与 ServiceRegistry 接入框架。
"""
import asyncio
import importlib.util
import json
import logging
import os
import threading
import uuid
from urllib.parse import parse_qs, urlparse

import websockets

from framework.core.event_buffer import EventBuffer
from framework.messaging.protocol import ProtocolAdapter
from framework.security.hardening import (
    InputRejected,
    sanitize_adapter_event,
    strict_json_object,
    token_ok,
)

logger = logging.getLogger('zcbot')

__plugin_meta__ = {
    "name": "OneBot 11 适配器",
    "version": "1.0.0",
    "author": "ZCBOT",
    "desc": "OneBot 11 协议适配：WebSocket 连接 + API 调用",
    "priority": 0,
    "official": True,
    # 双进程归属：协议接入基础设施，只在「核心进程」与单进程加载，宿主进程排除
    "process": "core",
}

# 同目录加载标准动作封装（core 插件以合成模块名装载，不能用常规相对导入）
def _load_sibling_onebot_api():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'onebot_api.py')
    spec = importlib.util.spec_from_file_location(
        'core_plugin_onebot_adapter_api', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.OneBotAPI


OneBotAPI = _load_sibling_onebot_api()

# websockets 版本兼容
_WS_VERSION = tuple(int(p) for p in websockets.__version__.split('.')[:2])
_WS_MAJOR = _WS_VERSION[0] if _WS_VERSION else 0

_MAX_CONCURRENT_EVENTS = 64
# 有序分发链的积压上限：进 EventBuffer 分层缓冲前的最后一道闸。可经
# core_plugins.yaml → onebot.max_pending_events 覆盖（此处仅为缺省值）
_MAX_PENDING_EVENTS = 4096
# 分发层字节闸门：与条数闸门配套，防「条数未满但大事件（base64 图等）撑爆内存」。
# onebot 原始 payload 单条可达数 MB，4096 条条数未到即可吃光内存。缺省 64MB 足够兜底
# 瞬态积压（下游卡住时）又不会误伤正常小消息突发。可经 onebot.max_pending_bytes 覆盖。
_MAX_PENDING_BYTES = 64 * 1024 * 1024
# WS 单帧上限：websockets 库默认 1MiB，大报文（base64 图等）会以 1009 断链。
# 可经 onebot.max_frame_size 覆盖（缺省 16MB）
_DEFAULT_MAX_FRAME_SIZE = 16 * 1024 * 1024
# 历史来源名保留上限：连接断开/重连后，积压事件仍要能按来源名归属回本适配器
# （adapter_for_source 兜底），但不无限增长；保留最近 N 个连接名足够覆盖积压周期。
_MAX_KNOWN_BOTS = 1024

_SENT_ACTIONS = ('send_msg', 'send_group_msg', 'send_private_msg')

# 是否记录发送到 OneBot11 的消息内容（register 时从框架配置填充，缺省 True）
_log_sent_message = None


def _should_log_sent_message() -> bool:
    return True if _log_sent_message is None else _log_sent_message


# ── 内部事件格式 ────────────────────────────────────────────────

def normalize_event(raw: dict, bot_name: str) -> dict | None:
    """将 OneBot 11 事件转换为框架内部格式"""
    # 【踩坑保佑】v1.7.3 分发层字节闸门
    # 坑：条数闸门挡不住数MB单条payload吃光内存  →  normalize_event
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

    post_type = raw.get('post_type', '')
    if not post_type:
        return None

    # 自身消息回显：NapCat / go-cqhttp / Lagrange 都能把机器人自己发出的消息
    # 也上报上来（post_type=message_sent，或 message 且 user_id==self_id）。
    # 不过滤会形成自激：机器人发的消息进管线 → 命中命令前缀 → 再发一条 → 无限循环。
    # 这是社区里最常见的「机器人自己刷屏」成因，且在日志里看起来完全正常。
    if post_type == 'message_sent':
        logger.debug('[%s] 忽略自身消息回显 message_sent id=%s',
                     bot_name, raw.get('message_id'))
        return None
    self_id = raw.get('self_id')
    if (post_type == 'message' and self_id is not None
            and str(raw.get('user_id')) == str(self_id)):
        logger.debug('[%s] 忽略 self_id 发出的消息 id=%s',
                     bot_name, raw.get('message_id'))
        return None

    event = {
        'type': post_type,
        'sub_type': raw.get(f'{post_type}_type', ''),
        'message_type': raw.get('message_type', ''),
        'user_id': raw.get('user_id', 0),
        'group_id': raw.get('group_id'),
        'message_id': raw.get('message_id'),
        'message': raw.get('message', ''),
        'sender': raw.get('sender', {}),
        'bot_name': bot_name,
        'adapter': 'onebot',
        'raw': raw,
    }
    # 预算事件尺寸并随事件携带：入队热路径（EventBuffer._size_of）将直接 O(1) 取该值，
    # 不再每条事件重复做浅层估算。算法与 framework.core.event_buffer.EventBuffer._size_of
    # 的浅层回退逐字对齐（message 段 / sender / 顶层字段含 raw），保证带预存值与不预存两种
    # 事件的水位判断一致；命中 1MB 重尾即截断，防超大事件拖慢预算本身。
    # 注：onebot 归一化不再携带冗余的 raw_message（段数组 + 完整 raw 已包含全部信息），
    # 故此处仅计 message / sender / 顶层字段；其他仍产出 raw_message 的适配器由 _size_of 回退计入。
    _sz = 64  # 结构体固定开销
    _msg = event.get('message')
    if isinstance(_msg, (list, tuple)):
        for _seg in _msg:
            if isinstance(_seg, dict):
                _d = _seg.get('data')
                if isinstance(_d, dict):
                    # 数 data 内所有字符串值（text/file/url……），抓 base64 大图重尾
                    for _dv in _d.values():
                        if isinstance(_dv, str):
                            _sz += len(_dv)
                        if _sz > (1 << 20):
                            break
                else:
                    _sz += 24
            else:
                _sz += 24
            if _sz > (1 << 20):
                break
    elif isinstance(_msg, str):
        _sz += len(_msg)
    elif isinstance(_msg, dict):
        for _sv in _msg.values():
            _sz += len(_sv) if isinstance(_sv, str) else 8
    else:
        _sz += 64
    for _k, _v in event.items():
        if _k in ('message', 'raw_message', '_est_size'):
            continue
        _sz += len(_k)
        if isinstance(_v, str):
            _sz += len(_v)
        elif isinstance(_v, dict):
            for _sv in _v.values():
                _sz += len(_sv) if isinstance(_sv, str) else 8
        else:
            _sz += 8
    event['_est_size'] = _sz
    return event


# ── WebSocket 连接管理 ─────────────────────────────────────────

def _extract_token(path, headers):
    token = ''
    if headers:
        auth = headers.get('Authorization', '') or headers.get('authorization', '')
        if auth.startswith(('Bearer ', 'bearer ')):
            token = auth[7:]
    if not token and path:
        try:
            qs = parse_qs(urlparse(path).query)
            if 'access_token' in qs:
                token = qs['access_token'][0]
        except Exception as _exc:
            logger.warning('[_extract_token] 捕获异常后按降级路径继续: %s', _exc)
    return token


def _get_request_path(ws, path=None):
    if path is not None:
        return path
    try:
        return ws.request.path
    except (AttributeError, Exception) as _exc:
        logger.debug('[_get_request_path] 捕获异常后按降级路径继续: %s', _exc)
    try:
        return ws.path
    except (AttributeError, Exception) as _exc:
        logger.debug('[_get_request_path] 捕获异常后按降级路径继续: %s', _exc)
    return '/'


def _get_request_headers(ws):
    for attr in ('request_headers', 'headers'):
        try:
            return getattr(ws, attr)
        except (AttributeError, Exception) as _exc:
            logger.debug('[_get_request_headers] 捕获异常后按降级路径继续: %s', _exc)
    try:
        return ws.request.headers
    except (AttributeError, Exception) as _exc:
        logger.debug('[_get_request_headers] 捕获异常后按降级路径继续: %s', _exc)
    return {}


def _get_header_value(headers, name: str) -> str:
    if not headers:
        return ''
    try:
        v = headers.get(name) or headers.get(name.lower()) or headers.get(name.upper())
        if v:
            return str(v)
    except Exception as _exc:
        logger.debug('[_get_header_value] 捕获异常后按降级路径继续: %s', _exc)
    lname = name.lower()
    for k, val in headers.items():
        try:
            if str(k).lower() == lname:
                return str(val)
        except Exception as _exc:
            logger.debug('[_get_header_value] 捕获异常后按降级路径继续: %s', _exc)
            continue
    return ''


# ── Bot 连接 ──────────────────────────────────────────────────

class BotConnection:
    """单个 OneBot 连接的 API 调用通道"""

    def __init__(self, name: str):
        self.name = name
        self._ws = None
        self._ws_server = None
        self._pending = {}
        self._responses = {}

    def set_ws(self, ws):
        self._ws = ws

    def set_ws_server(self, ws_server):
        self._ws_server = ws_server

    @property
    def connected(self):
        return self._ws is not None

    async def acall(self, action: str, **params) -> dict:
        if not self.connected or self._ws_server is None:
            return {"status": "failed", "retcode": -1, "msg": f"[{self.name}] WebSocket 未连接"}

        echo = str(uuid.uuid4())
        payload = {"action": action, "params": params, "echo": echo}
        event = asyncio.Event()
        self._pending[echo] = event

        try:
            success = await self._ws_server.asend(self.name, payload)
            if not success:
                return {"status": "failed", "retcode": -3, "msg": "发送失败"}

            if action in _SENT_ACTIONS:
                if _should_log_sent_message():
                    msg = params.get('message', '')
                    target = f"群{params.get('group_id')}" if 'group_id' in params else f"私聊{params.get('user_id')}"
                    logger.info(f"[{self.name}] 发送消息 → {target}: {str(msg)[:200]}")

            try:
                await asyncio.wait_for(event.wait(), timeout=10)
            except TimeoutError:
                return {"status": "failed", "retcode": -2, "msg": "请求超时"}

            return self._responses.pop(echo, {})
        except Exception as e:
            logger.debug('[acall] 捕获异常后按降级路径继续: %s', e)
            return {"status": "failed", "retcode": -3, "msg": str(e)}
        finally:
            self._pending.pop(echo, None)

    def call(self, action: str, **params) -> dict:
        loop = getattr(self._ws_server, 'loop', None) if self._ws_server else None
        if loop is None or not loop.is_running():
            return {"status": "failed", "retcode": -1, "msg": "主事件循环未运行"}
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            # 同 ProtocolAdapter.call：别把协程投回自己阻塞着的循环。
            return {"status": "failed", "retcode": -1,
                    "msg": "同步 call() 不能在 async handler 内使用，请改用 await acall()"}
        try:
            future = asyncio.run_coroutine_threadsafe(self.acall(action, **params), loop)
            return future.result(timeout=15)
        except Exception as e:
            logger.debug('[call] 捕获异常后按降级路径继续: %s', e)
            return {"status": "failed", "retcode": -3, "msg": str(e)}

    def on_response(self, data: dict):
        echo = data.get("echo")
        # echo 必须是可哈希标量；list/dict 会在这里抛 TypeError 并打掉整条连接
        try:
            hash(echo)
        except TypeError:
            return
        if echo and echo in self._pending:
            self._responses[echo] = data
            self._pending[echo].set()


# ── API 调用器 ────────────────────────────────────────────────

class ApiCaller:
    """多 OneBot 实例 API 管理器"""

    def __init__(self):
        self._connections = {}
        self.on_message_sent = None

    def register_connection(self, name: str) -> BotConnection:
        dead = [n for n, c in self._connections.items() if not c.connected]
        for n in dead:
            self._connections.pop(n, None)
        conn = BotConnection(name)
        conn._caller = self
        self._connections[name] = conn
        return conn

    def get_connection(self, name: str = None) -> BotConnection:
        if not self._connections:
            return None
        if name is not None:
            conn = self._connections.get(name)
            if conn is not None:
                return conn
            # 显式指定了来源却找不到同名连接：绝不回落到其它连接，否则一条
            # 「回复 bot_1」会发到别的账号/实例（多接入端串线）。返回 None 由
            # 调用方给出「无可用 OneBot 连接」的失败结果。
            return None
        for conn in self._connections.values():
            if conn.connected:
                return conn
        return next(iter(self._connections.values()))

    async def acall(self, action: str, bot: str = None, **params) -> dict:
        conn = self.get_connection(bot)
        if conn is None:
            return {"status": "failed", "retcode": -1, "msg": "无可用 OneBot 连接"}
        from framework.messaging.outbound_guard import gate as _out_gate
        return await _out_gate.execute_async(
            action, bot, params, lambda: conn.acall(action, **params))

    def call(self, action: str, bot: str = None, **params) -> dict:
        conn = self.get_connection(bot)
        if conn is None:
            return {"status": "failed", "retcode": -1, "msg": "无可用 OneBot 连接"}
        from framework.messaging.outbound_guard import gate as _out_gate
        return _out_gate.execute_sync(
            action, bot, params, lambda: conn.call(action, **params))

    def broadcast(self, action: str, **params) -> dict:
        return {n: c.call(action, **params) for n, c in self._connections.items()}

    def all_connections(self) -> dict:
        return self._connections


# ── WebSocket 服务端 ──────────────────────────────────────────

class OneBotWebSocketServer:
    """OneBot 11 反向 WebSocket 服务端（作为适配器的一部分）"""

    def __init__(self, config: dict, on_event_callback, api_caller: ApiCaller,
                 ssl_context=None):
        self.host = config.get('listen_host', '0.0.0.0')
        self.port = config.get('listen_port', 6830)
        self.access_token = config.get('access_token', '')
        # 多实例可选前缀：两个实例连同一个 self_id 时，默认 bot_name 会撞车，
        # 导致 api_caller 的连接互相覆盖。配置 bot_name_prefix 可隔离。
        self.bot_name_prefix = str(config.get('bot_name_prefix', '') or '')
        self.on_event_callback = on_event_callback
        self.api_caller = api_caller
        self._max_pending_events = max(
            256, int(config.get('max_pending_events') or _MAX_PENDING_EVENTS))
        self._max_pending_bytes = max(
            1024 * 1024,
            int(config.get('max_pending_bytes') or _MAX_PENDING_BYTES))
        self.max_frame_size = max(
            1024 * 1024, int(config.get('max_frame_size') or _DEFAULT_MAX_FRAME_SIZE))
        # 启用 SSL 后 WebSocket 走 wss（与 Web 后台共用 config['ssl'] 证书）
        self.ssl_context = ssl_context

        self._server = None
        self._server_task = None
        self._loop = None
        self._running = False
        self._connections = {}
        # 历史来源名（只增不删、带容量上限）：与在线表分开维护，连接关闭后
        # 积压消息处理时仍能查到「bot_1 属于本适配器」，不再误报没有可用适配器。
        self._known_bots: dict = {}
        self._conn_counter = 0
        self._lock = threading.Lock()
        self._dispatch_semaphore = None
        self._dispatch_pending = 0
        self._dispatch_pending_bytes = 0
        self._dispatch_dropped = 0
        self._conn_chains = {}
        # 正向 WS（本端主动连到 OneBot 实现的 ws server）。与反向 WS 共用
        # _serve_ws 的帧处理，区别只在「谁发起连接」。
        self.forward_url = str(config.get('forward_ws_url') or '').strip()
        self._forward_task = None
        self._forward_stop = False

    @property
    def loop(self):
        return self._loop

    def start(self, loop=None):
        if self._running:
            return
        self._running = True
        if loop is None:
            loop = asyncio.get_running_loop()
        self._loop = loop

        def _boot():
            # Semaphore/create_task 必须在事件循环线程上创建
            self._dispatch_semaphore = asyncio.Semaphore(_MAX_CONCURRENT_EVENTS)
            self._server_task = asyncio.create_task(self._serve(), name="ws-server")
            # 正向 WS：配了 forward_ws_url 才连出去，未配时零行为改变
            if self.forward_url:
                self._forward_stop = False
                self._forward_task = asyncio.create_task(
                    self._forward_loop(), name="onebot-forward-ws")

        # 插件注册发生在工作线程（asyncio.to_thread），主循环运行在主线程，
        # 必须把启动派发回事件循环线程执行
        if loop.is_running():
            loop.call_soon_threadsafe(_boot)
        else:
            _boot()

    async def _serve(self):
        serve_kwargs = {'ping_interval': 30, 'ping_timeout': 10,
                        'max_size': self.max_frame_size,
                        # websockets 默认启用 permessage-deflate，高压缩比帧可造成
                        # 解压炸弹（官方 Security 文档）；显式关闭。
                        # max_queue 显式设为官方默认值 16，避免不同大版本默认值漂移。
                        'compression': None, 'max_queue': 16}
        # 启用 SSL 时走 wss（websockets 原生支持 ssl= 参数）
        if self.ssl_context is not None:
            serve_kwargs['ssl'] = self.ssl_context
        if _WS_MAJOR >= 13:
            serve_kwargs['process_request'] = self._process_request_v13
        elif _WS_MAJOR >= 10:
            serve_kwargs['process_request'] = self._process_request_v10
        # 10.x / 13.x / 14+ 的关键字集合不同；只传当前实现真正支持的，
        # 避免新增安全参数反而让服务在旧版本上启动失败。
        try:
            import inspect
            params = inspect.signature(websockets.serve).parameters
            if not any(p.kind is inspect.Parameter.VAR_KEYWORD
                       for p in params.values()):
                serve_kwargs = {k: v for k, v in serve_kwargs.items() if k in params}
        except (TypeError, ValueError):
            pass

        try:
            self._server = await websockets.serve(
                self._handle_connection, self.host, self.port, **serve_kwargs)
        except Exception as e:
            logger.error(f"WebSocket 服务启动失败: {e}")
            self._running = False
            return
        scheme = 'wss' if self.ssl_context is not None else 'ws'
        logger.info(f"OneBot WebSocket 服务端已启动: {scheme}://{self.host}:{self.port}")
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            raise

    async def _process_request_v13(self, connection, request):
        if self.access_token:
            token = _extract_token(request.path, request.headers)
            if not token_ok(token, self.access_token):
                try:
                    return connection.respond(403, "access_token error\n")
                except Exception as _exc:
                    logger.debug('[_process_request_v13] 捕获异常后按降级路径继续: %s', _exc)
                    return None
        return None

    async def _process_request_v10(self, path, request_headers):
        if self.access_token:
            token = _extract_token(path, request_headers)
            if not token_ok(token, self.access_token):
                from http import HTTPStatus
                return (HTTPStatus.FORBIDDEN, [], b"access_token error\n")
        return None

    async def _handle_connection(self, ws, path=None):
        req_path = _get_request_path(ws, path)
        headers = _get_request_headers(ws)

        if self.access_token:
            token = _extract_token(req_path, headers)
            if not token_ok(token, self.access_token):
                try:
                    await ws.close(code=4001, reason="access_token error")
                except Exception as _exc:
                    logger.debug('[_handle_connection] 捕获异常后按降级路径继续: %s', _exc)
                return

        self_id = _get_header_value(headers, 'X-Self-ID')
        if self_id:
            bot_name = self_id
        else:
            with self._lock:
                self._conn_counter += 1
                bot_name = f"bot_{self._conn_counter}"
        if self.bot_name_prefix:
            bot_name = f"{self.bot_name_prefix}:{bot_name}"
        with self._lock:
            self._connections[bot_name] = ws
            self._remember_bot_locked(bot_name)

        logger.info(f"[{bot_name}] OneBot 客户端已连接")
        conn = self.api_caller.register_connection(bot_name)
        conn.set_ws(ws)
        conn.set_ws_server(self)

        await self._serve_ws(ws, bot_name, conn)

    async def _serve_ws(self, ws, bot_name: str, conn):
        """帧循环：反向（客户端连入）与正向（主动连出）共用。

        抽出来的理由：正向接入的读帧、echo 匹配、净化、分发与反向完全一致，
        复制一份必然两边各自演化，最后调试时才发现行为不一致。
        """
        try:
            async for raw_message in ws:
                logger.debug(f"[{bot_name}] 收到原始数据 {len(raw_message)} 字节: {str(raw_message)[:300]}")
                try:
                    # 旧实现 json.loads 后直接 `"echo" in data` / `data.get(...)`：
                    # 顶层 int/null/bool/str/list 会抛 TypeError/AttributeError，
                    # 被外层 except Exception 吞掉并直接断开整条 WS 连接。
                    # 这里统一拒绝非对象帧、NaN/Infinity、重复键与孤立代理项，
                    # 且只跳过这一帧，不影响后续事件。
                    data = strict_json_object(raw_message, self.max_frame_size)
                except (json.JSONDecodeError, TypeError, ValueError, InputRejected) as e:
                    logger.warning(f"[{bot_name}] JSON 解析失败，跳过本帧: {e}")
                    continue

                if not isinstance(data, dict):
                    logger.warning(f"[{bot_name}] 非对象事件帧，跳过")
                    continue

                if "echo" in data:
                    try:
                        conn.on_response(data)
                    except (TypeError, ValueError, AttributeError) as e:
                        logger.warning(f"[{bot_name}] 非法 echo 响应，跳过: {e}")
                    continue

                post_type = data.get("post_type")
                if post_type:
                    # WS 事件与 http_inject 一样必须先净化再进事件总线。
                    # 修复前这里直接把外部帧整包派发：实测可注入
                    # role=super / permissions=['*'] / admin / bot_name=spoofed,
                    # 还能用 _msg_text 伪造命令文本（Event 会优先采用该字段）。
                    # 用适配器专用净化：剥顶层控制字段，但保留合法的 sender.role。
                    data = sanitize_adapter_event(data, bot_name)
                    logger.debug(f"[{bot_name}] 收到事件 post_type={post_type} sub_type={data.get(f'{post_type}_type','')}")
                    accepted, ev_size = self._try_enqueue_dispatch(bot_name, data)
                    if not accepted:
                        continue
                    prev = self._conn_chains.get(bot_name)
                    task = asyncio.create_task(self._dispatch_ordered(prev, data, bot_name))
                    self._conn_chains[bot_name] = task
                    task.add_done_callback(
                        lambda t, _sz=ev_size: self._on_dispatch_done(_sz))
                else:
                    logger.debug(f"[{bot_name}] 收到无 post_type 的消息: {str(data)[:200]}")

        except websockets.ConnectionClosed:
            pass
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"[{bot_name}] 连接处理异常: {e}")
        finally:
            with self._lock:
                if self._connections.get(bot_name) is ws:
                    self._connections.pop(bot_name, None)
            self._conn_chains.pop(bot_name, None)
            conn.set_ws(None)
            logger.info(f"[{bot_name}] OneBot 客户端已断开")

    def _try_enqueue_dispatch(self, bot_name: str, data: dict):
        """分发层闸门：条数 + 字节双限。返回 (accepted, ev_size)。

        - 字节闸门类同条数闸门，防大事件（base64 图等）在「WS 收到 → 进 EventBuffer
          前」的瞬态积压把内存吃爆（单条可达数 MB，4096 条文数未到已超百 MB）。
        - ev_size 复用 EventBuffer._size_of：onebot 主来源事件已带 _est_size（O(1) 取值），
          其它来源走浅层回退；纯估算成本可忽略。
        - 该方法在事件循环线程执行，无并发竞争，记账直接增减。
        """
        ev_size = EventBuffer._size_of(data)
        if (self._dispatch_pending >= self._max_pending_events
                or self._dispatch_pending_bytes + ev_size > self._max_pending_bytes):
            self._dispatch_dropped += 1
            logger.warning(
                f"[{bot_name}] 事件丢弃 pending={self._dispatch_pending} "
                f"pending_bytes={self._dispatch_pending_bytes + ev_size} "
                f"dropped={self._dispatch_dropped} "
                f"(可调 onebot.max_pending_events/max_pending_bytes，"
                f"当前 {self._max_pending_events}/{self._max_pending_bytes})")
            return False, ev_size
        self._dispatch_pending += 1
        self._dispatch_pending_bytes += ev_size
        return True, ev_size

    def _on_dispatch_done(self, ev_size: int):
        """分发完成回调：递减瞬态积压（条数 + 字节），事件循环线程执行，无并发竞争。"""
        self._dispatch_pending -= 1
        self._dispatch_pending_bytes -= ev_size

    async def _dispatch_ordered(self, prev, data: dict, bot_name: str):
        if prev is not None and not prev.done():
            try:
                await prev
            except Exception as _exc:
                logger.debug('[_dispatch_ordered] 捕获异常后按降级路径继续: %s', _exc)
        await self._dispatch(data, bot_name)

    async def _dispatch(self, data: dict, bot_name: str):
        try:
            async with self._dispatch_semaphore:
                if asyncio.iscoroutinefunction(self.on_event_callback):
                    await self.on_event_callback(data, bot_name)
                else:
                    await asyncio.to_thread(self.on_event_callback, data, bot_name)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"[{bot_name}] 消息处理异常: {e}")

    async def asend(self, bot_name: str, data: dict) -> bool:
        with self._lock:
            ws = self._connections.get(bot_name)
        if ws is None:
            return False
        try:
            await ws.send(json.dumps(data, ensure_ascii=False))
            return True
        except Exception as _exc:
            logger.debug('[asend] 捕获异常后按降级路径继续: %s', _exc)
            return False

    def send(self, bot_name: str, data: dict) -> bool:
        if self._loop is None or not self._loop.is_running():
            return False
        try:
            future = asyncio.run_coroutine_threadsafe(self.asend(bot_name, data), self._loop)
            return future.result(timeout=5)
        except Exception as _exc:
            logger.debug('[send] 捕获异常后按降级路径继续: %s', _exc)
            return False

    def get_connected_bots(self) -> list:
        with self._lock:
            return list(self._connections.keys())

    def _remember_bot_locked(self, bot_name: str):
        """登记历史来源名（调用方须已持有 self._lock）。"""
        if not bot_name:
            return
        self._known_bots[bot_name] = None
        while len(self._known_bots) > _MAX_KNOWN_BOTS:
            self._known_bots.pop(next(iter(self._known_bots)), None)

    def _remember_bot(self, bot_name: str):
        with self._lock:
            self._remember_bot_locked(bot_name)

    def get_known_bots(self) -> list:
        """本适配器连接过的来源名（含当前在线），供来源归属兜底。"""
        with self._lock:
            out = list(self._known_bots)
            for name in self._connections:
                if name not in self._known_bots:
                    out.append(name)
            return out

    async def _forward_loop(self):
        """正向 WebSocket：本端作为客户端连到 OneBot 实现的 ws server。

        OneBot 11 正向接入里，事件上报与 API 调用都走同一条连接：
        事件帧带 post_type，动作响应靠 echo 匹配 —— 与反向 WS 完全一致，
        所以连上之后直接复用 _serve_ws，不再维护第二套协议实现。

        重连策略：指数退避（1s 起、封顶 30s），连上即重置。不重试到底就会
        在 OneBot 实现重启时永久失联，这是正向接入最常见的坑。
        """
        bot_name = (f'{self.bot_name_prefix}:forward'
                    if self.bot_name_prefix else 'forward')
        delay = 1.0
        while not self._forward_stop:
            kwargs = {'max_size': self.max_frame_size,
                      'ping_interval': 30, 'ping_timeout': 10}
            if self.forward_url.startswith('wss') and self.ssl_context:
                kwargs['ssl'] = self.ssl_context
            try:
                ws = await websockets.connect(self.forward_url, **kwargs)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning('onebot 正向 WS 连接失败（%s），%.0fs 后重试: %s',
                               self.forward_url, delay, e)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)
                continue
            delay = 1.0
            logger.info('onebot 正向 WS 已连接: %s（bot_name=%s）',
                        self.forward_url, bot_name)
            conn = self.api_caller.register_connection(bot_name)
            conn.set_ws(ws)
            conn.set_ws_server(self)
            # 与反向接入统一登记：get_connected_bots / 按来源选适配器
            # 都读 _connections，正向连接不登记就会「能收消息但发不回去」。
            with self._lock:
                self._connections[bot_name] = ws
                self._remember_bot_locked(bot_name)
            try:
                await self._serve_ws(ws, bot_name, conn)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning('onebot 正向 WS 异常断开: %s', e)
            finally:
                conn.set_ws(None)
                try:
                    await ws.close()
                except Exception as _exc:
                    logger.debug('[_forward_loop] 关闭连接异常: %s', _exc)
            if self._forward_stop:
                break
            logger.info('onebot 正向 WS 断开，%.0fs 后重连', delay)
            await asyncio.sleep(delay)

    async def stop(self):
        self._running = False
        self._forward_stop = True
        if self._forward_task:
            self._forward_task.cancel()
            try:
                await self._forward_task
            except (asyncio.CancelledError, Exception) as _exc:
                logger.debug('[stop] 正向 WS 停止: %s', _exc)
        if self._server_task:
            self._server_task.cancel()
            try:
                await self._server_task
            except (asyncio.CancelledError, Exception) as _exc:
                logger.debug('[stop] 捕获异常后按降级路径继续: %s', _exc)
        if self._server:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception as _exc:
                logger.debug('[stop] 捕获异常后按降级路径继续: %s', _exc)


# ── 适配器主类 ────────────────────────────────────────────────

class OneBotAdapter(ProtocolAdapter):
    """OneBot 11 协议适配器"""

    adapter_id = 'onebot'

    def __init__(self, framework, config=None, api_caller=None, instance_index: int = 0):
        # config / api_caller 可注入：多实例时每个实例一份 config（独立端口/token），
        # 但共享同一个 api_caller（它本就按 bot_name 路由，天然支持多 bot）。
        # 单实例时两个参数都不传，行为与旧版完全一致。
        self.framework = framework
        self.config = config if config is not None else framework.config.get('onebot', {})
        self._instance_index = instance_index
        if api_caller is not None:
            self.api_caller = api_caller
        else:
            self.api_caller = ApiCaller()
            self.api_caller.on_message_sent = self._on_message_sent
        # SSL：适配器自带证书优先（ssl_enabled + wss_cert/wss_key），否则沿用全局 config['ssl']
        self._ssl_source = None
        self.ssl_context = self._build_ssl_context()
        self.ws_server = OneBotWebSocketServer(
            self.config, self._on_raw_event, self.api_caller, ssl_context=self.ssl_context)
        self._onebot_api = OneBotAPI(self.api_caller)

    def _build_ssl_context(self):
        """构建反向 WS 的 TLS 上下文。

        优先级：本适配器 `ssl_enabled` + `wss_cert`/`wss_key` → 全局 `config['ssl']` → 不加密。
        做成分级而不是只有一个全局开关，是因为同一台机器上常有「后台走 HTTPS、
        机器人接入还留在内网 ws」的部署；强制共用一个开关会逼人二选一。
        """
        if self.config.get('ssl_enabled'):
            cert = str(self.config.get('wss_cert') or '').strip()
            key = str(self.config.get('wss_key') or '').strip()
            if cert and key:
                try:
                    import ssl as _ssl
                    ctx = _ssl.SSLContext(_ssl.PROTOCOL_TLS_SERVER)
                    ctx.load_cert_chain(cert, key)
                    self._ssl_source = 'adapter'
                    logger.info(f"OneBot 反向 WS 启用适配器证书: {cert}")
                    return ctx
                except Exception as e:
                    logger.error(f"适配器 WSS 证书加载失败，回退全局 SSL 配置: {e}")
            else:
                logger.warning("onebot.ssl_enabled 已开启但缺少 wss_cert / wss_key，回退全局 SSL 配置")
        try:
            ctx = self.framework.build_ssl_context()
        except Exception as e:
            logger.error(f"SSL 配置无效，OneBot 反向 WS 回退为 ws: {e}")
            ctx = None
        self._ssl_source = 'global' if ctx else None
        return ctx

    def get_connection_info(self) -> dict | None:
        """连接自描述：供 WebUI /api/connection 动态渲染（内核不写死 OneBot 字段）"""
        host = self.config.get('listen_host', '0.0.0.0')
        port = self.config.get('listen_port', 6830)
        scheme = 'wss' if getattr(self, 'ssl_context', None) else 'ws'
        # 多实例：从主配置展开全部端点，供连接页一次看清
        base = self.framework.config.get('onebot', {}) if self.framework else {}
        inst_cfgs = _build_instance_configs(base)
        endpoints = [
            f"{scheme}://{c.get('listen_host', '0.0.0.0')}:{c.get('listen_port', 6830)}/ws"
            for c in inst_cfgs
        ]
        return {
            'id': 'onebot',
            'name': 'OneBot 11 反向 WS',
            'config_section': 'onebot',
            'fields': [
                {'key': 'listen_host', 'label': '监听地址', 'type': 'string'},
                {'key': 'listen_port', 'label': '监听端口', 'type': 'number'},
                {'key': 'access_token', 'label': 'Access Token', 'type': 'password'},
                {'key': 'bot_name_prefix', 'label': '实例名前缀(多实例隔离用)', 'type': 'string'},
                {'key': 'ssl_enabled', 'label': '本适配器启用 WSS', 'type': 'boolean'},
                {'key': 'wss_cert', 'label': 'WSS 证书路径', 'type': 'string'},
                {'key': 'wss_key', 'label': 'WSS 私钥路径', 'type': 'string'},
                {'key': 'instances', 'label': '多实例（端口 / Token）', 'type': 'instances'},
                {'key': 'max_pending_events', 'label': '分发积压上限(条)', 'type': 'number'},
                {'key': 'max_pending_bytes', 'label': '分发层字节上限(字节)', 'type': 'number'},
                {'key': 'max_frame_size', 'label': 'WS 单帧上限(字节)', 'type': 'number'},
            ],
            # instances[] / ssl 改动需重启（涉及增删监听端口与重建 TLS 上下文）
            'restart_keys': ['listen_host', 'listen_port', 'max_frame_size', 'instances',
                             'ssl_enabled', 'wss_cert', 'wss_key'],
            'endpoint_hint': endpoints[0] if endpoints else f"{scheme}://{host}:{port}/ws",
            'endpoints': endpoints,
            'guide': 'OneBot 客户端（NapCat / Lagrange / LLOneBot 等）添加「反向 WebSocket」连接，'
                     '填写反向 WS 服务端地址即可接入。需要一份配置多端口监听时，在 onebot.instances 列表中追加实例。',
            'status_extra': {'ws_port': port, 'instance_count': len(inst_cfgs),
                             'ssl_source': getattr(self, '_ssl_source', None)},
        }

    # ── 消息契约 ────────────────────────────────────────────────
    # OneBot 的段数组本身就是规范形态的近亲（语音叫 record，由别名表归位），
    # 所以入站/出站都直接用基类默认翻译器即可，这里只需要如实自述能力。

    def capabilities(self):
        from framework.messaging.contract import (
            CAP_AT,
            CAP_FILE,
            CAP_FORWARD,
            CAP_GROUP_ADMIN,
            CAP_IMAGE,
            CAP_JSON,
            CAP_NOTICE,
            CAP_RECALL,
            CAP_REPLY,
            CAP_REQUEST,
            CAP_TEXT,
            CAP_VIDEO,
            CAP_VOICE,
            Capabilities,
        )
        return Capabilities(
            inbound=[CAP_TEXT, CAP_IMAGE, CAP_VOICE, CAP_VIDEO, CAP_FILE,
                     CAP_AT, CAP_REPLY, CAP_JSON, CAP_FORWARD,
                     CAP_NOTICE, CAP_REQUEST],
            outbound=[CAP_TEXT, CAP_IMAGE, CAP_VOICE, CAP_VIDEO, CAP_FILE,
                      CAP_AT, CAP_REPLY, CAP_JSON, CAP_FORWARD],
            actions=[CAP_RECALL, CAP_GROUP_ADMIN],
        )

    async def handle_event(self, raw_event: dict, bot_name: str) -> dict | None:
        return normalize_event(raw_event, bot_name)

    async def call_api(self, action: str, bot: str = None, **params) -> dict:
        # 发送类动作先把消息翻成 OneBot 原生段。不翻的话，插件按规范段写
        # `image(url=...)` 会被原样透传——OneBot 发送只认 `file` 键，`url` 是
        # 入站只读字段，结果是"调用成功但图没发出去"，最难查的那类失败。
        if action in ('send_msg', 'send_private_msg', 'send_group_msg') \
                and 'message' in params and not params.get('auto_escape'):
            params['message'] = self.outgoing(params['message'])
        return await self.api_caller.acall(action, bot=bot, **params)

    def to_native(self, segments: list):
        """
        规范段 → OneBot 11 段数组。

        两件事必须做，否则消息静默走样：

        1. **文件引用挪进 `file`**：规范段允许 `url` / `path` / `base64`，
           OneBot 发送只认 `file`（URL 或 `base64://...` 都行）。
        2. **`voice` 反向映射回 `record`**：规范名是 voice，OneBot 的段名是
           record。直接用规范名发出去，NapCat 等实现会当未知段忽略。
        """
        from framework.messaging.segments import MEDIA_TYPES, canonical_type

        out = []
        for s in segments or []:
            if not isinstance(s, dict):
                continue
            stype = canonical_type(s.get('type'))
            data = dict(s.get('data') or {})
            # 空文本段没有任何意义，发出去只会让 OneBot 返回业务错误
            if stype == 'text' and not str(data.get('text') or ''):
                continue
            if stype in MEDIA_TYPES and not data.get('file'):
                for key in ('url', 'path'):
                    val = data.get(key)
                    if isinstance(val, str) and val.strip():
                        data['file'] = val.strip()
                        break
                base64_val = data.get('base64')
                if not data.get('file') and isinstance(base64_val, str) \
                        and base64_val.strip():
                    data['file'] = f'base64://{base64_val.strip()}'
            out.append({'type': 'record' if stype == 'voice' else stype,
                        'data': data})
        return out

    async def send_text(self, text: str, *, user_id=None, group_id=None,
                        source: str = None) -> dict:
        """协议中立文本发送：翻译成 OneBot 的群/私聊动作"""
        if group_id:
            return await self.api_caller.acall(
                'send_group_msg', group_id=group_id, message=text, bot=source)
        return await self.api_caller.acall(
            'send_private_msg', user_id=user_id, message=text, bot=source)

    def get_connected_bots(self) -> list:
        return self.ws_server.get_connected_bots() if self.ws_server else []

    def get_known_bots(self) -> list:
        return self.ws_server.get_known_bots() if self.ws_server else []

    def _connection_id(self) -> str:
        """多实例时每个实例唯一 id（主实例保持 'onebot' 兼容）。"""
        base = super()._connection_id()
        idx = getattr(self, '_instance_index', 0) or 0
        return base if idx <= 0 else f'{base}:{idx + 1}'

    def start(self):
        self.ws_server.start(getattr(self.framework, 'loop', None))

    async def stop(self):
        await self.ws_server.stop()

    async def _on_raw_event(self, data: dict, bot_name: str):
        """收到原始 OneBot 事件，转换后交给框架"""
        event = normalize_event(data, bot_name)
        if event is None:
            return
        # 第 5 轮只收口了 WS 帧（_handle_connection）；这条 HTTP/回调式
        # 原始事件入口当时遗漏，同样必须净化后再进事件总线。
        event = sanitize_adapter_event(event, bot_name)
        await self.framework.dispatch_event(event)

    def _on_message_sent(self, bot_name, action, params, resp):
        """消息发送后的生命周期钩子"""
        try:
            self.framework.event_bus.emit('after_message_sent', {
                'bot': bot_name, 'action': action, 'params': params, 'response': resp,
            })
        except Exception as _exc:
            logger.debug('[_on_message_sent] 捕获异常后按降级路径继续: %s', _exc)


# ── 插件注册入口 ──────────────────────────────────────────────

_adapter_instance = None       # 主实例（单实例时即唯一实例）；保持向后兼容
_adapter_instances = []        # 全部实例（多实例时 N 个）


def _build_instance_configs(base: dict) -> list[dict]:
    """把 onebot 配置展开为每实例配置列表。

    ``instances[]`` 是可选增强：每项可覆盖任意主配置键（典型是
    listen_port / access_token / bot_name_prefix）。未配置 instances 时返回
    单份主配置——这是绝大多数部署的路径，行为与旧版逐字节一致。

    每项都继承主配置的全部键（含 token、上限、ssl），因此实例只需写差异键。
    """
    instances = base.get('instances')
    if not isinstance(instances, list) or not instances:
        return [dict(base)]
    out = []
    for item in instances:
        if not isinstance(item, dict):
            continue
        merged = dict(base)
        merged.pop('instances', None)
        merged.update(item)
        out.append(merged)
    return out or [dict(base)]


def register(ctx):
    """注册 OneBot 适配器为官方插件（支持 instances[] 多实例）"""
    global _adapter_instance, _adapter_instances, _log_sent_message
    fw = ctx._framework

    # 检查配置是否启用
    onebot_cfg = fw.config.get('onebot', {})
    if onebot_cfg.get('enabled') is False:
        ctx.log("OneBot 适配器已禁用 (onebot.enabled: false)")
        return

    # 日志开关：是否记录发送到 OneBot11 的消息内容
    _log_sent_message = fw.config.get('log', {}).get('log_sent_message', True)

    configs = _build_instance_configs(onebot_cfg)
    # 多实例共享一个 api_caller：它按 bot_name 路由连接，各实例的客户端互不串扰；
    # 单实例时各自新建，行为如旧。
    shared_caller = ApiCaller() if len(configs) > 1 else None
    _adapter_instances = []
    for i, cfg in enumerate(configs):
        inst = OneBotAdapter(fw, config=cfg, api_caller=shared_caller, instance_index=i)
        if shared_caller is not None and not getattr(shared_caller, 'on_message_sent', None):
            shared_caller.on_message_sent = inst._on_message_sent
        _adapter_instances.append(inst)
    _adapter_instance = _adapter_instances[0]

    # 注册为协议适配器服务（指向主实例，服务消费方 API 不变）
    main = _adapter_instance
    fw.services.register('protocol_adapter', main)
    fw.services.register('api_caller', main.api_caller)
    fw.services.register('onebot_api', main._onebot_api)
    fw.services.register('ws_server', main.ws_server)
    # 多实例：其余实例也要进来源路由表，否则连在非主实例端口上的会话
    # 按来源名查不到适配器（多接入端并存时误报「没有可用适配器」）。
    for inst in _adapter_instances[1:]:
        try:
            fw.services.register_adapter(inst)
        except Exception as e:
            logger.warning(f"OneBot 适配器实例 [{inst._connection_id()}] 登记失败: {e}")

    # OneBot 专属安全提示（框架核心不再假设具体协议，故由本适配器自行提示）
    web_host = fw.config.get('web', {}).get('host', '0.0.0.0')
    if web_host in ('0.0.0.0', '::') and not onebot_cfg.get('access_token', ''):
        logger.warning(
            "⚠ 安全提示: Web 面板监听 0.0.0.0 且 OneBot access_token 为空，"
            "公网部署存在被接管风险。请设置 onebot.access_token，并将 web.host 改为 127.0.0.1。"
        )

    # 启动全部 WebSocket 服务
    for inst in _adapter_instances:
        inst.start()

    _scheme = 'wss' if getattr(main, 'ssl_context', None) else 'ws'
    endpoints = ", ".join(
        f"{_scheme}://{i.config.get('listen_host', '0.0.0.0')}:{i.config.get('listen_port', 6830)}"
        for i in _adapter_instances)
    ctx.log(f"OneBot 适配器已启动 {len(_adapter_instances)} 个实例 ({endpoints})")


def unregister():
    """卸载时停止全部实例"""
    global _adapter_instance, _adapter_instances
    insts = _adapter_instances or ([_adapter_instance] if _adapter_instance else [])
    _adapter_instance = None
    _adapter_instances = []
    loop = getattr(insts[0].framework, 'loop', None) if insts else None
    if loop is not None and loop.is_running():
        for inst in insts:
            asyncio.run_coroutine_threadsafe(inst.stop(), loop)
