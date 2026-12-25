"""
轻量独立探针服务（零 Flask 依赖）
==================================
用 Python 标准库 ``http.server`` 实现 /healthz、/readyz、/metrics，
与 Flask 版（framework/api/observability.py:register）共用同一批纯函数，
保证三个端点的响应口径、鉴权语义完全一致。

用途：关闭 WebUI 核心插件（core_plugins.yaml webui:false 或 web.enabled:false）
时，框架不加载 Flask 等重依赖，但健康探针与 Prometheus 指标仍需要可用
（Docker healthcheck / K8s probe / 压测最小部署）。此时本服务自动顶上。

设计约束：
- 零第三方依赖：仅 http.server / json / urllib.parse / threading，不导入 flask。
- 只读、免登录、免限速、免人机验证、不写审计日志（与 Flask 版一致）。
- /metrics 鉴权与 Flask 版完全一致：未配令牌仅放行本机回环（非本机 404）；
  配令牌走 Bearer / ?token= 常量时间比对，失败 401 + WWW-Authenticate: Bearer。
- 只接受 GET 且路径精确匹配，不做任何文件系统/路径解析，无路径穿越面。
"""
import json
import logging
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from framework.api import observability as obs

logger = logging.getLogger('zcbot')


class ProbeServer:
    """标准库轻量探针服务（可 start / stop，daemon 线程运行）"""

    def __init__(self, framework, host=None, port=None):
        self.framework = framework
        cfg = framework.config.get('observability') or {}
        if not isinstance(cfg, dict):
            cfg = {}
        web_cfg = framework.config.get('web') or {}
        self.health_enabled = obs._truthy(cfg.get('health', True))
        self.metrics_enabled = obs._truthy(cfg.get('metrics', True))
        self.metrics_token = str(cfg.get('metrics_token') or '')
        try:
            obs.db_probe_ttl = max(0.0, float(cfg.get('db_probe_ttl', obs.db_probe_ttl)))
        except (TypeError, ValueError) as _exc:
            logger.debug('[ProbeServer] db_probe_ttl 配置无效，沿用当前值: %s', _exc)

        self.host = host if host is not None else (
            str(cfg.get('probe_host') or '') or str(web_cfg.get('host') or '127.0.0.1'))
        raw_port = port if port is not None else cfg.get('probe_port', 0)
        try:
            req_port = int(raw_port or 0)
        except (TypeError, ValueError):
            req_port = 0
        # 未显式指定 probe_port 时跟随 web.port（WebUI 关闭时该端口空闲）
        self.port = req_port or int(web_cfg.get('port', 8080) or 8080)
        self._server = None
        self._thread = None

    def start(self):
        """启动监听（绑定失败只记错误，不阻断框架启动）"""
        if not self.health_enabled and not self.metrics_enabled:
            logger.info("[轻量探针] 已禁用（observability.health / metrics 均为 false）")
            return False
        fw = self.framework
        token = self.metrics_token
        health_on = self.health_enabled
        metrics_on = self.metrics_enabled
        listen = (self.host, self.port)

        class _Handler(BaseHTTPRequestHandler):
            server_version = 'zcbot-probe'
            sys_version = ''
            protocol_version = 'HTTP/1.1'

            def log_message(self, fmt, *args):
                # 探针不写访问日志，避免把健康检查刷满日志
                logger.debug('[轻量探针] ' + fmt, *args)

            def _send(self, status, body, content_type='application/json; charset=utf-8',
                      extra_headers=None):
                raw = body.encode('utf-8')
                self.send_response(status)
                self.send_header('Content-Type', content_type)
                self.send_header('Content-Length', str(len(raw)))
                self.send_header('Cache-Control', 'no-store')
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                try:
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def do_GET(self):
                path = urllib.parse.urlsplit(self.path).path
                if path == '/healthz' and health_on:
                    self._send(200, json.dumps(obs.healthz_body(fw), ensure_ascii=False))
                    return
                if path == '/readyz' and health_on:
                    body, code = obs.readyz_body(fw)
                    self._send(code, json.dumps(body, ensure_ascii=False))
                    return
                if path == obs.METRICS_PATH and metrics_on:
                    ok, reason = obs.authorize_metrics(
                        self.client_address[0] if self.client_address else '',
                        self.headers.get('Authorization') or '',
                        urllib.parse.parse_qs(
                            urllib.parse.urlsplit(self.path).query).get('token', [''])[0],
                        token,
                    )
                    if not ok:
                        if reason == 'not_found':
                            self._send(404, 'not found\n', 'text/plain')
                        else:
                            self._send(401, 'unauthorized\n', 'text/plain',
                                       {'WWW-Authenticate': 'Bearer'})
                        return
                    try:
                        self._send(200, obs.render_metrics(fw), obs._CONTENT_TYPE)
                    except Exception as e:
                        logger.error(f"[轻量探针] 指标渲染失败: {e}")
                        self._send(500, '# metrics render failed\n', 'text/plain')
                    return
                self._send(404, 'not found\n', 'text/plain')

            def do_POST(self):
                self._send(404, 'not found\n', 'text/plain')

        try:
            self._server = ThreadingHTTPServer(listen, _Handler)
            self._server.daemon_threads = True
            self._server.timeout = 2.0
        except OSError as e:
            logger.error(f"[轻量探针] 监听 {self.host}:{self.port} 失败: {e}")
            return False
        actual_host, actual_port = self._server.server_address[:2]
        self.port = actual_port
        self._thread = threading.Thread(
            target=self._server.serve_forever, kwargs={'poll_interval': 0.5},
            daemon=True, name='probe-server')
        self._thread.start()
        eps = []
        if health_on:
            eps.append('/healthz /readyz')
        if metrics_on:
            eps.append('/metrics' + ('（需 Bearer 令牌）' if token else '（仅本机回环）'))
        logger.info(f"[轻量探针] 已启动（零 Flask 依赖）: http://{actual_host}:{actual_port} "
                    f"{' '.join(eps)}")
        return True

    def stop(self):
        """停止监听并释放端口"""
        srv = self._server
        self._server = None
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception as e:
                logger.warning(f"[轻量探针] 停止异常: {e}")
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3)
        self._thread = None
