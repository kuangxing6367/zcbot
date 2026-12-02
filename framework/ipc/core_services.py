"""
core_services —— 核心进程侧 IPC 服务装配（内部模块，自 core_runtime.py 抽离）

只做装配，不做生命周期编排：CoreRuntime 负责构建 / 启动 / 监督 / 关闭，
本模块负责把核心侧能力挂到 IpcServer 上：

- db.*                                  宿主 RemoteDatabase → 核心真实 Database
- api.call / api.send_text / bots.list  宿主发消息 / 列 bot → 核心协议接入端
- tx.begin/run/commit/rollback          跨进程事务（RemoteTxManager）
- route.register                        宿主 route.register → 核心 Flask 挂远程 stub 路由
- log（事件）                           宿主日志事件 → 核心 log_broker（WebUI 可见）
- 事件分发替换                          fw.dispatch_event → IPC 推送到宿主

兼容约束（本任务不改协议）：RPC 名称、参数、返回值、Flask 行为与原先完全一致；
协议格式、传输、心跳、重连均不动。

依赖注入：framework / server / tx 全部经函数参数传入；模块级只 import 标准库，
flask / framework.api.registry / framework.log_broker 仍在函数内延迟导入
（单进程 dual_process.enabled=false 路径不加载本包）。
"""
import asyncio
import logging
from collections import deque

logger = logging.getLogger('zcbot')


def register_core_handlers(server, framework):
    """注册核心侧 RPC 服务（宿主经 IPC 调用）：db.* / api.call / api.send_text / bots.list"""
    fw = framework
    srv = server

    # db.*：转发到真实 Database（在核心事件循环的 executor 线程执行）
    def _db_handler(name):
        async def h(**kw):
            return await asyncio.to_thread(getattr(fw.db, name), **kw)
        return h

    for name in ('query', 'query_one', 'execute', 'execute_many', 'insert',
                 'scalar', 'exists', 'count', 'table_exists', 'table_info',
                 'table_has_column', 'pool_status'):
        srv.register(f'db.{name}', _db_handler(name))

    # api.call：插件发消息 → 核心接入端经其协议发出
    async def _api_call(action, bot=None, params=None):
        caller = fw.services.get('api_caller')
        if caller is None:
            raise RuntimeError("核心进程无协议适配器（api_caller）")
        return await caller.acall(action, bot=bot, **(params or {}))

    srv.register('api.call', _api_call)

    # api.send_text：协议中立发文本 → 核心 protocol_adapter.send_text（宿主 IpcAdapter 转发）
    async def _send_text(text, user_id=None, group_id=None, source=None):
        adapter = fw.services.get('protocol_adapter')
        if adapter is None:
            raise RuntimeError("核心进程无协议适配器（protocol_adapter）")
        return await adapter.send_text(
            text, user_id=user_id, group_id=group_id, source=source)

    srv.register('api.send_text', _send_text)

    def _bots_list():
        pa = fw.services.get('protocol_adapter')
        if pa is None:
            return []
        try:
            return pa.get_connected_bots()
        except Exception as _exc:
            logger.debug('[_bots_list] 捕获异常后按降级路径继续: %s', _exc)
            return []

    srv.register('bots.list', _bots_list)


def make_remote_view(server, route_id):
    """生成远程 stub 视图：Flask 收到请求 → 经 IPC 转发宿主执行 → 回传 JSON 响应"""
    import flask

    def view(**kw):
        try:
            params = {
                'method': flask.request.method,
                'path': flask.request.path,
                'args': dict(flask.request.args),
                'json': flask.request.get_json(silent=True),
                'form': dict(flask.request.form) if flask.request.form else None,
                'headers': {k: v for k, v in flask.request.headers.items()
                            if k.lower() in ('authorization', 'content-type',
                                             'x-api-key', 'accept')},
            }
            result = server.request_host(
                'http.dispatch', {'route_id': route_id, 'params': params})
        except Exception as e:
            logger.debug('[view] 捕获异常后按降级路径继续: %s', e)
            return flask.jsonify({'code': -1, 'error': f'远程路由执行失败: {e}'}), 503

        # 契约：dict → 200 JSON；(status, dict) → 指定状态码；(status, dict, headers)
        status, headers, body = 200, {}, result
        if isinstance(result, tuple) and result:
            if len(result) == 1:
                body = result[0]
            elif len(result) == 2:
                status, body = result
            else:
                status, body, headers = result
        resp = flask.jsonify(body)
        for k, v in (headers or {}).items():
            resp.headers[k] = v
        return resp, status

    return view


def register_remote_route_handler(server, framework):
    """远程 REST 路由（务实版）：宿主 route.register → 核心挂远程 stub 路由

    核心侧统一走 api.registry 登记（带 plugin 归属）：
    - 同 path 重载只换视图，不在 url_map 上堆规则（旧实现每次 add_url_rule
      一条，重载 N 次后第一条旧规则永久胜出 → 一直跑旧代码）；
    - 宿主卸载插件时可经 route.unregister 一次性摘干净，残留规则换成 404。
    """
    from framework.api import registry as _api_registry

    def _on_route_register(route_id, path, methods, auth, plugin_name=None):
        app = _api_registry.get_web_app()
        if app is None:
            return {'ok': False, 'error': 'web 未启用'}
        try:
            view = make_remote_view(server, route_id)
            if auth:
                wrap = getattr(_api_registry, '_require_auth', None)
                if wrap is not None:
                    view = wrap(view)
            _api_registry.register_route(path, methods or ['GET'], view,
                                         auth=False, plugin=plugin_name)
            return {'ok': True}
        except Exception as e:
            logger.debug('[_on_route_register] 捕获异常后按降级路径继续: %s', e)
            return {'ok': False, 'error': str(e)}

    def _on_route_unregister(plugin_name=None):
        if not plugin_name:
            return {'ok': False, 'error': 'plugin_name 必填'}
        n = _api_registry.unregister_plugin(plugin_name)
        return {'ok': True, 'removed': n}

    server.register('route.register', _on_route_register)
    server.register('route.unregister', _on_route_unregister)


def register_tx_handlers(server, tx):
    """注册跨进程事务 RPC（宿主侧 RemoteDatabase.transaction 调用）"""
    async def _begin():
        return await asyncio.to_thread(tx.begin)

    async def _run(tx_id, op, **kw):
        # 透传方法各自的 kwargs（与 db.* 路径一致）：sql/params/params_list/
        # table_name/column_name 等，由 RemoteTxManager.run 按 op 分派
        return await asyncio.to_thread(tx.run, tx_id, op, **kw)

    async def _commit(tx_id):
        return await asyncio.to_thread(tx.commit, tx_id)

    async def _rollback(tx_id):
        return await asyncio.to_thread(tx.rollback, tx_id)

    server.register('tx.begin', _begin)
    server.register('tx.run', _run)
    server.register('tx.commit', _commit)
    server.register('tx.rollback', _rollback)


def register_host_log_relay(server):
    """宿主日志经 IPC 'log' 事件 → 核心 log_broker（WebUI 可见）。
    兼容两种格式：单条 dict（旧宿主）与批量 {'batch': [...]}（新宿主）。"""
    from framework.log_broker import log_broker

    def _on_host_log(payload):
        batch = payload.get('batch') if isinstance(payload, dict) else None
        entries = batch if isinstance(batch, list) else [payload]
        for p in entries:
            if not isinstance(p, dict):
                continue
            try:
                log_broker.log(
                    'host', str(p.get('level', 'INFO')),
                    str(p.get('msg', '')),
                    {'source': str(p.get('logger', 'host'))})
            except Exception as _exc:
                logger.debug('[_on_host_log] 捕获异常后按降级路径继续: %s', _exc)

    server.on('log', _on_host_log)


class _EventBatcher:
    """核心→宿主事件攒批：满 max_batch 条、或到 max_delay 秒即 flush。

    基准结论：core→host 的瓶颈是「每事件一帧」的帧数与序列化，批量传输是主收益
    （见 tools/bench_db_path.py：批量把 2000 帧降到 8 帧，58~80x）。这里把事件攒批，
    一次 notify 携带 {'batch': [...]}，宿主侧新旧格式都能收（同 host_log 的做法）。

    - max_batch <= 1 → 退化为逐条（保持旧行为，可配置关闭）。
    - flush 定时任务在首个事件到达时（已处于运行中的事件循环）惰性启动。
    - wait=True 的事件不参与攒批，立即 flush 后单独发，避免被窗口延迟。
    """
    # 【踩坑保佑】v1.8.6 事件批量传输
    # 坑：满64条或5ms flush，每事件一帧降为每批一帧  →  _EventBatcher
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


    # 断连期间最多暂存多少批；超出后丢最旧的并计入 dropped_event_count
    REPLAY_MAX_BATCHES = 64

    def __init__(self, server, max_batch=64, max_delay=0.005):
        self._server = server
        self._max_batch = max(1, int(max_batch))
        self._max_delay = max(0.0, float(max_delay))
        self._buf = []
        self._task = None
        self._replay = deque()             # 断连窗口内待补发的批次（FIFO）
        self.dropped_event_count = 0       # 队列溢出后累计丢弃的事件数（可观测）
        self._flush_lock = asyncio.Lock()  # flush 串行，避免补发与当前批次交错

    async def push(self, event, wait: bool = False):
        if self._max_batch <= 1:
            await self._server.asend_event_batch([event])
            return
        if wait:
            # 同步语义事件：先冲刷在途批次，再单独发，保证不被窗口延迟
            await self.flush()
            await self._server.asend_event_batch([event])
            return
        self._ensure_flush_task()
        self._buf.append(event)
        if len(self._buf) >= self._max_batch:
            await self.flush()

    async def flush(self):
        async with self._flush_lock:
            batch = self._buf
            self._buf = []
            # 先补发断连期间暂存的老批次，再发当前批次，保证全局顺序
            await self._replay_batches()
            if batch:
                await self._send_batch(batch)

    async def _replay_batches(self):
        while self._replay:
            batch = self._replay[0]
            try:
                await self._server.asend_event_batch(batch)
            except Exception as e:
                logger.warning(f"事件补发失败（保留 {len(batch)} 条待重发）: {e}")
                return
            self._replay.popleft()

    async def _send_batch(self, batch):
        try:
            await self._server.asend_event_batch(batch)
        except Exception as e:
            self._queue_for_replay(batch)
            logger.warning(f"事件批量推送失败（暂存 {len(batch)} 条待重发）: {e}")

    def _queue_for_replay(self, batch):
        self._replay.append(batch)
        while len(self._replay) > self.REPLAY_MAX_BATCHES:
            old = self._replay.popleft()
            self.dropped_event_count += len(old)

    async def _flush_loop(self):
        try:
            while True:
                await asyncio.sleep(self._max_delay)
                await self.flush()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"事件批量 flush 定时任务异常: {e}")

    def _ensure_flush_task(self):
        if self._task is None and self._max_delay > 0:
            try:
                self._task = asyncio.get_running_loop().create_task(
                    self._flush_loop(), name='ipc-event-batch-flush')
            except RuntimeError:
                self._task = None


def bind_ipc_dispatch(server, framework):
    """替换事件分发：协议接入端收到事件 → 攒批后推送到宿主。

    批大小 / 窗口由 config.yaml → dual_process 读取（event_batch_max /
    event_batch_delay_ms）；默认 64 条 / 5ms。max_batch<=1 时逐条发送（旧行为）。
    """
    dual = framework.config.get('dual_process', {}) or {}
    max_batch = int(dual.get('event_batch_max', 64))
    max_delay = float(dual.get('event_batch_delay_ms', 5)) / 1000.0
    batcher = _EventBatcher(server, max_batch=max_batch, max_delay=max_delay)
    framework._ipc_event_batcher = batcher

    async def _ipc_dispatch(event, wait: bool = False):
        # 【踩坑保佑】双核心架构 事件推送
        # 坑：已被替换为IPC推送  →  _ipc_dispatch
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

        await batcher.push(event, wait=wait)

    framework.dispatch_event = _ipc_dispatch
