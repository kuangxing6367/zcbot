"""
Web 应用核心：Flask app 构建 + 共享基础设施（鉴权/CORS/限速/审计）

原 framework/apis.py 的 create_web_app 是一个 4600 行的上帝函数，把所有
鉴权/CORS/限速/辅助函数/约 180 个端点全塞在一个闭包里。当前拆分结果：

    webapp.py       本文件：Flask app + 鉴权装饰器 + CORS/限速/黑名单 + ctx 分发
                    （约 400 行）+ WebServer re-export
    webserver.py    WebServer：waitress/werkzeug 独立线程运行
    app_helpers.py  make_app_helpers() 工厂：版本 / yaml 配置 / 插件市场 / GitHub 下载
    auth.py         登录 / 登出 / 当前用户 / 改密 / 双请求认证 / 安全黑名单
    admins.py       管理员增删查
    apikeys.py      接口令牌（API Key）管理
    dashboard.py    仪表盘 + WebUI 扩展 + 群级插件开关
    plugins.py      插件生命周期 + 依赖/venv + 编排入口
    plugin_market.py  GitHub 更新 / 插件市场源 / 安装
    plugin_meta.py  README / 配置 / config_schema / 命令 / 依赖图
    commands.py     静态/动态命令 + 关键词自动回复
    users_groups.py 用户 / 群管理
    tasks.py        定时任务
    logs.py         审计日志 + 运行日志（SSE）
    config.py       系统配置 / 接入端连接 / 运行状态 / config.yaml
    db_gateway.py   内嵌数据库管理
    framework_ops.py version / restart / terminal_exec + 编排 framework_update
    framework_update.py 检查更新 / 源码更新（自 framework_ops 剥离）
    webui.py        插件 WebUI 内嵌
    files.py        文件浏览器
    stats.py        统计图表 + 环境信息
    perm_api.py     权限系统管理接口
    static_routes.py 前端静态文件

向后兼容：framework/apis.py 仍导出 create_web_app / WebServer。
"""
import json
import logging
import os
import secrets
import threading
import time
from datetime import datetime, timedelta
from functools import wraps
from types import SimpleNamespace

from flask import Flask, Response, has_request_context, jsonify, request

from framework.api.emergency_admin import verify_token as _verify_emergency_token
from framework.api.honeypot import tarpit as _tarpit_sleep
from framework.api.path_utils import canonical_api_path
from framework.dual_auth import DualRequestAuthSystem
from framework.log_broker import log_broker
from framework.security.redact import redact_detail
from framework.token_hash import (
    api_key_matches,
    hash_api_key,
    hash_session_token,
    is_hashed_api_key,
)

logger = logging.getLogger('zcbot')

# 项目根目录（framework/api/webapp.py 向上三级：api → framework → 根目录）
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _hash_token(token: str) -> str:
    """会话令牌的库内表示：sha256 十六进制摘要（64 字符，定长、可索引）。

    明文 token 只经响应体 / HttpOnly Cookie 返回客户端，库里只存这里的哈希。
    选 sha256 而非 HMAC：token 本身是 token_hex(1024) 的 1024 字节高熵随机值，
    离线爆破不可行；框架也没有稳定的服务端密钥可用于 HMAC，引入密钥管理
    反而扩大故障面。定长 64 字符让等值查询能走索引、compare_digest 代价恒定，
    避免对 2048 字符明文列做比较 / 建索引。
    """
    return hash_session_token(token)


def create_web_app(framework) -> Flask:
    """
    创建 Flask 应用并注册所有路由
    :param framework: Framework 实例
    """
    app = Flask(__name__, static_folder=None)
    app._framework = framework
    web_cfg = framework.config.get('web', {})

    # 请求体上限：未认证端点（登录 / 蜜罐兜底）也会解析 body，必须在鉴权前限额。
    # MAX_CONTENT_LENGTH 同时约束带 Content-Length 的请求和分块请求（读取时截断）；
    # before_request 再按 Content-Length 短路，避免大 body 进入后续处理链。
    try:
        _max_body_bytes = max(1, int(web_cfg.get('max_body_bytes', 16 * 1024 * 1024)))
    except (TypeError, ValueError):
        _max_body_bytes = 16 * 1024 * 1024
    app.config['MAX_CONTENT_LENGTH'] = _max_body_bytes

    @app.before_request
    def _body_size_guard():
        length = request.content_length
        if length is not None and length > _max_body_bytes:
            return jsonify({'code': 413, 'msg': '请求体过大'}), 413
        return None

    db = framework.db
    plugins_dir = framework.plugin_loader.plugins_dir

    # ---- 解析安全等级：一个 security.level 档位决定蜜罐 / 响应头 / 拉黑等全部默认值 ----
    from framework.api.security_levels import resolve as _resolve_security
    _sec = _resolve_security(framework.config.get('security'))
    _hdr_cfg = _sec['headers']
    _hp_cfg = _sec['honeypot']
    _hc_cfg = _sec['human_check']
    _SILENT_AUTH = bool(_sec.get('silent_auth', True))
    logger.info(f"[安全] 等级={_sec['level']}({_sec['level_label']}) "
                f"响应头={_hdr_cfg.get('enabled')} 蜜罐={_hp_cfg.get('enabled')} "
                f"诱饵集={_hp_cfg.get('decoy_set')} 人机验证={_hc_cfg.get('enabled')} "
                f"认证静默={_SILENT_AUTH}")

    # ---- 端口隔离：WebUI 与 API 可各自独立监听 ----
    # web.api_port 非空且 != web.port 时启用：
    #   WebUI 端口 → 只提供前端静态文件 + 蜜罐诱饵，不暴露任何真实 API
    #   API   端口 → 只提供 /api/*
    # 两者在同一进程内，共享黑名单 / 票据 / 会话状态（天然同步）。
    _web_port = str(int(web_cfg.get('port', 8080) or 8080))
    _raw_api_port = int(web_cfg.get('api_port', 0) or 0)
    _api_port = str(_raw_api_port) if _raw_api_port else _web_port
    SPLIT_PORTS = _api_port != _web_port
    if SPLIT_PORTS:
        logger.info(f"[端口隔离] 已启用：WebUI={_web_port}（无真实 API）  API={_api_port}")

    # ---- 纯 API 模式：ui_enabled=false 时只起 API 监听，不提供 WebUI 前端 ----
    _ui_raw = web_cfg.get('ui_enabled', True)
    if isinstance(_ui_raw, bool):
        _UI_ENABLED = _ui_raw
    elif isinstance(_ui_raw, str):
        _UI_ENABLED = str(_ui_raw).strip().lower() in ('1', 'true', 'yes', 'y', 'on')
    else:
        _UI_ENABLED = bool(_ui_raw)
    _API_ONLY = not _UI_ENABLED
    if _API_ONLY:
        logger.info(f"[纯API模式] ui_enabled=false：本进程仅 API 端口={_api_port} 提供真实 /api/*"
                    f"（不启动 WebUI 前端，非 /api/* 一律 404）")

    @app.route('/webui-config.js')
    def _webui_config():
        """前端配置：告诉页面真实 API 在哪（端口隔离时用，同源外部脚本，CSP 允许）"""
        if not SPLIT_PORTS:
            base = ''
        else:
            host = (request.host or '').split(':')[0]
            scheme = 'https' if request.is_secure else 'http'
            base = f'{scheme}://{host}:{_api_port}'
        resp = Response(f'window.__ZC_API_BASE__ = "{base}";\n',
                        mimetype='application/javascript')
        resp.headers['Cache-Control'] = 'no-store'
        return resp

    # 健康探针路径：编排系统不感知端口隔离/纯 API 模式，必须任何端口都可达。
    # /metrics 挂在 WebUI 的 Flask app 上，与 /api/* 同侧（不是 1145 的 http_api 插件）：
    # 未开 web.api_port 时与 WebUI 同端口，靠 metrics_token / 仅本机回环保护；
    # 开 web.api_port 后才与 WebUI 端口隔离，WebUI 端口侧交给诱饵。
    from framework.api.observability import METRICS_PATH as _METRICS_PATH
    from framework.api.observability import PROBE_PATHS as _PROBE_PATHS

    @app.before_request
    def _port_split_guard():
        """按监听端口隔离职责：WebUI 端口无真实 API，API 端口无静态页面；
        纯 API 模式下本进程只认 /api/*，其余一律 404（不提供前端、也不挂诱饵）。
        健康探针例外：任何端口/模式下都放行（否则容器探针永远失败）。"""
        path = request.path or ''
        # 存活/就绪探针：不区分端口，直接放行
        if path in _PROBE_PATHS:
            return None
        _is_metrics = (path == _METRICS_PATH)
        # 纯 API 模式：本进程只监听 API，非 /api/* 一律 404（指标端点同侧放行）
        if _API_ONLY:
            if not path.startswith('/api/') and not _is_metrics:
                return jsonify({'code': 404, 'msg': 'Not Found'}), 404
            return None
        if not SPLIT_PORTS:
            return None
        srv = str(request.environ.get('SERVER_PORT') or '')

        # API 端口：只服务 /api/*（含指标端点）
        if srv == _api_port:
            if not path.startswith('/api/') and not _is_metrics:
                return jsonify({'code': 404, 'msg': 'Not Found'}), 404
            return None

        # WebUI 端口：不暴露真实 API，一律交给诱饵
        if srv == _web_port and (path.startswith('/api/') or _is_metrics):
            endpoint = getattr(request.url_rule, 'endpoint', '') or ''
            if not endpoint.startswith('_honeypot'):
                from framework.api import honeypot as _hpm
                _hpm.record_hit(path, 'WebUI 端口探测真实 API')
                return _hpm.body_generic_decoy()
        return None

    # ---- 跨域支持（自定义网页 / 第三方面板跨源调用 API 用）----
    _cors_cfg = (
        framework.config.get('security', {}).get('cors_allowed_origins')
        or framework.config.get('web', {}).get('cors_allowed_origins')
    )

    def _resolve_cors_origin():
        origin = request.headers.get('Origin')
        if not origin:
            return None
        # 端口隔离：同一主机的 WebUI 端口始终允许调用 API 端口
        if SPLIT_PORTS:
            try:
                scheme = 'https' if request.is_secure else 'http'
                if origin.startswith(scheme + '://'):
                    rest = origin[len(scheme) + 3:].rstrip('/')
                    ohost, sep, oport = rest.partition(':')
                    oport = oport or ('443' if scheme == 'https' else '80')
                    # 只放行配置里的 WebUI 端口。旧实现只比主机名、不校验端口，
                    # 同主机任意端口的页面都能拿到 ACAO + ACAC（SameSite=Lax 对
                    # 同站跨源仍会带 Cookie），构成完整的跨源读通道。
                    if ohost == (request.host or '').split(':')[0] and oport == _web_port:
                        return origin
            except Exception as _exc:
                logger.debug('[_resolve_cors_origin] 捕获异常后按降级路径继续: %s', _exc)
        if _cors_cfg:
            if isinstance(_cors_cfg, str):
                allowed = [o.strip() for o in _cors_cfg.split(',') if o.strip()]
            else:
                allowed = [str(o).strip() for o in _cors_cfg]
            return origin if origin in allowed else None
        # 未配置 cors_allowed_origins 时不再反射任意 Origin：旧实现 return origin
        # 配合 Allow-Credentials:true，任何第三方站点都能跨源读取带凭据的 /api
        # 响应。同源请求本来就不受 CORS 约束，无需该头。
        return None

    @app.after_request
    def _cors_headers(resp):
        origin = _resolve_cors_origin()
        if not origin:
            return resp
        resp.headers['Access-Control-Allow-Origin'] = origin
        resp.headers['Access-Control-Allow-Credentials'] = 'true'
        resp.headers['Access-Control-Allow-Headers'] = \
            'Content-Type, Authorization, X-Requested-With'
        resp.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, DELETE, OPTIONS'
        resp.headers['Vary'] = 'Origin'
        return resp

    @app.before_request
    def _cors_preflight():
        if request.method == 'OPTIONS':
            return ('', 204)
        return None

    # ---- 安全响应头 + 技术栈指纹隐藏 ----
    # 生效值来自 security.level 档位解析（见上方 _hdr_cfg）
    _HEADERS_ENABLED = bool(_hdr_cfg.get('enabled', True))
    _SERVER_IDENT = str(_hdr_cfg.get('server', '') or '')

    def _build_csp(relaxed: bool = False, flutter: bool = False) -> str:
        """构建 CSP。

        relaxed=True 用于插件自建页面（含内联脚本），放宽 script-src；
        flutter=True 用于 /flutter/ 下的 Flutter 产物：CanvasKit 是 wasm，
        实例化需要 'wasm-unsafe-eval'，且 bootstrap 会从 blob: 拉脚本。
        """
        custom = _hdr_cfg.get('csp')
        if isinstance(custom, str) and custom.strip():
            return custom.strip()
        # 官方 WebUI bundle（Vue/Element Plus 构建产物）使用 eval/Function，
        # 且会创建 blob: Worker；不放行会导致侧栏/设置页脚本与 Worker 全被 CSP 拦掉。
        if relaxed:
            script_src = "'self' 'unsafe-inline' 'unsafe-eval'"
        elif flutter:
            script_src = "'self' 'unsafe-eval' 'wasm-unsafe-eval' blob:"
        else:
            script_src = "'self' 'unsafe-eval'"
        return (
            "default-src 'self'; "
            f"script-src {script_src}; "
            "worker-src 'self' blob:; "
            "style-src 'self' 'unsafe-inline'; "
            # 面板背景图是用户在设置里填的第三方 API（如岁月小筑随机图）；
            # 放行其图片域名，否则 CSP 会把背景拦成空白。只放行 img-src，
            # 不放行 script/connect —— 第三方只提供静态图片，不执行代码。
            "img-src 'self' data: blob: http://img.xjh.me https://img.xjh.me; "
            "font-src 'self' data:; "
            "connect-src 'self'; "
            "frame-src 'self'; "
            "object-src 'none'; "
            "base-uri 'self'; "
            "form-action 'self'; "
            "frame-ancestors 'self'"
        )

    @app.after_request
    def _security_headers(resp):
        if not _HEADERS_ENABLED:
            return resp
        resp.headers.setdefault('X-Content-Type-Options', 'nosniff')
        resp.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
        resp.headers.setdefault('Referrer-Policy', 'same-origin')
        resp.headers.setdefault(
            'Permissions-Policy',
            'geolocation=(), microphone=(), camera=(), payment=(), usb=()')
        resp.headers.setdefault('Cross-Origin-Opener-Policy', 'same-origin')
        resp.headers.setdefault('X-Permitted-Cross-Domain-Policies', 'none')
        resp.headers.setdefault('X-Robots-Tag', 'noindex, nofollow')
        # 插件自建页面允许内联脚本，其余走严格 CSP；/flutter/ 额外放行 wasm
        path = request.path or ''
        relaxed = path.startswith('/api/plugin_webui/')
        flutter = path.startswith('/flutter/')
        resp.headers.setdefault('Content-Security-Policy',
                                _build_csp(relaxed, flutter))
        # 指纹隐藏：删除/覆盖 Server 与 X-Powered-By
        if _SERVER_IDENT:
            resp.headers['Server'] = _SERVER_IDENT
        else:
            resp.headers.pop('Server', None)
        resp.headers.pop('X-Powered-By', None)
        return resp

    # ---- 统一错误页（不泄露框架指纹与堆栈）----
    @app.errorhandler(404)
    def _err_404(e):
        return jsonify({'code': 404, 'msg': 'Not Found'}), 404

    @app.errorhandler(405)
    def _err_405(e):
        return jsonify({'code': 405, 'msg': 'Method Not Allowed'}), 405

    @app.errorhandler(500)
    def _err_500(e):
        logger.exception("Web 请求内部错误")
        return jsonify({'code': 500, 'msg': 'Internal Server Error'}), 500

    @app.errorhandler(Exception)
    def _err_any(e):
        from werkzeug.exceptions import HTTPException
        if isinstance(e, HTTPException):
            return e
        logger.exception("Web 未捕获异常")
        return jsonify({'code': 500, 'msg': 'Internal Server Error'}), 500

    # ---- 登录防爆破（内存限速：同一 IP 10 分钟内最多失败 5 次）----
    _login_failures = {}  # ip -> list[timestamp]
    _login_lock = threading.Lock()
    _LOGIN_FAIL_WINDOW = 600
    _LOGIN_FAIL_LIMIT = 5
    _LOGIN_FAIL_MAX = 4096   # 唯一失败 IP 的总量上限（与 _auth_failures 同口径）
    # 运维/回归测试可直接观察这张表，与 app.dual_auth 的暴露方式一致。
    app._login_failures = _login_failures

    def _trim_login_failures(ip: str, now: float) -> list:
        """须在 _login_lock 内调用：只裁剪指定 IP 的窗口。"""
        ts = [t for t in _login_failures.get(ip, []) if now - t < _LOGIN_FAIL_WINDOW]
        if ts:
            _login_failures[ip] = ts
        else:
            _login_failures.pop(ip, None)
        return ts

    def _evict_login_failures(now: float):
        """须在 _login_lock 内调用：先淘汰过期 IP，再按最后失败时间硬截断。"""
        if len(_login_failures) <= _LOGIN_FAIL_MAX:
            return
        stale = [k for k, v in _login_failures.items()
                 if not v or now - v[-1] >= _LOGIN_FAIL_WINDOW]
        for k in stale:
            _login_failures.pop(k, None)
        while len(_login_failures) > _LOGIN_FAIL_MAX:
            oldest = min(_login_failures,
                         key=lambda k: (_login_failures[k][-1]
                                        if _login_failures[k] else 0))
            _login_failures.pop(oldest, None)

    def _login_rate_gate(ip: str) -> bool:
        """检查与记账合并在同一临界区：通过即预留一次失败额度（审计 R10-P1）。

        此前先 _check_login_rate 再 _record_login_failure，两个独立锁窗口让同一 IP
        的整批并发请求都能通过检查；现在并发批次最多只有 5 个请求进入密码校验。
        """
        now = time.time()
        with _login_lock:
            ts = _trim_login_failures(ip, now)
            if len(ts) >= _LOGIN_FAIL_LIMIT:
                return False
            _login_failures.setdefault(ip, []).append(now)
            _evict_login_failures(now)
            return True

    def _check_login_rate(ip: str) -> bool:
        """兼容旧调用：只判断不记账；登录路径改用 _login_rate_gate。"""
        now = time.time()
        with _login_lock:
            return len(_trim_login_failures(ip, now)) < _LOGIN_FAIL_LIMIT

    def _record_login_failure(ip: str):
        now = time.time()
        with _login_lock:
            _login_failures.setdefault(ip, []).append(now)
            _trim_login_failures(ip, now)
            _evict_login_failures(now)

    def _clear_login_failures(ip: str):
        with _login_lock:
            _login_failures.pop(ip, None)

    # ---- 公开接口限速（/api/version 等无需认证端点防刷）----
    _pub_rate = {}            # ip -> list[timestamp]
    _pub_rate_lock = threading.Lock()
    _PUB_RATE_MAX = 30        # 每窗口最多请求数
    _PUB_RATE_WINDOW = 60     # 窗口秒数

    def _check_public_rate(ip: str) -> bool:
        """滑动窗口限速：同一 IP 每 60 秒最多 _PUB_RATE_MAX 次"""
        now = time.time()
        with _pub_rate_lock:
            ts_list = [t for t in _pub_rate.get(ip, []) if now - t < _PUB_RATE_WINDOW]
            if len(ts_list) >= _PUB_RATE_MAX:
                return False
            ts_list.append(now)
            _pub_rate[ip] = ts_list
            return True

    # ---- 双请求防破解认证系统 ----
    dual_auth = DualRequestAuthSystem(framework.config.get('security', {}), db=db)
    # 挂到 app 上：运维脚本 / 测试需要直接解封 IP 或查黑名单，此前只能绕过 HTTP，
    # 内部测试因此拿不到这个实例（封了 127.0.0.1 后无法自解）。
    app.dual_auth = dual_auth

    # 软封禁的「登录自救通道」：旧缓存文件 / 未知路径 / 认证累计失败这类弱证据
    # 误封风险高。一旦连登录页和登录接口都拦死，用户只能干等 TTL 到期，这才是
    # 「拉黑太离谱」的根源。软封禁只拦业务 API，保留：登录页静态资源、登录接口、
    # PoW 挑战接口，让真人能重新登录；登录成功后由 auth.login 自动解除软封禁。
    _SELF_HELP_PATHS = ('/', '/login', '/eula', '/reset', '/index.html')

    @app.before_request
    def _global_blacklist_guard():
        """全局黑名单拦截：硬封禁拦全部；软封禁放行登录自救链路"""
        ip = get_client_ip()
        if dual_auth.is_whitelisted(ip) or not dual_auth.is_blacklisted(ip):
            return None
        if dual_auth.is_soft_blacklisted(ip):
            # /api/v1/* 与原路径共用策略，归一后再判自救白名单
            path = canonical_api_path(request.path or '')
            # 页面与静态资源（登录页能加载）。注意排除 /js/local.debug.js：
            # 那是强证据陷阱，若随 /js/ 一起放行，软封禁 IP 命中它就会被升级成
            # 硬封禁、失去自救能力；让它按蜜罐正常走（命中→硬封禁是应有行为）。
            _static_ok = (path.startswith('/js/') and path != '/js/local.debug.js') or path.startswith(('/css/', '/img/'))
            if (path in _SELF_HELP_PATHS or _static_ok
                    or path in ('/favicon.ico', '/theme-init.js')):
                return None
            # 登录链路接口（能重新登录 + 完成 PoW）
            if path in ('/api/login', '/api/challenge', '/api/challenge/verify',
                        '/api/version', '/api/session/handshake', '/api/session/confirm'):
                return None
        return jsonify({'code': 403, 'msg': '访问被拒绝'}), 403

    # ---- 全局 / 分级限速（此前仅个别端点有限速，其余 ~136 个 /api/* 零限速）----
    # 设计依据：ipferret / stacklesson / renode / blue.tymyrddin 关于滑动窗口优于固定窗口、
    # 多维度(全局 QPS + 单 IP + 路由分档)同时限速、路径需归一化的结论。
    from framework.api import ratelimit as _rl
    _RL_CFG = (framework.config.get('security', {}) or {}).get('rate_limit', {}) or {}
    _rate_guard = _rl.RateLimitGuard(
        _RL_CFG,
        is_exempt=lambda ip: dual_auth.is_whitelisted(ip) or dual_auth.is_internal(ip),
    )

    # 配置热应用：限速器在启动时由配置构建，改 config.yaml 不会自己变；
    # 这里注册 applier，使「设置 → 安全/限速」保存后立即按新参数拦截。
    from framework import hotapply as _hotapply

    def _apply_security_hot(_fw, _cfg):
        rl = (_cfg or {}).get('rate_limit')
        if not isinstance(rl, dict) or not rl:
            return []
        changed = _rate_guard.update_config(rl)
        if not changed:
            return []
        return [(f'限速参数即时生效（{", ".join(changed)}）；'
                f'蜜罐/人机验证参数重启后生效')]

    _hotapply.register('security', _apply_security_hot)

    @app.before_request
    def _global_rate_guard():
        """全局限速闸门：覆盖全部 /api/*（含此前零限速的端点）。
        白名单/内网 IP 默认豁免；命中认证/挑战等高危前缀走更严档；
        超限返回 429 + Retry-After（便于正常客户端退避，而非 444 静默）。"""
        path = canonical_api_path(request.path or '')
        if not path.startswith('/api/'):
            return None
        ip = get_client_ip()
        allowed, retry = _rate_guard.check(ip, path)
        if not allowed:
            logger.info(f"[限速] 拦截: {request.method} {path} ← {ip} retry={retry}s")
            resp = jsonify({'code': 429, 'msg': '请求过于频繁，请稍后再试'})
            resp.status_code = 429
            if retry:
                resp.headers['Retry-After'] = str(retry)
            return resp
        return None

    # ---- JS 人机验证（工作量证明）----
    # 客户端必须先执行 JS 求解 challenge，换取通行票据（请求头 X-ZC-Pass），
    # 之后所有 API 请求携带该票据。纯脚本不执行 JS → 拿不到票据 → 被静默丢弃。
    from framework.api import human_check as _hc
    _HC_ENABLED = bool(_hc_cfg.get('enabled', True))
    _HC_APPLY_TO = str(_hc_cfg.get('apply_to', 'all') or 'all').lower()
    _HC_BYPASS_WL = bool(_hc_cfg.get('bypass_whitelist', False))
    _HC_DIFFICULTY = int(_hc_cfg.get('difficulty', 4) or 4)
    _HC_CHALLENGE_TTL = int(_hc_cfg.get('challenge_ttl', 120) or 120)
    _HC_TICKET_TTL = int(_hc_cfg.get('ticket_ttl', 1800) or 1800)

    @app.route('/api/challenge', methods=['GET'])
    def _issue_challenge():
        """下发人机验证 challenge（无需票据）"""
        return jsonify({'code': 0,
                        'data': _hc.issue_challenge(_HC_DIFFICULTY, _HC_CHALLENGE_TTL)})

    @app.route('/api/challenge/verify', methods=['POST'])
    def _verify_challenge():
        """复核工作量证明并签发通行票据"""
        data = request.get_json(silent=True) or {}
        ticket = _hc.verify(data.get('challenge'), data.get('nonce'), _HC_TICKET_TTL,
                           client_ip=get_client_ip())
        if not ticket:
            return jsonify({'code': 400, 'msg': '验证失败'}), 400
        return jsonify({'code': 0, 'data': {'ticket': ticket, 'ttl': _HC_TICKET_TTL}})

    @app.before_request
    def _human_check_guard():
        """未携带有效通行票据的 API 请求 → 静默丢弃（诱饵端点与插件路由除外）"""
        if not _HC_ENABLED or _HC_APPLY_TO == 'none':
            return None
        path = canonical_api_path(request.path or '')
        if not path.startswith('/api/'):
            return None
        # 挑战接口本身、以及插件自建页面（iframe 无法携带票据）免检
        if path.startswith(('/api/challenge', '/api/plugin_webui')):
            return None
        # 诱饵端点与插件自注册路由不受拦截：诱饵要让扫描器咬到才有价值，
        # 插件页面（iframe）也无法携带票据。
        endpoint = getattr(request.url_rule, 'endpoint', '') or ''
        if endpoint.startswith(('_honeypot', '_zcbot_api_')):
            return None
        if _HC_APPLY_TO == 'login' and path != '/api/login':
            return None
        ip = get_client_ip()
        if _HC_BYPASS_WL and (dual_auth.is_whitelisted(ip) or dual_auth.is_internal(ip)):
            return None
        if _hc.is_valid_ticket(request.headers.get('X-ZC-Pass'), remote_ip=ip):
            return None
        logger.info(f"[人机验证] 未通过，静默丢弃: {request.method} {path} ← {ip}")
        return _silent_drop()

    # ---- 认证失败防护：tarpit 延迟 + 中性响应 + 阈值自动拉黑 ----
    # 目标：无效/缺失 token 不再返回「令牌无效或已过期」这类可区分信息，
    #      改为统一的 Unauthorized + 随机延迟 + 记风险；同一 IP 反复失败则拉黑。
    # 生效值来自 security.level 档位解析（见上方 _hp_cfg）
    _AUTH_FAIL_LIMIT = int(_hp_cfg.get('auth_fail_blacklist', 20) or 0)
    _AUTH_FAIL_WINDOW = int(_hp_cfg.get('auth_fail_window', 300) or 300)
    _AUTH_TARPIT_MS = int(_hp_cfg.get('tarpit_auth_ms', 800) or 0)
    _AUTH_DECOY = bool(_hp_cfg.get('invalid_token_decoy', False))
    # 认证失败属于弱证据（旧缓存带着过期 token 反复请求就会命中），用软封禁 +
    # 短 TTL，避免真人被锁一小时。强证据诱饵仍用 blacklist_ttl。
    _SOFT_BAN_TTL = int(_hp_cfg.get('soft_ban_ttl', 300) or 0)
    _AUTH_BLACKLIST_TTL = _SOFT_BAN_TTL if _SOFT_BAN_TTL > 0 else int(_hp_cfg.get('blacklist_ttl', 3600) or 0)
    _auth_failures = {}      # ip -> list[timestamp]
    _auth_fail_lock = threading.Lock()

    def _record_auth_failure(ip: str):
        """记录认证失败；达到阈值自动拉黑（内网/白名单由 dual_auth 豁免）"""
        if not ip or ip == 'unknown':
            return
        now = time.time()
        hit = False
        with _auth_fail_lock:
            lst = [t for t in _auth_failures.get(ip, []) if now - t < _AUTH_FAIL_WINDOW]
            lst.append(now)
            _auth_failures[ip] = lst
            if len(_auth_failures) > 4096:
                stale = [k for k, v in _auth_failures.items()
                         if not v or now - v[-1] >= _AUTH_FAIL_WINDOW]
                for k in stale:
                    _auth_failures.pop(k, None)
                # 全是新 IP（轮换伪造）时 stale 为空，仍需硬上限淘汰（审计 D-15-3）
                while len(_auth_failures) > 4096:
                    oldest = min(_auth_failures,
                                 key=lambda k: (_auth_failures[k][-1] if _auth_failures[k] else 0))
                    _auth_failures.pop(oldest, None)
            if _AUTH_FAIL_LIMIT > 0 and len(lst) >= _AUTH_FAIL_LIMIT:
                hit = True
        if hit:
            try:
                expires_at = (time.time() + _AUTH_BLACKLIST_TTL) if _AUTH_BLACKLIST_TTL > 0 else None
                dual_auth.blacklist(ip, reason=f'认证连续失败 {len(lst)} 次',
                                    source='honeypot', expires_at=expires_at, soft=True)
                logger.warning(f"[认证防护] IP 因连续认证失败被软封禁: {ip}")
            except Exception as e:
                logger.warning(f"[认证防护] 拉黑失败 {ip}: {e}")

    def _deny_auth():
        """统一的认证拒绝：延迟 + （按配置）静默丢弃 / 中性文案"""
        _record_auth_failure(get_client_ip())
        _tarpit_sleep(_AUTH_TARPIT_MS)
        if _AUTH_DECOY:
            # 诱饵模式：返回看似成功的假数据（会让前端无法感知过期，谨慎开启）
            return jsonify({'code': 0, 'msg': 'ok',
                            'data': {'server': 'node-01', 'token': secrets.token_hex(16)}})
        if _SILENT_AUTH:
            # 「不对就不理」：不返回任何有意义内容，仅关闭连接
            return _silent_drop()
        return jsonify({'code': 401, 'msg': 'Unauthorized'}), 401

    # ---- 刷新过快检测（同一 IP 5 秒内刷新页面 ≥2 次 → 引导到 /reset）----
    _refresh_windows = {}          # ip -> list[timestamp]（仅记录页面导航请求）
    _refresh_lock = threading.Lock()
    _REFRESH_WINDOW = 5            # 秒
    _REFRESH_LIMIT = 5             # 窗口内触发阈值

    @app.before_request
    def _detect_rapid_reload():
        """同一 IP 在 5 秒内刷新页面超过阈值时，重定向到 /reset 恢复页。"""
        if request.method != 'GET':
            return None
        path = request.path or '/'
        is_page = (path == '/' or path.endswith('.html') or path == '/reset')
        if not is_page or path.startswith('/api/'):
            return None
        ip = get_client_ip()
        now = time.time()
        with _refresh_lock:
            ts = [t for t in _refresh_windows.get(ip, []) if now - t < _REFRESH_WINDOW]
            ts.append(now)
            _refresh_windows[ip] = ts
            count = len(ts)
            if len(_refresh_windows) > 2048:
                stale = [k for k, v in _refresh_windows.items() if not v or now - v[-1] >= 600]
                for k in stale:
                    _refresh_windows.pop(k, None)
                while len(_refresh_windows) > 2048:
                    oldest = min(_refresh_windows,
                                 key=lambda k: (_refresh_windows[k][-1] if _refresh_windows[k] else 0))
                    _refresh_windows.pop(oldest, None)
        if count >= _REFRESH_LIMIT and path != '/reset':
            from flask import redirect
            return redirect('/reset', code=302)
        return None

    # ---- 扩展点：Web 请求前后（插件可在此做鉴权增强/审计/改写响应）----
    @app.before_request
    def _hook_before_request():
        """请求前扩展点：handler 可返回 Flask Response 以短路请求。"""
        fw = getattr(app, '_framework', None)
        hooks = getattr(fw, 'hooks', None) if fw else None
        if hooks is None:
            return None
        try:
            results = hooks.trigger_sync('http.before_request', request)
            for r in (results or []):
                if r is False:
                    # 短路点 serial guard 崩溃/超时/无 loop 时，registry 用 False
                    # 表达 fail-closed 否决（hooks.py:511-516、559-565）；Web 层
                    # 若只认 Response 就会把崩掉的鉴权当成放行。
                    return Response('Forbidden', status=403)
                if hasattr(r, 'status_code'):   # 形如 Flask Response
                    return r
        except Exception as e:
            logger.warning(f"http.before_request 扩展点异常: {e}")
        return None

    @app.after_request
    def _hook_after_request(resp):
        """请求后扩展点：可读取/改写响应，必须返回响应对象。"""
        fw = getattr(app, '_framework', None)
        hooks = getattr(fw, 'hooks', None) if fw else None
        if hooks is not None:
            try:
                results = hooks.trigger_sync('http.after_request', request, resp) or []
                # 插件可改写响应：取最后一个有效 Response（审计 D-15-2）
                for r in reversed(results):
                    if r is not None and hasattr(r, 'status_code'):
                        resp = r
                        break
            except Exception as e:
                logger.warning(f"http.after_request 扩展点异常: {e}")
        return resp

    # ---- 共享工具函数（版本 / yaml / 插件市场 / GitHub 下载）----
    from framework.api.app_helpers import make_app_helpers
    helpers = make_app_helpers(framework, db, plugins_dir)

    _trusted_proxies = set(framework.config.get('security', {}).get('trusted_proxies', []))

    def get_client_ip():
        # 后台任务 / CLI 也会调 audit_log，此时没有 Flask 请求上下文；
        # 直接读 request.remote_addr 会抛 "Working outside of request context"。
        if not has_request_context():
            return 'system'
        # 【踩坑保佑】部署上线 反向代理XFF
        # 坑：让风控把攻击者识别成本机  →  get_client_ip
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

        import ipaddress

        remote = request.remote_addr or 'unknown'
        if _trusted_proxies and remote in _trusted_proxies:
            xff = request.headers.get('X-Forwarded-For', '')
            if xff:
                # 从右往左跳过可信代理跳，取第一个不可信的跳（审计 D-15-1）。
                # 原来的 parts[0] 是客户端自己写的最左值，伪造 127.0.0.1
                # 即可命中白名单绕过所有 IP 风控。
                parts = [p.strip() for p in xff.split(',') if p.strip()]
                for candidate in reversed(parts):
                    try:
                        ipaddress.ip_address(candidate)
                    except ValueError:
                        continue                      # 非合法 IP：跳过，不采信
                    if candidate not in _trusted_proxies:
                        return candidate
        return remote

    def audit_log(admin_id, admin_name, action, target_type=None, target_name=None,
                  detail=None, result='success', error_message=None):
        """记录审计日志"""
        try:
            db.execute(
                "INSERT INTO audit_logs (admin_id, admin_name, action, target_type, target_name, "
                "detail, ip_address, result, error_message) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (admin_id, admin_name, action, target_type, target_name,
                 json.dumps(redact_detail(detail), ensure_ascii=False) if detail else None,
                 get_client_ip(), result, error_message)
            )
        except Exception as e:
            logger.error(f"审计日志写入失败: {e}")

    def _extract_token(req):
        """从 Authorization: Bearer xxx 头或 Cookie 提取 token"""
        auth = req.headers.get('Authorization', '')
        if auth.startswith('Bearer '):
            return auth[7:]
        return req.cookies.get('zcbot_token')

    def _silent_drop():
        """
        静默丢弃：不返回任何有意义的内容，仅关闭连接。
        语义等同 nginx 的 444（"不理会"），用于「认证不对就不理」的场景：
        扫描器/脚本拿不到 401 JSON，也就无法据此判断端点是否存在。

        注意：不能设置 Connection: close —— 按 PEP 3333，hop-by-hop 头
        不允许由 WSGI 应用设置，waitress 会直接抛 AssertionError。
        """
        return Response(b'', status=444, mimetype='text/plain')

    def _verify_token(token):
        """验证 token，返回 admin 字典或 None（支持用户会话 token 与接口令牌 API Key）"""
        if not token:
            return None
        # 应急 token 自包含校验：不查库（库此刻可能已损坏），带 emergency 标记。
        # 必须放在所有查库分支之前，否则 DB 一坏就先抛异常/返回 None 了。
        emergency = _verify_emergency_token(token)
        if emergency:
            return emergency
        if len(token) == 2048:
            # 库里只存 sha256 摘要：用定长 64 字符的 token_hash 走索引定位，
            # 再以 compare_digest 做常量时间二次确认（DB 等值匹配受 collation
            # 大小写 / 尾随空格影响，且把「是否命中」收敛到一处更安全）。
            expected = _hash_token(token)
            row = db.query_one(
                "SELECT id, username, role, is_active, token_created_at, token_hash "
                "FROM admin_users WHERE token_hash = %s",
                (expected,)
            )
            if row and row['is_active'] and row.get('token_hash') \
                    and secrets.compare_digest(str(row['token_hash']), expected):
                timeout = web_cfg.get('token_timeout') or web_cfg.get('session_timeout', 86400)
                if row['token_created_at']:
                    created = row['token_created_at']
                    if isinstance(created, str):
                        try:
                            created = datetime.strptime(created, '%Y-%m-%d %H:%M:%S')
                        except ValueError:
                            return None
                    expiry = created + timedelta(seconds=timeout)
                    if datetime.now() > expiry:
                        return None
                return {'id': row['id'], 'username': row['username'], 'role': row['role']}
        if len(token) >= 40:
            # 库里只存摘要（v11 起）：明文 API Key 先算摘要再等值查索引，
            # 命中后用 compare_digest 二次确认，避免 collation 带来的误判。
            expected = hash_api_key(token)
            _cols = ("SELECT id, name, role, is_active, expires_at, last_used_at, token "
                     "FROM api_tokens WHERE token = %s")
            row = db.query_one(_cols, (expected,))
            matched = bool(row) and api_key_matches(str(row.get('token') or ''), token)
            if not matched:
                # 兼容尚未执行 v11 迁移的老库：明文等值查一次，命中即立刻把该行
                # 收敛成摘要。正常（已迁移）路径只有上面一次查询，没有额外开销。
                old = db.query_one(_cols, (token,))
                if old and not is_hashed_api_key(str(old.get('token') or '')):
                    row, matched = old, True
                    try:
                        db.execute(
                            "UPDATE api_tokens SET token = %s WHERE id = %s",
                            (expected, old['id']))
                        logger.info("API Key 明文已即时收敛为摘要: id=%s", old['id'])
                    except Exception as e:
                        logger.warning(f"API Key 明文即时收敛失败: {e}")
            if matched and row and row['is_active']:
                if row['expires_at']:
                    try:
                        if time.time() > float(row['expires_at']):
                            return None
                    except (ValueError, TypeError):
                        return None
                try:
                    db.execute(
                        "UPDATE api_tokens SET last_used_at = %s WHERE id = %s",
                        (str(int(time.time())), row['id'])
                    )
                except Exception as _exc:
                    logger.warning('[_verify_token] 捕获异常后按降级路径继续: %s', _exc)
                return {'id': 'api:' + str(row['id']), 'username': 'api:' + row['name'], 'role': row['role']}
        return None

    def _sync_token_cookie(resp, token: str):
        """将登录 token 同步到 HttpOnly Cookie（SameSite=Lax），供 iframe 场景兜底鉴权"""
        try:
            timeout = web_cfg.get('token_timeout') or web_cfg.get('session_timeout', 86400)
        except Exception as _exc:
            logger.warning('[_sync_token_cookie] 捕获异常后按降级路径继续: %s', _exc)
            timeout = 86400
        resp.set_cookie(
            'zcbot_token', token or '',
            max_age=timeout, path='/',
            httponly=True, samesite='Lax',
            secure=bool(request.is_secure),
        )

    def _auth_wrap(fn, super_only=False):
        """鉴权装饰器工厂：校验通过后把 token 同步种到 Cookie（iframe 场景兜底）"""
        @wraps(fn)
        def wrapper(*args, **kwargs):
            token = _extract_token(request)
            admin = _verify_token(token) if token else None
            if not admin:
                # 统一中性拒绝：不区分「未提供」「无效」「过期」，并计入风险
                return _deny_auth()
            if super_only and admin.get('role') != 'super':
                return jsonify({'code': 403, 'msg': '权限不足，需要超级管理员'}), 403
            request.admin = admin
            result = fn(*args, **kwargs)
            if isinstance(result, tuple):
                resp, status = result[0], (result[1] if len(result) > 1 else None)
            else:
                resp, status = result, None
            if isinstance(resp, Response):
                # 失败的响应不能把请求里的 token 再种回去：例如登出写库失败时
                # 会话并未撤销，回写同名 Cookie 会让「已退出」变成假象。
                code = status if status is not None else resp.status_code
                try:
                    code = int(code)
                except (TypeError, ValueError):
                    code = resp.status_code
                if 200 <= code < 300:
                    _sync_token_cookie(resp, token)
            return (resp, status) if status else resp
        return wrapper

    def require_auth(fn):
        """登录验证装饰器（基于 token）"""
        return _auth_wrap(fn, super_only=False)

    def require_super(fn):
        """超级管理员验证装饰器（基于 token）"""
        return _auth_wrap(fn, super_only=True)

    # ---- 构建共享上下文，分发给各功能域模块 ----
    ctx = SimpleNamespace(
        app=app,
        framework=framework,
        db=db,
        plugins_dir=plugins_dir,
        web_cfg=web_cfg,
        dual_auth=dual_auth,
        require_auth=require_auth,
        require_super=require_super,
        get_client_ip=get_client_ip,
        audit_log=audit_log,
        # token 相关
        _extract_token=_extract_token,
        _verify_token=_verify_token,
        _sync_token_cookie=_sync_token_cookie,
        _auth_wrap=_auth_wrap,
        _hash_token=_hash_token,
        # 限速 / 登录防爆破
        _check_login_rate=_check_login_rate,
        _login_rate_gate=_login_rate_gate,
        _record_login_failure=_record_login_failure,
        _clear_login_failures=_clear_login_failures,
        _check_public_rate=_check_public_rate,
        _rate_guard=_rate_guard,
        # 端口隔离（True 时首页需注入 /webui-config.js）
        api_split=SPLIT_PORTS,
        # 通用工具 / yaml / 插件市场 / GitHub（app_helpers 工厂）
        **helpers,
        # 日志经纪
        log_broker=log_broker,
    )

    # ---- 按功能域注册路由（各模块 import 后调用 register(ctx)）----
    from framework.api import (
        adapters,
        admins,
        aiwriter,
        apikeys,
        auth,
        background,
        backup,
        commands,
        config,
        console,
        dashboard,
        db_gateway,
        files,
        framework_ops,
        honeypot,
        logs,
        media,
        observability,
        perm_api,
        plugins,
        session_tokens,
        static_routes,
        stats,
        tasks,
        telemetry,
        users_groups,
        webchat,
        webui,
        workflows,
    )
    auth.register(ctx)
    adapters.register(ctx)
    admins.register(ctx)
    apikeys.register(ctx)
    backup.register(ctx)
    background.register(ctx)
    dashboard.register(ctx)
    plugins.register(ctx)
    commands.register(ctx)
    users_groups.register(ctx)
    tasks.register(ctx)
    telemetry.register(ctx)
    logs.register(ctx)
    media.register(ctx)
    config.register(ctx)
    console.register(ctx)
    aiwriter.register(ctx)
    # 健康探针 / 指标：必须早于蜜罐注册 —— 蜜罐的 /healthz /readyz /metrics 诱饵
    # 只在没有真实路由时才生效（其注册时自行跳过已被占用的路径）。
    observability.register(ctx)
    db_gateway.register(ctx)
    framework_ops.register(ctx)
    webui.register(ctx)
    webchat.register(ctx)
    files.register(ctx)
    stats.register(ctx)
    perm_api.register(ctx)
    workflows.register(ctx)
    # 会话令牌：默认关闭（security.session_tokens.enabled），开启后才注册握手端点与闸门。
    # 必须早于蜜罐注册 —— 蜜罐的 /api/<path> 兜底会吃掉未匹配的路径。
    session_tokens.register(ctx)
    static_routes.register(ctx)
    # 蜜罐最后注册：其兜底规则权重最低，仅在无真实路由匹配时生效
    honeypot.register(ctx)

    # ---- 插件自定义 API 路由挂载（framework.api.registry）----
    from framework.api import registry as _api_registry
    _api_registry.set_web_context(app, require_auth)
    _api_registry.mount_all(app, require_auth)

    # ---- /api/v1/* 别名（全部真实 API 都能带版本前缀访问，旧路径保持可用）----
    _mount_api_v1_aliases(app)

    return app


def _mount_api_v1_aliases(app):
    """给所有真实的 /api/* 规则补一条 /api/v1/* 别名。

    背景：插件与外部脚本已直接依赖 `/api/xxx`，未来做破坏性变更时没有落脚点。
    现在提前把「版本前缀」这条通道铺好：`/api/v1/xxx` 与 `/api/xxx` 指向同一个
    view_func，行为完全一致（不影响任何现有调用方）。

    只别名真实路由：蜜罐兜底（`_honeypot*`）与静态文件不参与，避免把诱饵
    也复制一份到 v1 下。
    """
    created = 0
    for rule in list(app.url_map.iter_rules()):
        path = rule.rule or ''
        if not path.startswith('/api/') or path.startswith('/api/v1/'):
            continue
        endpoint = rule.endpoint or ''
        if endpoint.startswith('_honeypot') or endpoint == 'static':
            continue
        view = app.view_functions.get(endpoint)
        if view is None:
            continue
        alias = '/api/v1' + path[len('/api'):]
        methods = set(rule.methods or ()) - {'HEAD', 'OPTIONS'}
        try:
            app.add_url_rule(alias, endpoint=endpoint, view_func=view,
                             methods=sorted(methods) or None)
            created += 1
        except Exception as e:
            logger.warning(f"[API 版本化] 别名注册失败 {alias}: {e}")
    if created:
        logger.info(f"[API 版本化] 已挂载 {created} 条 /api/v1/* 别名（旧路径保持不变）")


# 向后兼容 re-export（WebServer 本体已拆至 webserver.py）
from framework.api.webserver import WebServer

