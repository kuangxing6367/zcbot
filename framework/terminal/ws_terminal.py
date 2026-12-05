"""WebSocket 交互终端服务（真 PTY）。

为什么独立服务：waitress（框架默认 WSGI 服务器）不支持 WebSocket upgrade，
而 flask-sock 需要替换服务器实现，影响面太大。这里用已内置的 websockets
库在独立端口起服务，HTTP 层仍由 Flask 提供。

鉴权：不重复实现会话令牌校验。前端先带 Bearer token 调
`POST /api/terminal/ws-ticket`（既有 @require_super），拿到一次性票据后
在 WS URL 里带上；本模块只认票据（30 秒有效、一次性消费）。

安全边界：
- 只绑 127.0.0.1（跟框架调试控制台一致），公网需反代；
- 每个连接一个独立 PTY + shell 进程，断开即 TERM→KILL；
- 票据一次性，过期自动清理。
"""
import asyncio
import logging
import os
import subprocess
import sys
import threading
import time

logger = logging.getLogger('zcbot')

# Windows 没有 pty/termios，延迟到实际建会话时导入；WS 服务本身仍可启动，
# 只是连接时给出明确降级提示，不让框架本体在 Windows 启动失败。
_IS_POSIX = sys.platform != 'win32'

_TICKETS = {}
_TICKET_LOCK = threading.Lock()
_TICKET_TTL = 30

_server = None
_server_thread = None
_loop = None
_port = 0
_host = '127.0.0.1'


def issue_ticket(ticket, username='', role=''):
    with _TICKET_LOCK:
        _TICKETS[ticket] = {
            'username': username,
            'role': role,
            'ts': time.time(),
        }
        # 顺手清理过期票据
        now = time.time()
        for k in [k for k, v in _TICKETS.items() if now - v['ts'] > _TICKET_TTL]:
            _TICKETS.pop(k, None)


def _consume_ticket(ticket):
    with _TICKET_LOCK:
        v = _TICKETS.pop(ticket, None)
        if not v or time.time() - v['ts'] > _TICKET_TTL:
            return None
        return v


def public_url():
    """前端连接地址。同源反代时可用相对路径，否则直连回环端口。"""
    return f'ws://{_host}:{_port}/terminal' if _port else ''


def start(host='127.0.0.1', port=0):
    """在后台线程启动 WS 服务。返回 (host, port)。"""
    global _server, _server_thread, _loop, _port, _host
    if _server_thread is not None and _server_thread.is_alive():
        return _host, _port
    _host = host or '127.0.0.1'
    import websockets

    ready = threading.Event()

    def _run():
        global _server, _loop, _port
        _loop = asyncio.new_event_loop()
        asyncio.set_event_loop(_loop)

        async def handler(ws, path=None):
            await _handle(ws)

        async def _serve():
            global _server, _port
            try:
                _server = await websockets.serve(
                    handler, _host, port, max_size=1024 * 1024,
                    ping_interval=20, ping_timeout=20,
                )
            except OSError:
                # 固定端口被占（多实例）：降级到系统分配，仍可用（需反代）。
                logger.warning(
                    f'[ws-terminal] 端口 {port} 被占用，降级到系统随机端口')
                _server = await websockets.serve(
                    handler, _host, 0, max_size=1024 * 1024,
                    ping_interval=20, ping_timeout=20,
                )
            sock = _server.sockets[0]
            _port = sock.getsockname()[1]
            ready.set()
            async with _server:
                await asyncio.Future()

        _loop.run_until_complete(_serve())

    _server_thread = threading.Thread(target=_run, daemon=True,
                                      name='zcbot-ws-terminal')
    _server_thread.start()
    ready.wait(timeout=10)
    return _host, _port


def stop():
    global _server, _server_thread, _loop
    if _loop and _server:
        def _close():
            _server.close()
        _loop.call_soon_threadsafe(_close)
    _server = None
    _server_thread = None


class _PtySession:
    """一个 WS 连接对应一个真 shell（PTY）。"""

    def __init__(self):
        if not _IS_POSIX:
            raise RuntimeError(
                '交互终端需要 POSIX PTY；Windows 请用原生终端或 WSL。'
            )
        import pty
        self.master_fd, slave_fd = pty.openpty()
        env = os.environ.copy()
        env['TERM'] = 'xterm-256color'
        shell = env.get('SHELL') or '/bin/sh'
        # 登录 shell 用 -l，保证 PATH / alias 与用户日常一致
        self.proc = subprocess.Popen(
            [shell, '-l'],
            stdin=slave_fd, stdout=slave_fd, stderr=slave_fd,
            preexec_fn=os.setsid, env=env, close_fds=True,
        )
        os.close(slave_fd)

    def write(self, data: bytes):
        os.write(self.master_fd, data)

    def resize(self, rows, cols):
        import fcntl
        import struct
        import termios
        fcntl.ioctl(self.master_fd, termios.TIOCSWINSZ,
                    struct.pack('HHHH', rows, cols, 0, 0))

    def read(self, timeout=0.05):
        import select
        out = b''
        while True:
            r, _, _ = select.select([self.master_fd], [], [], timeout)
            if not r:
                break
            try:
                chunk = os.read(self.master_fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            out += chunk
            timeout = 0
        return out

    def alive(self):
        return self.proc.poll() is None

    def close(self):
        import signal
        try:
            if self.proc.poll() is None:
                os.killpg(os.getpgid(self.proc.pid), signal.SIGTERM)
                try:
                    self.proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    os.killpg(os.getpgid(self.proc.pid), signal.SIGKILL)
        except Exception as exc:
            logger.debug('关闭 PTY 失败: %s', exc)
        try:
            os.close(self.master_fd)
        except OSError:
            pass


async def _handle(ws):
    # 握手后第一帧必须是 {"ticket": "..."}
    try:
        first = await asyncio.wait_for(ws.recv(), timeout=10)
        import json
        obj = json.loads(first)
        ticket = str(obj.get('ticket') or '')
    except Exception:
        await ws.close()
        return
    info = _consume_ticket(ticket)
    if not info:
        await ws.send('一次性终端票据无效或已过期，请重试。')
        await ws.close()
        return
    if info.get('role') != 'super':
        await ws.send('需要超级管理员权限。')
        await ws.close()
        return

    await ws.send(f'\x1b[32m[已连接] {info["username"]} · PTY 交互终端\x1b[0m\r\n')
    session = None
    try:
        session = await asyncio.to_thread(_PtySession)
        rows = int(obj.get('rows') or 24)
        cols = int(obj.get('cols') or 80)
        await asyncio.to_thread(session.resize, rows, cols)

        async def pump():
            """PTY 输出 → WS"""
            while True:
                data = await asyncio.to_thread(session.read, 0.05)
                if data:
                    await ws.send(data.decode('utf-8', 'replace'))
                elif not session.alive():
                    break
                await asyncio.sleep(0.02)

        task = asyncio.create_task(pump())
        async for msg in ws:
            if isinstance(msg, bytes):
                msg = msg.decode('utf-8', 'replace')
            if msg.startswith('\x1b[ZC_RESIZE:'):
                # 前端尺寸变化：\x1b[ZC_RESIZE:<rows>,<cols>
                try:
                    parts = msg.split(':', 1)[1].split(',')
                    await asyncio.to_thread(
                        session.resize, int(parts[0]), int(parts[1]))
                except (ValueError, IndexError):
                    pass
                continue
            await asyncio.to_thread(session.write, msg.encode('utf-8'))
        task.cancel()
    except Exception as exc:
        logger.debug('[ws-terminal] 会话异常: %s', exc)
    finally:
        if session is not None:
            await asyncio.to_thread(session.close)
