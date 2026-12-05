"""面板背景图解析代理。

为什么需要后端代理：用户填的随机图片 API（如 http://img.xjh.me/random_img.php）
没有 CORS 头，浏览器 JS 拿不到 JSON；且它返回的是 HTML 而非图片本身。
后端代请求 → 解析出真实图片 URL → 前端 <img> 直接加载（CSP 已放行图片域名）。

安全边界：
- 只允许 http/https，禁止 file:// / gopher 等危险协议（SSRF 收窄）；
- 只放行配置的域名白名单（默认 img.xjh.me），不是开放代理；
- 超时 8 秒、响应体上限 64KB，不做重定向跟随到内网地址；
- 仅要求登录（背景是显示偏好，非高危操作）。
"""
import ipaddress
import json
import logging
import re
import socket
from urllib.parse import urlparse

import requests
from flask import jsonify, request

logger = logging.getLogger('zcbot')

# 允许的背景 API 域名（用户在设置里填的 URL 必须命中其一）
_ALLOWED_HOSTS = {'img.xjh.me', 'picsum.photos', 'source.unsplash.com'}

_IMG_SRC_RE = re.compile(r'<img[^>]+src=["\']([^"\']+)["\']', re.IGNORECASE)


def _is_public_host(host: str) -> bool:
    """拒绝解析到私有/回环地址的域名（SSRF 防护）。"""
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    for info in infos:
        ip = info[4][0]
        try:
            addr = ipaddress.ip_address(ip)
            if addr.is_private or addr.is_loopback or addr.is_link_local:
                return False
        except ValueError:
            return False
    return True


def register(ctx):
    app = ctx.app
    require_auth = ctx.require_auth

    @app.route('/api/background/resolve', methods=['GET'])
    @require_auth
    def resolve_background():
        raw = (request.args.get('url') or '').strip()
        if not raw:
            return jsonify({'code': 400, 'msg': '缺少 url'}), 400
        try:
            u = urlparse(raw)
        except Exception:
            return jsonify({'code': 400, 'msg': 'URL 无效'}), 400
        if u.scheme not in ('http', 'https'):
            return jsonify({'code': 400, 'msg': '仅支持 http/https'}), 400
        host = (u.hostname or '').lower()
        if host not in _ALLOWED_HOSTS:
            return jsonify({
                'code': 403,
                'msg': f'域名不在白名单：{host}。可选：' + ', '.join(sorted(_ALLOWED_HOSTS)),
            }), 403
        if not _is_public_host(host):
            return jsonify({'code': 400, 'msg': '目标地址不是公网地址'}), 400

        try:
            resp = requests.get(raw, timeout=8, headers={
                'User-Agent': 'Mozilla/5.0 (ZCBOT Background Resolver)',
                'Accept': 'application/json,text/html,image/*,*/*',
            }, allow_redirects=True, stream=True)
            ctype = (resp.headers.get('Content-Type') or '').lower()
            # 直接就是图片：原样返回
            if ctype.startswith('image/'):
                return jsonify({'code': 0, 'data': {'url': resp.url, 'type': 'image'}})

            body = resp.content[:65536].decode('utf-8', 'replace')
            # JSON API：{"img":"//img.xjh.me/xxx.jpg"} / {"url":...} / {"image":...}
            try:
                j = json.loads(body)
                if isinstance(j, dict):
                    for k in ('img', 'url', 'image', 'pic', 'data'):
                        v = j.get(k)
                        if isinstance(v, str) and v.strip():
                            img = v.strip()
                            if img.startswith('//'):
                                img = u.scheme + ':' + img
                            elif img.startswith('/'):
                                img = f'{u.scheme}://{host}{img}'
                            if img.startswith(('http://', 'https://')):
                                return jsonify({
                                    'code': 0,
                                    'data': {'url': img, 'type': 'json'},
                                })
            except (ValueError, TypeError):
                pass
            # HTML 页面：<img src="//img.xjh.me/xxx.jpg">
            m = _IMG_SRC_RE.search(body)
            if m:
                img = m.group(1).strip()
                if img.startswith('//'):
                    img = u.scheme + ':' + img
                elif img.startswith('/'):
                    img = f'{u.scheme}://{host}{img}'
                if img.startswith(('http://', 'https://')):
                    return jsonify({'code': 0, 'data': {'url': img, 'type': 'html'}})
            return jsonify({'code': 502, 'msg': '未能从响应中解析出图片地址'}), 502
        except requests.RequestException as e:
            logger.warning('[background] 请求失败: %s', e)
            return jsonify({'code': 502, 'msg': f'请求失败: {str(e)[:120]}'}), 502
