"""
蜜罐 / 诱饵端点模块（Honeypot / Decoy Endpoints）
=================================================
面向扫描器、自动化爆破与「顺手摸一下」的攻击者，提供大量**看起来极其真实**的
诱饵端点：假后台、假 .env、假 Git 泄露、假数据库导出、假密钥、假 OpenAPI、
假 Spring Actuator / Docker API、假 CI 配置……命中即记录、拉黑来源 IP，
并用随机延迟（tarpit）消耗扫描器预算。

本模块的全部行为由 `security.level` 档位统一驱动（见 framework/api/security_levels.py），
单个键可显式覆盖档位预设。

设计原则
--------
1. **零冲突**：诱饵路径绝不与真实路由重名；真实路由在 Werkzeug 路由表中权重更高，
   本模块只兜底「未被任何真实规则匹配」的路径。
2. **纯伪造**：所有返回的密钥 / 凭据 / Token 均为随机生成的假数据，
   不具备任何真实系统访问能力，仅用于钓鱼取证。
3. **内网豁免**：内网 / 白名单 IP 只记录不拉黑，避免误伤本机与局域网管理员。
4. **可关可调**：总开关 `security.level`（off/low/medium/high/paranoid）。

案例驱动的三项增强
------------------
- **canary（唯一追踪串）**：每次命中在响应体内植入一个唯一标识并记录映射关系。
  日后若某份"内部配置"在网上流出，可据此反查它是**哪一次访问**漏出去的。
  （源自公开案例：蜜罐作者用此法追溯泄露路径）
- **evasion_detect（绕过检测）**：识别 `/.//.env`、`%2eenv`、双重编码、路径穿越等
  路径变形手法 —— 会做这一步的说明**已经上钩**，属高价值告警。
- **诱饵集分级**：basic（核心）/ full（全量），由档位决定。
"""
import base64
import json
import logging
import os
import random
import re
import string
import threading
import time

from flask import Response, jsonify, request

logger = logging.getLogger('zcbot')

# 诱饵系统对外自报的身份（用于让假数据前后一致，更像一个真实内网系统）
_FAKE_HOST = 'zcbot-node-01'
_FAKE_DOMAIN = 'internal.zcbot.local'
_FAKE_INTERNAL_IP = '10.20.30.15'

# ---------------------------------------------------------------------------
# 共享 tarpit 闸门
# ---------------------------------------------------------------------------
# 延迟会让请求线程休眠。若不设上限，攻击者可用海量请求把工作线程全部占满，
# 形成「自我 DoS」。这里对并发休眠请求设硬上限，超出即直接放行（不延迟）。
_tarpit_active = 0
_tarpit_lock = threading.Lock()
_MAX_CONCURRENT_TARPIT = 16


# ---------------------------------------------------------------------------
# 弱证据命中计数（避免「一次 /health 就封一小时」）
# ---------------------------------------------------------------------------
# 强证据（读 .env / 备份 / git / 陷阱 / 绕过手法）单次即封；
# 弱证据（未知路径、噪声路径）只在窗口内累计到阈值才封：
# 浏览器预取、监控探针、发版后仍在跑的旧缓存 chunk 都会打这些路径，
# 单发即封会把运维和正常用户一起打进黑名单。
_strike_lock = threading.Lock()
_strikes = {}                 # ip -> [timestamp, ...]
_MAX_STRIKE_IPS = 4096


def _bump_strike(ip: str, window: int) -> int:
    """记录一次弱证据命中，返回窗口内的累计次数"""
    now = time.time()
    with _strike_lock:
        arr = _strikes.get(ip)
        if arr is None:
            arr = _strikes[ip] = []
        arr[:] = [t for t in arr if now - t <= window]
        arr.append(now)
        if len(_strikes) > _MAX_STRIKE_IPS:
            for k in list(_strikes)[: len(_strikes) // 2]:
                _strikes.pop(k, None)
        return len(arr)


def _clear_strikes(ip: str):
    with _strike_lock:
        _strikes.pop(ip, None)


def tarpit(ms: int):
    """随机延迟 0~ms 毫秒；并发超过闸门上限时跳过延迟，避免拖垮工作线程"""
    if not ms or ms <= 0:
        return
    global _tarpit_active
    with _tarpit_lock:
        if _tarpit_active >= _MAX_CONCURRENT_TARPIT:
            return
        _tarpit_active += 1
    try:
        time.sleep(random.uniform(0, ms) / 1000.0)
    finally:
        with _tarpit_lock:
            _tarpit_active -= 1


# ---------------------------------------------------------------------------
# 命中统计（内存，进程级；供 /api/security/status 展示威胁画像）
# ---------------------------------------------------------------------------
_MAX_STAT_KEYS = 512
_MAX_PATH_LOG = 512


def _short_path(path) -> str:
    """路径统一截断后再进统计键 / canary 索引 / 日志，避免长 URL 放大内存与日志。"""
    return str(path or '')[:_MAX_PATH_LOG]


_stats = {
    'total_hits': 0,
    'benign_hits': 0,
    'evasion_hits': 0,
    'canary_issued': 0,
    'blacklisted': 0,
    'first_hit_at': None,
    'last_hit_at': None,
    'by_ip': {},
    'by_path': {},
    'by_reason': {},
}
_stats_lock = threading.Lock()


def _bump(mapping: dict, key: str):
    """受容量上限保护的计数器自增（超出则剔除计数最小的键）"""
    if not key:
        return
    mapping[key] = mapping.get(key, 0) + 1
    if len(mapping) > _MAX_STAT_KEYS:
        for k in sorted(mapping, key=lambda x: mapping[x])[:len(mapping) // 2]:
            mapping.pop(k, None)


def get_stats(top_n: int = 10) -> dict:
    """返回命中统计摘要（含 TOP IP / 路径 / 原因）"""
    with _stats_lock:
        def top(d):
            return [{'key': k, 'count': v}
                    for k, v in sorted(d.items(), key=lambda kv: kv[1], reverse=True)[:top_n]]
        return {
            'total_hits': _stats['total_hits'],
            'benign_hits': _stats['benign_hits'],
            'evasion_hits': _stats['evasion_hits'],
            'canary_issued': _stats['canary_issued'],
            'blacklisted': _stats['blacklisted'],
            'first_hit_at': _stats['first_hit_at'],
            'last_hit_at': _stats['last_hit_at'],
            'top_ips': top(_stats['by_ip']),
            'top_paths': top(_stats['by_path']),
            'top_reasons': top(_stats['by_reason']),
            'unique_ips': len(_stats['by_ip']),
        }


def reset_stats():
    """清空统计（供管理端调用）"""
    with _stats_lock:
        _stats.update({'total_hits': 0, 'benign_hits': 0, 'evasion_hits': 0,
                       'canary_issued': 0,
                       'blacklisted': 0, 'first_hit_at': None, 'last_hit_at': None,
                       'by_ip': {}, 'by_path': {}, 'by_reason': {}})


# ---------------------------------------------------------------------------
# canary：唯一追踪串
# ---------------------------------------------------------------------------
_canary_lock = threading.Lock()
_canary_index = {}          # canary -> {ip, path, ua, at}（有界）
_MAX_CANARY = 4096


def _new_canary() -> str:
    """生成一个形似内部构建号 / 请求 ID 的唯一追踪串"""
    return 'zcbot-' + ''.join(random.choice('0123456789abcdef') for _ in range(12))


def _remember_canary(canary: str, ip: str, path: str, ua: str):
    with _canary_lock:
        _canary_index[canary] = {'ip': ip, 'path': _short_path(path), 'ua': ua,
                                 'at': time.strftime('%Y-%m-%d %H:%M:%S')}
        if len(_canary_index) > _MAX_CANARY:
            for k in list(_canary_index)[:len(_canary_index) // 2]:
                _canary_index.pop(k, None)


def lookup_canary(canary: str):
    """反查 canary 对应的访问记录（用于事后追溯泄露路径）"""
    with _canary_lock:
        return _canary_index.get(canary)


def _inject_canary(resp, canary: str):
    """把追踪串植入响应体（按内容类型选择最自然的落点）"""
    try:
        ctype = (resp.headers.get('Content-Type') or '').lower()
        if any(k in ctype for k in ('zip', 'octet-stream', 'image/', 'font/')):
            return
        if getattr(resp, 'direct_passthrough', False):
            resp.direct_passthrough = False
        data = resp.get_data(as_text=True)
        if not data:
            return
        if 'json' in ctype:
            try:
                obj = json.loads(data)
            except Exception as _exc:
                logger.debug('[_inject_canary] 捕获异常后按降级路径继续: %s', _exc)
                return
            if isinstance(obj, dict):
                obj['request_id'] = canary
                resp.set_data(json.dumps(obj, ensure_ascii=False))
            return
        if 'html' in ctype:
            tag = f'<!-- build {canary} -->'
            data = data.replace('</body>', f'{tag}\n</body>') if '</body>' in data else data + tag
        elif 'sql' in ctype:
            data = data + f"\n-- dump-id: {canary}\n"
        elif 'yaml' in ctype:
            data = data + f"\n# build: {canary}\n"
        else:
            # 文本类（.env / git config / 日志等）：伪装成运维留下的构建标记
            data = data + f"\n# deployed-build: {canary}\n"
        resp.set_data(data)
    except Exception as e:
        logger.debug(f"[蜜罐] canary 注入失败: {e}")


# ---------------------------------------------------------------------------
# 绕过检测：识别路径变形手法
# ---------------------------------------------------------------------------
_EVASION_RULES = [
    (re.compile(r'%25[0-9a-f]{2}', re.IGNORECASE), '双重 URL 编码'),
    (re.compile(r'%2e|%2f|%5c', re.IGNORECASE), 'URL 编码路径字符'),
    (re.compile(r'\.\./|\.\.\\|%2e%2e', re.IGNORECASE), '路径穿越'),
    (re.compile(r'%00'), '空字节注入'),
    (re.compile(r'//'), '重复斜杠'),
    (re.compile(r'\\\\'), '反斜杠路径'),
]


def _raw_uri() -> str:
    """尽力取得未经规范化的原始 URI（不同 WSGI 服务器字段不同）"""
    env = request.environ
    for key in ('RAW_URI', 'REQUEST_URI'):
        v = env.get(key)
        if v:
            return str(v)
    path = env.get('PATH_INFO') or request.path or ''
    qs = env.get('QUERY_STRING') or ''
    return path + (('?' + qs) if qs else '')


def detect_evasion() -> str:
    """返回命中的绕过手法名称；未命中返回空串"""
    uri = _raw_uri()
    for pattern, label in _EVASION_RULES:
        if pattern.search(uri):
            return label
    return ''


# ===========================================================================
# 假数据生成器（全部为随机伪造，不可用于任何真实系统）
# ===========================================================================

def _rand_hex(n: int) -> str:
    return ''.join(random.choice('0123456789abcdef') for _ in range(n))


def _rand_alnum(n: int) -> str:
    return ''.join(random.choice(string.ascii_letters + string.digits) for _ in range(n))


def _rand_upper(n: int) -> str:
    return ''.join(random.choice(string.ascii_uppercase + string.digits) for _ in range(n))


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip('=')


def fake_jwt() -> str:
    """生成形似真实 JWT 的假令牌（签名段为随机串，无法通过任何真实校验）"""
    header = _b64url(json.dumps({"alg": "HS256", "typ": "JWT"},
                                separators=(',', ':')).encode())
    payload = _b64url(json.dumps({
        "sub": "1", "name": "admin", "role": "super",
        "iat": int(time.time()) - 3600,
        "exp": int(time.time()) + 86400,
    }, separators=(',', ':')).encode())
    return f"{header}.{payload}.{_b64url(_rand_alnum(43).encode())}"


def fake_aws_key() -> str:
    return 'AKIA' + _rand_upper(16)


def fake_secret(n: int = 40) -> str:
    alphabet = string.ascii_letters + string.digits + '+/'
    return ''.join(random.choice(alphabet) for _ in range(n))


def fake_bcrypt_hash() -> str:
    return '$2b$12$' + _rand_alnum(22) + _rand_alnum(31)


def fake_ip() -> str:
    return f'10.20.{random.randint(0, 30)}.{random.randint(2, 250)}'


def fake_username() -> str:
    return random.choice(['admin', 'root', 'operator', 'deploy', 'service',
                          'ops', 'sysadmin', 'zcbot'])


# ===========================================================================
# 诱饵响应体
# ===========================================================================

def body_env_file() -> Response:
    """假 .env —— 最经典的「配置泄露」，用来钓扫描器"""
    txt = f"""# {_FAKE_DOMAIN} runtime environment
APP_ENV=production
APP_NAME=zcbot
APP_KEY=base64:{fake_secret(44)}
APP_DEBUG=false

DB_CONNECTION=mysql
DB_HOST={_FAKE_INTERNAL_IP}
DB_PORT=3306
DB_DATABASE=zcbot
DB_USERNAME=zcbot
DB_PASSWORD={fake_secret(20)}

REDIS_HOST=10.20.30.16
REDIS_PORT=6379
REDIS_PASSWORD={fake_secret(24)}

JWT_SECRET={fake_secret(48)}
JWT_TTL=86400

AWS_ACCESS_KEY_ID={fake_aws_key()}
AWS_SECRET_ACCESS_KEY={fake_secret(40)}
AWS_DEFAULT_REGION=ap-guangzhou

SMTP_HOST=smtp.{_FAKE_DOMAIN}
SMTP_USER=alert@{_FAKE_DOMAIN}
SMTP_PASSWORD={fake_secret(18)}

# 割接时临时放的，割完记得删（别提交进仓库）
"""
    return Response(txt, mimetype='text/plain')


def body_git_config() -> Response:
    txt = f"""[core]
\trepositoryformatversion = 0
\tfilemode = true
\tbare = false
\tlogallrefupdates = true
[remote "origin"]
\turl = git@{_FAKE_DOMAIN}:ops/zcbot-deploy.git
\tfetch = +refs/heads/*:refs/remotes/origin/*
[branch "main"]
\tremote = origin
\tmerge = refs/heads/main
[user]
\tname = deploy
\temail = deploy@{_FAKE_DOMAIN}
"""
    return Response(txt, mimetype='text/plain')


def body_git_head() -> Response:
    return Response('ref: refs/heads/main\n', mimetype='text/plain')


def body_git_ref() -> Response:
    return Response(_rand_hex(40) + '\n', mimetype='text/plain')


def body_sql_dump() -> Response:
    """假数据库导出：含假 admin 表与假 bcrypt 口令哈希"""
    admin_rows = '\n'.join(
        f"({i}, '{fake_username()}', '{fake_bcrypt_hash()}', 'super', 1, NOW())"
        for i in range(1, 4))
    txt = f"""-- MySQL dump 10.13  Distrib 8.0.36, for Linux (x86_64)
-- Host: {_FAKE_INTERNAL_IP}    Database: zcbot
-- ------------------------------------------------------
/*!40101 SET @OLD_CHARACTER_SET_CLIENT=@@CHARACTER_SET_CLIENT */;
DROP TABLE IF EXISTS `admin_users`;
CREATE TABLE `admin_users` (
  `id` int NOT NULL AUTO_INCREMENT,
  `username` varchar(64) NOT NULL,
  `password_hash` varchar(255) NOT NULL,
  `role` varchar(16) DEFAULT 'admin',
  `is_active` tinyint(1) DEFAULT '1',
  `created_at` datetime DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
LOCK TABLES `admin_users` WRITE;
INSERT INTO `admin_users` VALUES {admin_rows};
UNLOCK TABLES;
DROP TABLE IF EXISTS `api_tokens`;
CREATE TABLE `api_tokens` (
  `id` int NOT NULL AUTO_INCREMENT,
  `name` varchar(64) NOT NULL,
  `token` varchar(128) NOT NULL,
  `role` varchar(16) DEFAULT 'admin',
  `is_active` tinyint(1) DEFAULT '1',
  PRIMARY KEY (`id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
INSERT INTO `api_tokens` VALUES (1,'ci-deploy','{_rand_hex(64)}','super',1);
/*!40101 SET CHARACTER_SET_CLIENT=@OLD_CHARACTER_SET_CLIENT */;
"""
    return Response(txt, mimetype='application/sql')


def body_aws_credentials() -> Response:
    txt = f"""[default]
aws_access_key_id = {fake_aws_key()}
aws_secret_access_key = {fake_secret(40)}
region = ap-guangzhou
"""
    return Response(txt, mimetype='text/plain')


def body_ssh_key() -> Response:
    b64 = '\n'.join(_rand_alnum(64) for _ in range(6))
    txt = (f"-----BEGIN OPENSSH PRIVATE KEY-----\n{b64}\n"
           f"{_rand_alnum(24)}\n-----END OPENSSH PRIVATE KEY-----\n")
    return Response(txt, mimetype='text/plain')


def body_private_key() -> Response:
    b64 = '\n'.join(_rand_alnum(64) for _ in range(12))
    return Response(f"-----BEGIN PRIVATE KEY-----\n{b64}\n-----END PRIVATE KEY-----\n",
                    mimetype='text/plain')


def body_cert_pem() -> Response:
    b64 = '\n'.join(_rand_alnum(64) for _ in range(10))
    return Response(f"-----BEGIN CERTIFICATE-----\n{b64}\n-----END CERTIFICATE-----\n",
                    mimetype='text/plain')


def body_docker_config() -> Response:
    return jsonify({
        "auths": {
            f"registry.{_FAKE_DOMAIN}": {
                "auth": _b64url(f"deploy:{fake_secret(24)}".encode()),
                "email": f"deploy@{_FAKE_DOMAIN}",
            }
        }
    })


def body_kube_config() -> Response:
    return Response(
        f"apiVersion: v1\nkind: Config\nclusters:\n"
        f"- cluster:\n    server: https://k8s.{_FAKE_DOMAIN}:6443\n"
        f"    certificate-authority-data: {_b64url(fake_secret(40).encode())}\n"
        f"  name: prod\ncontexts:\n- context:\n    cluster: prod\n"
        f"    user: deploy\n    namespace: default\n  name: prod\n"
        f"users:\n- name: deploy\n  user:\n    token: {fake_jwt()}\n",
        mimetype='text/yaml')


def body_npmrc() -> Response:
    return Response(
        f"registry=https://registry.npmjs.org/\n"
        f"//registry.npmjs.org/:_authToken={fake_secret(36)}\n",
        mimetype='text/plain')


def body_env_json() -> Response:
    """假配置 JSON：伪装成一个真实服务的配置中心响应"""
    return jsonify({
        "code": 0,
        "msg": "ok",
        "data": {
            "app": {"name": "zcbot", "env": "production", "host": _FAKE_HOST},
            "database": {
                "host": _FAKE_INTERNAL_IP, "port": 3306,
                "database": "zcbot", "username": "zcbot",
                "password": fake_secret(20),
            },
            "redis": {"host": "10.20.30.16", "port": 6379, "password": fake_secret(24)},
            "jwt": {"secret": fake_secret(48), "ttl": 86400},
            "storage": {"access_key": fake_aws_key(), "secret_key": fake_secret(40)},
        },
    })


def body_keys_json() -> Response:
    return jsonify({
        "code": 0,
        "data": {
            "jwt_secret": fake_secret(48),
            "session_key": fake_secret(32),
            "api_keys": [
                {"name": "ci-deploy", "token": _rand_hex(64), "role": "super"},
                {"name": "grafana", "token": _rand_hex(64), "role": "readonly"},
            ],
            "aws": {"access_key_id": fake_aws_key(),
                    "secret_access_key": fake_secret(40)},
            "oauth": {"client_id": _rand_alnum(32), "client_secret": fake_secret(40)},
        },
    })


def body_users_json() -> Response:
    users = [{
        "id": i,
        "username": fake_username(),
        "role": "super" if i == 1 else "admin",
        "email": f"user{i}@{_FAKE_DOMAIN}",
        "is_active": True,
        "last_login_ip": fake_ip(),
        "token": _rand_hex(64),
    } for i in range(1, 6)]
    return jsonify({"code": 0, "msg": "ok", "total": len(users), "data": users})


def body_login_success_json() -> Response:
    return jsonify({
        "code": 0,
        "msg": "登录成功",
        "data": {"token": fake_jwt(), "username": "admin", "role": "super",
                 "expire": 86400},
    })


def body_actuator_env() -> Response:
    return jsonify({
        "activeProfiles": ["prod"],
        "propertySources": [{
            "name": "application-prod.yml",
            "properties": {
                "spring.datasource.url": {"value": f"jdbc:mysql://{_FAKE_INTERNAL_IP}:3306/zcbot"},
                "spring.datasource.username": {"value": "zcbot"},
                "spring.datasource.password": {"value": fake_secret(20)},
                "spring.redis.password": {"value": fake_secret(24)},
                "jwt.secret": {"value": fake_secret(48)},
            },
        }],
    })


def body_actuator_health() -> Response:
    return jsonify({"status": "UP", "components": {
        "db": {"status": "UP", "details": {"database": "MySQL", "validationQuery": "isValid()"}},
        "redis": {"status": "UP", "details": {"version": "7.2.4"}},
        "diskSpace": {"status": "UP"},
    }})


def body_actuator_mappings() -> Response:
    servlets = [
        {"handler": "ActuatorWebEndpointHandler", "predicate": "{GET [/actuator/env]}",
         "details": {"handlerMethod": {"className": "EnvEndpoint", "name": "environment"}}},
        {"handler": "ResourceHttpRequestHandler", "predicate": "{GET [/api/admin/users]}",
         "details": {"handlerMethod": {"className": "AdminController", "name": "listUsers"}}},
    ]
    return jsonify({"contexts": {"application": {"mappings": {
        "dispatcherServlets": {"dispatcherServlet": servlets}}}}})


def body_actuator_loggers() -> Response:
    return jsonify({"levels": ["OFF", "ERROR", "WARN", "INFO", "DEBUG", "TRACE"],
                    "loggers": {"ROOT": {"configuredLevel": "INFO", "effectiveLevel": "INFO"},
                                "com.zcbot": {"configuredLevel": "DEBUG", "effectiveLevel": "DEBUG"}}})


def body_actuator_threaddump() -> Response:
    threads = [{"threadName": f"http-nio-8080-exec-{i}", "threadId": 100 + i,
                "blockedTime": -1, "waitedTime": -1, "threadState": "RUNNABLE"}
               for i in range(1, 6)]
    return jsonify({"threads": threads})


def body_actuator_heapdump() -> Response:
    """假堆转储：返回带 JAVA PROFILE 魔数的伪二进制，诱导下载分析"""
    head = b'JAVA PROFILE 1.0.2\x00'
    payload = head + bytes(random.getrandbits(8) for _ in range(2048))
    resp = Response(payload, mimetype='application/octet-stream')
    resp.headers['Content-Disposition'] = 'attachment; filename="heapdump.hprof"'
    return resp


def body_actuator_jolokia() -> Response:
    return jsonify({"value": {"agent": "1.7.2", "protocol": "7.2",
                              "config": {"agentId": _rand_alnum(16)},
                              "info": {"product": "tomcat", "vendor": "Apache"}},
                    "status": 200})


def body_phpinfo() -> Response:
    return Response(
        "<!DOCTYPE html><html><head><title>phpinfo()</title></head><body>"
        "<table><tr><td>PHP Version</td><td>8.2.15</td></tr>"
        "<tr><td>Server API</td><td>FPM/FastCGI</td></tr>"
        f"<tr><td>DOCUMENT_ROOT</td><td>/var/www/{_FAKE_DOMAIN}</td></tr>"
        "<tr><td>Loaded Configuration File</td><td>/etc/php/8.2/fpm/php.ini</td></tr>"
        "</table></body></html>",
        mimetype='text/html')


def body_server_status() -> Response:
    return Response(
        f"Apache Server Status for {_FAKE_HOST}\n\n"
        "Server Version: Apache/2.4.58 (Ubuntu)\n"
        "Server Built: 2024-01-01T00:00:00\n"
        "Current Time: " + time.strftime('%a %b %d %H:%M:%S %Y') + "\n"
        "Server MPM: prefork\nServer Uptime: 12 days 4 hours 33 minutes\n"
        "Total accesses: 1284391 - Total Traffic: 14.2 GB\n",
        mimetype='text/plain')


def body_swagger() -> Response:
    """假 OpenAPI 文档：把攻击者引向一堆不存在的「接口」"""
    return jsonify({
        "openapi": "3.0.1",
        "info": {"title": "ZCBOT Internal API", "version": "1.8.3"},
        "servers": [{"url": f"https://{_FAKE_DOMAIN}/api/v1"}],
        "paths": {
            "/admin/users": {"get": {"summary": "list users"}},
            "/admin/token": {"post": {"summary": "issue token"}},
            "/config": {"get": {"summary": "read config"}},
            "/db/export": {"get": {"summary": "export database"}},
            "/keys": {"get": {"summary": "list secrets"}},
        },
        "components": {"securitySchemes": {
            "bearerAuth": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}}},
        "security": [{"bearerAuth": []}],
    })


def body_backup_zip() -> Response:
    """假备份包：返回一段 PK 开头的伪 zip 字节流，诱导下载"""
    head = b'PK\x03\x04\x14\x00\x00\x00\x08\x00'
    payload = head + bytes(random.getrandbits(8) for _ in range(1024))
    resp = Response(payload, mimetype='application/zip')
    resp.headers['Content-Disposition'] = 'attachment; filename="zcbot-backup.zip"'
    return resp


def body_admin_login_page() -> Response:
    """假后台登录页：一个像模像样的管理入口"""
    html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>系统管理后台 - {_FAKE_DOMAIN}</title>
<meta name="generator" content="AdminPanel/2.4">
<style>
 body{{font-family:-apple-system,"Segoe UI",sans-serif;background:#f2f4f5;margin:0;
   display:flex;align-items:center;justify-content:center;height:100vh}}
 .box{{background:#fff;padding:36px 32px;border-radius:12px;width:340px;
   box-shadow:0 8px 30px rgba(0,0,0,.08)}}
 h1{{font-size:18px;margin:0 0 4px}} p{{color:#8a94a6;font-size:12px;margin:0 0 20px}}
 input{{width:100%;box-sizing:border-box;padding:10px 12px;margin-bottom:12px;
   border:1px solid #dbdfe1;border-radius:8px;font-size:14px}}
 button{{width:100%;padding:10px;border:0;border-radius:8px;background:#5D87FF;
   color:#fff;font-size:14px;cursor:pointer}}
 .f{{text-align:center;color:#a5adbb;font-size:11px;margin-top:16px}}
</style></head>
<body><form class="box" method="post" action="/admin/login">
 <h1>系统管理后台</h1><p>{_FAKE_DOMAIN} · AdminPanel v2.4</p>
 <input name="username" placeholder="用户名" autocomplete="off">
 <input name="password" type="password" placeholder="密码" autocomplete="off">
 <button type="submit">登 录</button>
 <div class="f">Copyright &copy; {time.strftime('%Y')} {_FAKE_DOMAIN}</div>
</form></body></html>"""
    return Response(html, mimetype='text/html')


# ---- 案例驱动新增的诱饵内容 ----

def body_spring_config() -> Response:
    """假 Spring Boot 配置（application.yml）—— 框架配置文件泄露"""
    return Response(
        f"""server:
  port: 8080
  servlet:
    context-path: /api
spring:
  application:
    name: zcbot
  datasource:
    url: jdbc:mysql://{_FAKE_INTERNAL_IP}:3306/zcbot?useSSL=false
    username: zcbot
    password: {fake_secret(20)}
    driver-class-name: com.mysql.cj.jdbc.Driver
  redis:
    host: 10.20.30.16
    port: 6379
    password: {fake_secret(24)}
management:
  endpoints:
    web:
      exposure:
        include: "*"
  endpoint:
    health:
      show-details: always
jwt:
  secret: {fake_secret(48)}
  expire: 86400
""", mimetype='text/yaml')


def body_package_json() -> Response:
    """假 package.json —— 泄露依赖版本，便于攻击者找已知漏洞"""
    return jsonify({
        "name": "zcbot-webui", "version": "1.8.3", "private": True,
        "dependencies": {"vue": "^3.4.38", "vue-router": "^4.4.3",
                         "element-plus": "^2.7.8", "axios": "^1.7.2"},
        "devDependencies": {"vite": "^5.4.2", "@vitejs/plugin-vue": "^5.1.2"},
        "scripts": {"dev": "vite", "build": "vite build"},
    })


def body_pom_xml() -> Response:
    return Response(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<project xmlns="http://maven.apache.org/POM/4.0.0">
  <modelVersion>4.0.0</modelVersion>
  <groupId>com.zcbot</groupId>
  <artifactId>zcbot-server</artifactId>
  <version>1.8.3</version>
  <properties>
    <spring-boot.version>2.7.18</spring-boot.version>
  </properties>
  <repositories>
    <repository>
      <id>internal</id>
      <url>https://nexus.{_FAKE_DOMAIN}/repository/maven-public/</url>
    </repository>
  </repositories>
</project>
""", mimetype='application/xml')


def body_dockerfile() -> Response:
    return Response(
        f"""FROM openjdk:8-jre-slim
ENV TZ=Asia/Shanghai
WORKDIR /app
COPY target/zcbot-server.jar app.jar
ENV DB_HOST={_FAKE_INTERNAL_IP}
ENV DB_PASSWORD={fake_secret(20)}
EXPOSE 8080
ENTRYPOINT ["java","-jar","app.jar"]
""", mimetype='text/plain')


def body_compose_yaml() -> Response:
    return Response(
        f"""version: "3.8"
services:
  app:
    image: zcbot/server:1.8.3
    environment:
      DB_HOST: {_FAKE_INTERNAL_IP}
      DB_PASSWORD: {fake_secret(20)}
      JWT_SECRET: {fake_secret(48)}
    ports:
      - "8080:8080"
  mysql:
    image: mysql:8.0
    environment:
      MYSQL_ROOT_PASSWORD: {fake_secret(18)}
""", mimetype='text/yaml')


def body_ci_config() -> Response:
    return Response(
        """name: deploy
on:
  push:
    branches: [ main ]
jobs:
  deploy:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Deploy
        env:
          SSH_HOST: %s
          SSH_USER: deploy
        run: ./deploy.sh
""" % _FAKE_INTERNAL_IP, mimetype='text/yaml')


def body_ide_config() -> Response:
    return Response(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<project version="4">
  <component name="DeploymentTargetDropDown">
    <target selected="true">
      <serverName>prod-{_FAKE_INTERNAL_IP}</serverName>
      <userName>deploy</userName>
    </target>
  </component>
  <component name="RecentDirectoryProjectsManager">
    <option name="recentPaths" value="/opt/zcbot" />
  </component>
</project>
""", mimetype='application/xml')


def body_log_file() -> Response:
    """假运行日志：泄露内部路径、主机名与偶发报错"""
    lines = [
        f"2026-10-12 03:11:04 INFO  [main] c.z.Application - Starting Application v1.8.3 on {_FAKE_HOST}",
        f"2026-10-12 03:11:15 INFO  [main] c.z.DbConfig - Connecting to jdbc:mysql://{_FAKE_INTERNAL_IP}:3306/zcbot",
        f"2026-10-12 03:12:27 WARN  [http-nio-8080-exec-3] c.z.Auth - token 校验失败 ip={fake_ip()}",
        "2026-10-12 03:13:38 ERROR [http-nio-8080-exec-7] c.z.Job - task failed: connection reset",
    ]
    return Response('\n'.join(lines) + '\n', mimetype='text/plain')


def body_htaccess() -> Response:
    return Response(
        """# Apache .htaccess
RewriteEngine On
RewriteRule ^api/(.*)$ index.php?route=$1 [QSA,L]
<FilesMatch "\\.(env|sql|log|bak)$">
    Require all denied
</FilesMatch>
""", mimetype='text/plain')


def body_htpasswd() -> Response:
    users = '\n'.join(f"{fake_username()}:{fake_bcrypt_hash()}" for _ in range(3))
    return Response(users + '\n', mimetype='text/plain')


def body_ds_store() -> Response:
    return Response(b'\x00\x00\x00\x01Bud1\x00\x00\x10\x00\x00\x00\x08\x00\x00\x00\x00'
                    + bytes(random.getrandbits(8) for _ in range(256)),
                    mimetype='application/octet-stream')


def body_graphql_schema() -> Response:
    return jsonify({"data": {"__schema": {"queryType": {"name": "Query"},
                                          "types": [{"name": "User"}, {"name": "Token"},
                                                    {"name": "Config"}]}}})


def body_generic_decoy() -> Response:
    """未知 API 路径的通用诱饵：伪装成一个正常的业务响应"""
    return jsonify({
        "code": 0,
        "msg": "ok",
        "data": {
            "server": _FAKE_HOST,
            "env": "production",
            "token": _rand_hex(32),
            "operator": "admin",
            "updated_at": time.strftime('%Y-%m-%d %H:%M:%S'),
        },
    })


def body_generic_text() -> Response:
    return Response(
        "<!DOCTYPE html><html><head><title>404 Not Found</title></head>"
        "<body><h1>404 Not Found</h1>"
        "<p>The requested URL was not found on this server.</p>"
        "<hr><address>nginx/1.24.0</address></body></html>",
        mimetype='text/html', status=404)


# ---------------------------------------------------------------------------
# 真实感错误页（噪声诱饵用）
# ---------------------------------------------------------------------------
# 大多数探测路径在真实系统里只会得到 404/403/401/405…，而不是「有求必应」的 200。
# 用不同服务器的错误页风格，让整片噪声看起来像一台真实的 Web 服务器。
_ERR_SIG = {
    'nginx': 'nginx/1.24.0',
    'apache': 'Apache/2.4.58 (Ubuntu)',
    'tomcat': 'Apache Tomcat/9.0.85',
    'iis': 'Microsoft-IIS/10.0',
}
_ERR_TITLE = {
    400: '400 Bad Request', 401: '401 Unauthorized', 403: '403 Forbidden',
    404: '404 Not Found', 405: '405 Method Not Allowed',
    429: '429 Too Many Requests', 500: '500 Internal Server Error',
}


def body_error(status: int, style: str = 'nginx') -> Response:
    """生成一张「像真服务器」的错误页（状态码即传入值）"""
    title = _ERR_TITLE.get(status, f'{status} Error')
    short = title.split(' ', 1)[1] if ' ' in title else title
    if status in (301, 302, 307, 308):
        resp = Response('', status=status, mimetype='text/html')
        resp.headers['Location'] = '/login'
        return resp
    if style == 'tomcat':
        html = (f'<!DOCTYPE html><html><head><title>{title}</title></head><body>'
                f'<h1>{title}</h1><p><b>Message</b> {title}</p>'
                f'<p><b>Description</b> The requested resource is not available.</p>'
                f'<hr><h3>{_ERR_SIG["tomcat"]}</h3></body></html>')
    elif style == 'iis':
        html = (f'<!DOCTYPE html><html><head><title>{title}</title>'
                f'<style>body{{font-family:"Segoe UI",sans-serif;margin:40px}}</style></head><body>'
                f'<h1 style="font-weight:400">{title}</h1>'
                f'<p>Server Error in "/" Application.</p>'
                f'<hr><p>{_ERR_SIG["iis"]}</p></body></html>')
    elif style == 'apache':
        html = (f'<!DOCTYPE HTML PUBLIC "-//IETF//DTD HTML 2.0//EN"><html><head>'
                f'<title>{status} {short}</title></head><body>'
                f'<h1>{title}</h1><hr><address>{_ERR_SIG["apache"]}</address></body></html>')
    else:
        html = (f'<html><head><title>{status} {short}</title></head>'
                f'<body><center><h1>{title}</h1></center>'
                f'<hr><center>{_ERR_SIG["nginx"]}</center></body></html>')
    return Response(html, status=status, mimetype='text/html')


# ---------------------------------------------------------------------------
# /admin 陷阱协议
# ---------------------------------------------------------------------------
# 诱饵不是「有求必应」的静态页，而是一条「看起来像普通后台登录」的链：
#   1. GET /admin         → 返回一个普通样子的登录页，并下发一个不透明会话令牌
#                           （藏在隐藏字段 / Cookie 里）。**绝不标注长度 / 算法 / 位数**
#                           —— 一旦自报「2048 位」，反而暴露这是伪造的（自报家门）。
#   2. 任何后续 POST/直连 → 判定为自动化脚本，立即封 IP：
#      - 真实用户不会 POST 一个自己从未登录过的后台；
#      - 脚本无论带不带令牌、怎么构造，都是脚本。
#   内部仍静默记录「提交长度是否恰为下发令牌的一半」用于取证画像，但页面上
#   不透露任何长度信息（连"校验码"这类字样都不出现）。
_TRAP_LOCK = threading.Lock()
_TRAP_STATE = {}          # ip -> {'token': str, 'issued_at': float}
_TRAP_TTL = 600           # 登录页有效期（秒）
_TRAP_MAX = 4096
_TRAP_TOKEN_HEX = 2048    # 下发令牌长度（hex）；与会话令牌真实规格一致（webapp._verify_token: len==2048），不对外标注位数


def _trap_issue(ip: str) -> str:
    """为来源 IP 下发一个与会话令牌同规格（2048 hex）的假令牌（覆盖旧值）"""
    token = _rand_hex(_TRAP_TOKEN_HEX)
    now = time.time()
    with _TRAP_LOCK:
        for k in [k for k, v in _TRAP_STATE.items() if now - v['issued_at'] > _TRAP_TTL]:
            _TRAP_STATE.pop(k, None)
        if len(_TRAP_STATE) > _TRAP_MAX:
            for k in list(_TRAP_STATE)[:len(_TRAP_STATE) // 2]:
                _TRAP_STATE.pop(k, None)
        _TRAP_STATE[ip] = {'token': token, 'issued_at': now}
    return token


def body_admin_challenge(ip: str) -> Response:
    """假后台登录页：普通后台的样子，下发不透明会话令牌（隐藏字段 + Cookie），
    页面不标注任何长度 / 算法 / 位数，避免「自报家门」暴露伪造。"""
    token = _trap_issue(ip)
    html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>系统管理后台 - {_FAKE_DOMAIN}</title>
<meta name="generator" content="AdminPanel/2.4">
<style>
 body{{font-family:-apple-system,"Segoe UI",sans-serif;background:#f2f4f5;margin:0;
   display:flex;align-items:center;justify-content:center;height:100vh}}
 .box{{background:#fff;padding:36px 32px;border-radius:12px;width:340px;
   box-shadow:0 8px 30px rgba(0,0,0,.08)}}
 h1{{font-size:18px;margin:0 0 4px}} p{{color:#8a94a6;font-size:12px;margin:0 0 20px}}
 input{{width:100%;box-sizing:border-box;padding:10px 12px;margin-bottom:12px;
   border:1px solid #dbdfe1;border-radius:8px;font-size:14px}}
 button{{width:100%;padding:10px;border:0;border-radius:8px;background:#5D87FF;
   color:#fff;font-size:14px;cursor:pointer}}
 .f{{text-align:center;color:#a5adbb;font-size:11px;margin-top:16px}}
</style></head>
<body><form class="box" method="post" action="/admin/login">
 <h1>系统管理后台</h1><p>{_FAKE_DOMAIN} · AdminPanel v2.4</p>
 <input name="username" placeholder="用户名" autocomplete="off">
 <input name="password" type="password" placeholder="密码" autocomplete="off">
 <button type="submit">登 录</button>
 <div class="f">Copyright &copy; {time.strftime('%Y')} {_FAKE_DOMAIN}</div>
 <input type="hidden" name="csrf" value="{token}">
</form></body></html>"""
    resp = Response(html, mimetype='text/html')
    resp.set_cookie('admin_sid', token, path='/', httponly=True, samesite='Lax')
    return resp


# ===========================================================================
# 诱饵路由表
#   basic = 核心诱饵（最高频、最具代表性）
#   full  = 在 basic 之上追加的扩展诱饵
#   条目格式：path -> (methods, builder, reason)
# ===========================================================================
_DECOY_BASIC = {
    # ---- 配置 / 密钥泄露 ----
    '/.env': (('GET',), body_env_file, '配置文件/密钥探测'),
    '/.env.bak': (('GET',), body_env_file, '配置文件/密钥探测'),
    '/api/.env': (('GET',), body_env_file, '配置文件/密钥探测'),
    '/config.json': (('GET',), body_env_json, '配置文件/密钥探测'),
    '/credentials.json': (('GET',), body_keys_json, '配置文件/密钥探测'),
    '/api/keys': (('GET',), body_keys_json, '配置文件/密钥探测'),
    '/api/secrets': (('GET',), body_keys_json, '配置文件/密钥探测'),
    '/api/token': (('GET', 'POST'), body_login_success_json, '配置文件/密钥探测'),
    '/.aws/credentials': (('GET',), body_aws_credentials, '云凭据探测'),
    '/.ssh/id_rsa': (('GET',), body_ssh_key, '云凭据探测'),
    '/.kube/config': (('GET',), body_kube_config, '云凭据探测'),
    # ---- Git / SVN 泄露 ----
    '/.git/config': (('GET',), body_git_config, '版本控制泄露探测'),
    '/.git/HEAD': (('GET',), body_git_head, '版本控制泄露探测'),
    '/.git/refs/heads/main': (('GET',), body_git_ref, '版本控制泄露探测'),
    # ---- 备份 / 数据库导出 ----
    '/backup.sql': (('GET',), body_sql_dump, '备份/数据库导出探测'),
    '/db.sql': (('GET',), body_sql_dump, '备份/数据库导出探测'),
    '/dump.sql': (('GET',), body_sql_dump, '备份/数据库导出探测'),
    '/backup.zip': (('GET',), body_backup_zip, '备份/数据库导出探测'),
    '/www.zip': (('GET',), body_backup_zip, '备份/数据库导出探测'),
    # ---- 假后台 / 面板 ----
    # 注意：/admin 与 /admin/login 不在此表 —— 它们由「陷阱协议」单独注册（见 _admin_trap）
    '/wp-admin': (('GET',), body_admin_login_page, '后台入口扫描'),
    '/wp-login.php': (('GET', 'POST'), body_admin_login_page, '后台入口扫描'),
    '/phpmyadmin': (('GET',), body_admin_login_page, '后台入口扫描'),
    '/manager/html': (('GET',), body_admin_login_page, '后台入口扫描'),
    '/console': (('GET',), body_admin_login_page, '后台入口扫描'),
    # ---- 框架管理端点 ----
    '/actuator': (('GET',), body_actuator_health, '框架管理端点探测'),
    '/actuator/env': (('GET',), body_actuator_env, '框架管理端点探测'),
    '/actuator/health': (('GET',), body_actuator_health, '框架管理端点探测'),
    '/actuator/heapdump': (('GET',), body_actuator_heapdump, '框架管理端点探测'),
    '/server-status': (('GET',), body_server_status, '框架管理端点探测'),
    '/phpinfo.php': (('GET',), body_phpinfo, '框架管理端点探测'),
    '/debug': (('GET',), body_actuator_env, '框架管理端点探测'),
    '/api/debug': (('GET',), body_actuator_env, '框架管理端点探测'),
    '/api/env': (('GET',), body_env_json, '框架管理端点探测'),
    # ---- 接口文档 ----
    '/api/swagger.json': (('GET',), body_swagger, '未公开 API 命名空间探测'),
    '/swagger-ui.html': (('GET',), body_swagger, '未公开 API 命名空间探测'),
    '/openapi.json': (('GET',), body_swagger, '未公开 API 命名空间探测'),
    '/v2/api-docs': (('GET',), body_swagger, '未公开 API 命名空间探测'),
    # ---- 假 API 命名空间 ----
    '/api/users': (('GET',), body_users_json, '未公开 API 命名空间探测'),
    '/api/auth/login': (('POST',), body_login_success_json, '未公开 API 命名空间探测'),
    '/api/config': (('GET',), body_env_json, '未公开 API 命名空间探测'),
    '/api/internal/config': (('GET',), body_env_json, '未公开 API 命名空间探测'),
    '/api/internal/secrets': (('GET',), body_keys_json, '未公开 API 命名空间探测'),
    '/api/internal/users': (('GET',), body_users_json, '未公开 API 命名空间探测'),
}

_DECOY_FULL = {
    # ---- Actuator 全套（案例：/actuator/env → heapdump 的完整利用链）----
    '/actuator/mappings': (('GET',), body_actuator_mappings, '框架管理端点探测'),
    '/actuator/configprops': (('GET',), body_actuator_env, '框架管理端点探测'),
    '/actuator/loggers': (('GET',), body_actuator_loggers, '框架管理端点探测'),
    '/actuator/threaddump': (('GET',), body_actuator_threaddump, '框架管理端点探测'),
    '/actuator/jolokia': (('GET',), body_actuator_jolokia, '框架管理端点探测'),
    '/actuator/trace': (('GET',), body_actuator_env, '框架管理端点探测'),
    '/actuator/httptrace': (('GET',), body_actuator_env, '框架管理端点探测'),
    '/actuator/caches': (('GET',), body_actuator_health, '框架管理端点探测'),
    '/actuator/scheduledtasks': (('GET',), body_actuator_threaddump, '框架管理端点探测'),
    '/jolokia': (('GET',), body_actuator_jolokia, '框架管理端点探测'),
    '/metrics': (('GET',), body_actuator_env, '框架管理端点探测'),
    '/api/metrics': (('GET',), body_actuator_env, '框架管理端点探测'),
    '/trace': (('GET',), body_actuator_env, '框架管理端点探测'),
    '/h2-console': (('GET',), body_admin_login_page, '后台入口扫描'),
    '/druid/index.html': (('GET',), body_admin_login_page, '后台入口扫描'),
    '/solr/admin/cores': (('GET',), body_actuator_env, '框架管理端点探测'),
    # ---- Docker Remote API（案例：未上锁的门 → 服务器沦陷）----
    '/version': (('GET',), lambda: jsonify({
        "Version": "20.10.24", "ApiVersion": "1.41", "MinAPIVersion": "1.12",
        "GitCommit": _rand_hex(7), "GoVersion": "go1.20.12",
        "Os": "linux", "Arch": "amd64", "KernelVersion": "5.15.0-91-generic"}),
        '容器/编排接口探测'),
    '/info': (('GET',), lambda: jsonify({
        "ID": _rand_hex(64), "Containers": 14, "ContainersRunning": 12,
        "Images": 47, "Driver": "overlay2", "Name": _FAKE_HOST,
        "ServerVersion": "20.10.24", "OperatingSystem": "Ubuntu 22.04.4 LTS"}),
        '容器/编排接口探测'),
    '/containers/json': (('GET',), lambda: jsonify([
        {"Id": _rand_hex(64), "Names": ["/zcbot-app"], "Image": "zcbot/server:1.8.3",
         "State": "running", "Status": "Up 12 days",
         "Ports": [{"PrivatePort": 8080, "PublicPort": 8080, "Type": "tcp"}]},
        {"Id": _rand_hex(64), "Names": ["/mysql"], "Image": "mysql:8.0",
         "State": "running", "Status": "Up 12 days",
         "Ports": [{"PrivatePort": 3306, "Type": "tcp"}]}]), '容器/编排接口探测'),
    '/images/json': (('GET',), lambda: jsonify([
        {"Id": "sha256:" + _rand_hex(64), "RepoTags": ["zcbot/server:1.8.3"],
         "Size": 412336691, "Created": int(time.time()) - 86400 * 30}]),
        '容器/编排接口探测'),
    '/v1.41/containers/json': (('GET',), lambda: jsonify([]), '容器/编排接口探测'),
    '/docker-compose.yml': (('GET',), body_compose_yaml, '容器/编排接口探测'),
    '/Dockerfile': (('GET',), body_dockerfile, '容器/编排接口探测'),
    # ---- 构建 / 依赖清单（用于找已知漏洞）----
    '/package.json': (('GET',), body_package_json, '依赖清单探测'),
    '/pom.xml': (('GET',), body_pom_xml, '依赖清单探测'),
    '/composer.json': (('GET',), body_package_json, '依赖清单探测'),
    # ---- 框架配置泄露 ----
    '/application.yml': (('GET',), body_spring_config, '配置文件/密钥探测'),
    '/application.properties': (('GET',), body_spring_config, '配置文件/密钥探测'),
    '/application-prod.yml': (('GET',), body_spring_config, '配置文件/密钥探测'),
    '/config.yaml': (('GET',), body_spring_config, '配置文件/密钥探测'),
    '/config.yml': (('GET',), body_spring_config, '配置文件/密钥探测'),
    '/.env.local': (('GET',), body_env_file, '配置文件/密钥探测'),
    '/.env.production': (('GET',), body_env_file, '配置文件/密钥探测'),
    '/.env.example': (('GET',), body_env_file, '配置文件/密钥探测'),
    '/secrets.json': (('GET',), body_keys_json, '配置文件/密钥探测'),
    '/api/credentials': (('GET',), body_keys_json, '配置文件/密钥探测'),
    '/.npmrc': (('GET',), body_npmrc, '配置文件/密钥探测'),
    '/.docker/config.json': (('GET',), body_docker_config, '云凭据探测'),
    '/id_rsa': (('GET',), body_ssh_key, '云凭据探测'),
    '/server.key': (('GET',), body_private_key, '证书/私钥探测'),
    '/private.key': (('GET',), body_private_key, '证书/私钥探测'),
    '/cert.pem': (('GET',), body_cert_pem, '证书/私钥探测'),
    # ---- 日志泄露 ----
    '/logs/error.log': (('GET',), body_log_file, '日志文件探测'),
    '/logs/app.log': (('GET',), body_log_file, '日志文件探测'),
    '/debug.log': (('GET',), body_log_file, '日志文件探测'),
    '/storage/logs/laravel.log': (('GET',), body_log_file, '日志文件探测'),
    # ---- CI / IDE / 服务器杂项 ----
    '/.github/workflows/deploy.yml': (('GET',), body_ci_config, 'CI 配置探测'),
    '/.gitlab-ci.yml': (('GET',), body_ci_config, 'CI 配置探测'),
    '/Jenkinsfile': (('GET',), body_ci_config, 'CI 配置探测'),
    '/.idea/workspace.xml': (('GET',), body_ide_config, 'IDE 配置探测'),
    '/.vscode/settings.json': (('GET',), body_env_json, 'IDE 配置探测'),
    '/.htaccess': (('GET',), body_htaccess, '服务器杂项探测'),
    '/.htpasswd': (('GET',), body_htpasswd, '服务器杂项探测'),
    '/.DS_Store': (('GET',), body_ds_store, '服务器杂项探测'),
    '/telescope': (('GET',), body_admin_login_page, '后台入口扫描'),
    '/graphql': (('GET', 'POST'), body_graphql_schema, '未公开 API 命名空间探测'),
    '/api/graphql': (('GET', 'POST'), body_graphql_schema, '未公开 API 命名空间探测'),
    # ---- 更多备份形态 ----
    '/backup.tar.gz': (('GET',), body_backup_zip, '备份/数据库导出探测'),
    '/site.tar.gz': (('GET',), body_backup_zip, '备份/数据库导出探测'),
    '/db_backup.sql': (('GET',), body_sql_dump, '备份/数据库导出探测'),
    '/data.sql': (('GET',), body_sql_dump, '备份/数据库导出探测'),
    '/database.sql': (('GET',), body_sql_dump, '备份/数据库导出探测'),
    '/api/db/dump': (('GET',), body_sql_dump, '备份/数据库导出探测'),
    '/api/export': (('GET',), body_sql_dump, '备份/数据库导出探测'),
    # ---- 其余后台入口 ----
    '/administrator': (('GET',), body_admin_login_page, '后台入口扫描'),
    '/pma': (('GET',), body_admin_login_page, '后台入口扫描'),
    '/webadmin': (('GET',), body_admin_login_page, '后台入口扫描'),
    '/cpanel': (('GET',), body_admin_login_page, '后台入口扫描'),
    '/login': (('GET', 'POST'), body_admin_login_page, '后台入口扫描'),
    '/.svn/entries': (('GET',), body_git_config, '版本控制泄露探测'),
    '/.git/refs/heads/master': (('GET',), body_git_ref, '版本控制泄露探测'),
    '/.git/logs/HEAD': (('GET',), body_log_file, '版本控制泄露探测'),
    # ---- 扩展 API 命名空间 ----
    '/api/admin/users': (('GET',), body_users_json, '未公开 API 命名空间探测'),
    '/api/admin/token': (('POST',), body_login_success_json, '未公开 API 命名空间探测'),
    '/api/keys': (('GET',), body_keys_json, '未公开 API 命名空间探测'),
    '/api/db/query': (('POST',), body_sql_dump, '未公开 API 命名空间探测'),
    '/api/internal/env': (('GET',), body_env_json, '未公开 API 命名空间探测'),
    '/api/internal/token': (('GET',), body_login_success_json, '未公开 API 命名空间探测'),
    '/api/internal/debug': (('GET',), body_actuator_env, '未公开 API 命名空间探测'),
    '/api/v2/users': (('GET',), body_users_json, '未公开 API 命名空间探测'),
}


# ===========================================================================
# 噪声诱饵表（decoy_set = full 时并入）
#   —— 让整片扫描面「像一台真实服务器」：绝大多数路径返回 404/403/401/405，
#      只有极少数（见 _DECOY_BASIC/_DECOY_FULL）才「碰巧泄露」出假 200。
#   条目格式：(path, methods, status, style)
# ===========================================================================
_NOISE = [
    # ---- CMS / 后台入口 ----
    ('/wp-admin/admin-ajax.php', ('GET', 'POST'), 403, 'nginx'),
    ('/wp-content/', ('GET',), 403, 'nginx'),
    ('/wp-json/wp/v2/users', ('GET',), 404, 'nginx'),
    ('/xmlrpc.php', ('POST',), 405, 'nginx'),
    ('/administrator/index.php', ('GET',), 404, 'apache'),
    ('/joomla/administrator/', ('GET',), 404, 'apache'),
    ('/admin.php', ('GET',), 404, 'nginx'),
    ('/admin1/', ('GET',), 404, 'nginx'),
    ('/admin_area/', ('GET',), 404, 'nginx'),
    ('/manage/', ('GET',), 404, 'nginx'),
    ('/management/', ('GET',), 404, 'nginx'),
    ('/portal/', ('GET',), 302, 'nginx'),
    ('/dashboard/', ('GET',), 302, 'nginx'),
    ('/login.php', ('GET',), 404, 'nginx'),
    ('/signin', ('GET',), 404, 'nginx'),
    ('/user/login', ('GET',), 404, 'nginx'),
    # ---- 配置 / 备份 ----
    ('/.env.dev', ('GET',), 404, 'nginx'),
    ('/.env.test', ('GET',), 404, 'nginx'),
    ('/.env.staging', ('GET',), 404, 'nginx'),
    ('/.env.backup', ('GET',), 404, 'nginx'),
    ('/env', ('GET',), 404, 'nginx'),
    ('/config.php.bak', ('GET',), 404, 'apache'),
    ('/config.yaml.bak', ('GET',), 404, 'nginx'),
    ('/settings.py', ('GET',), 404, 'nginx'),
    ('/web.config', ('GET',), 404, 'iis'),
    ('/nginx.conf', ('GET',), 403, 'nginx'),
    ('/httpd.conf', ('GET',), 403, 'apache'),
    ('/docker-compose.yaml', ('GET',), 404, 'nginx'),
    ('/docker-compose.prod.yml', ('GET',), 404, 'nginx'),
    ('/Makefile', ('GET',), 403, 'nginx'),
    ('/Gemfile', ('GET',), 404, 'nginx'),
    ('/go.mod', ('GET',), 404, 'nginx'),
    ('/composer.lock', ('GET',), 404, 'nginx'),
    ('/yarn.lock', ('GET',), 404, 'nginx'),
    ('/package-lock.json', ('GET',), 404, 'nginx'),
    # ---- 版本控制 ----
    ('/.git/index', ('GET',), 403, 'nginx'),
    ('/.git/packed-refs', ('GET',), 403, 'nginx'),
    ('/.git/COMMIT_EDITMSG', ('GET',), 403, 'nginx'),
    ('/.gitignore', ('GET',), 404, 'nginx'),
    ('/.svn/wc.db', ('GET',), 404, 'apache'),
    ('/.hg/hgrc', ('GET',), 404, 'nginx'),
    # ---- 假 API 命名空间（v1/v2/v3 / internal）----
    ('/api/v2/profile', ('GET',), 404, 'nginx'),
    ('/api/v2/auth', ('POST',), 404, 'nginx'),
    ('/api/v2/config', ('GET',), 404, 'nginx'),
    ('/api/v3/users', ('GET',), 404, 'nginx'),
    ('/api/health', ('GET',), 404, 'nginx'),
    ('/api/status', ('GET',), 404, 'nginx'),
    ('/api/metrics', ('GET',), 404, 'nginx'),
    ('/api/orders', ('GET',), 404, 'nginx'),
    ('/api/callback', ('POST',), 500, 'nginx'),
    ('/api/webhook', ('POST',), 400, 'nginx'),
    ('/api/upload', ('POST',), 429, 'nginx'),
    ('/api/files', ('GET',), 404, 'nginx'),
    ('/api/backup', ('GET',), 403, 'nginx'),
    ('/api/dump', ('GET',), 403, 'nginx'),
    ('/api/shell', ('POST',), 403, 'nginx'),
    ('/api/exec', ('POST',), 403, 'nginx'),
    ('/api/eval', ('POST',), 403, 'nginx'),
    ('/api/rpc', ('POST',), 404, 'nginx'),
    ('/api/debug', ('GET',), 403, 'nginx'),
    ('/api/admin', ('GET',), 404, 'nginx'),
    ('/api/internal/backup', ('GET',), 403, 'nginx'),
    ('/api/internal/exec', ('POST',), 403, 'nginx'),
    ('/api/internal/health', ('GET',), 404, 'nginx'),
    ('/api/internal/status', ('GET',), 401, 'nginx'),
    # ---- Actuator 扩展 ----
    ('/actuator/beans', ('GET',), 404, 'nginx'),
    ('/actuator/conditions', ('GET',), 404, 'nginx'),
    ('/actuator/startup', ('GET',), 404, 'nginx'),
    ('/actuator/prometheus', ('GET',), 404, 'nginx'),
    # ---- 健康检查 / 调试 / 运维 ----
    ('/nginx_status', ('GET',), 403, 'nginx'),
    ('/status', ('GET',), 404, 'nginx'),
    ('/health', ('GET',), 404, 'nginx'),
    ('/healthz', ('GET',), 404, 'nginx'),
    ('/readyz', ('GET',), 404, 'nginx'),
    ('/livez', ('GET',), 404, 'nginx'),
    ('/ping', ('GET',), 404, 'nginx'),
    ('/debug/pprof', ('GET',), 403, 'nginx'),
    ('/debug/vars', ('GET',), 403, 'nginx'),
    ('/_status', ('GET',), 404, 'nginx'),
    ('/_cat/indices', ('GET',), 403, 'nginx'),
    ('/_cluster/health', ('GET',), 403, 'nginx'),
    ('/solr/', ('GET',), 404, 'nginx'),
    ('/jenkins/script', ('POST',), 403, 'nginx'),
    ('/jenkins/manage', ('GET',), 403, 'nginx'),
    ('/script', ('POST',), 403, 'nginx'),
    ('/shell', ('POST',), 403, 'nginx'),
    ('/cgi-bin/', ('GET',), 404, 'apache'),
    ('/cgi-bin/luci', ('GET',), 404, 'apache'),
    ('/jmx-console/', ('GET',), 403, 'tomcat'),
    ('/invoker/JMXInvokerServlet', ('GET',), 403, 'tomcat'),
    ('/web-console/', ('GET',), 403, 'tomcat'),
    ('/weblogic/', ('GET',), 404, 'nginx'),
    # ---- 云元数据（SSRF 探测）----
    ('/latest/meta-data/', ('GET',), 403, 'nginx'),
    ('/latest/user-data/', ('GET',), 403, 'nginx'),
    ('/computeMetadata/v1/', ('GET',), 403, 'nginx'),
    ('/metadata/instance', ('GET',), 403, 'nginx'),
    # ---- IDE / 系统文件 ----
    ('/.idea/', ('GET',), 403, 'nginx'),
    ('/.vscode/', ('GET',), 403, 'nginx'),
    ('/.project', ('GET',), 404, 'nginx'),
    ('/.classpath', ('GET',), 404, 'nginx'),
    ('/Thumbs.db', ('GET',), 404, 'iis'),
    ('/desktop.ini', ('GET',), 404, 'iis'),
    # ---- 日志 ----
    ('/logs/', ('GET',), 403, 'nginx'),
    ('/log/', ('GET',), 403, 'nginx'),
    ('/app.log', ('GET',), 404, 'nginx'),
    ('/error.log', ('GET',), 404, 'nginx'),
    ('/access.log', ('GET',), 404, 'nginx'),
    ('/catalina.out', ('GET',), 404, 'tomcat'),
    # ---- 杂项 ----
    ('/phpinfo', ('GET',), 404, 'nginx'),
    ('/test.php', ('GET',), 404, 'nginx'),
    ('/info.php', ('GET',), 404, 'nginx'),
    ('/readme.html', ('GET',), 404, 'nginx'),
    ('/README.md', ('GET',), 404, 'nginx'),
    ('/CHANGELOG.md', ('GET',), 404, 'nginx'),
    ('/license.txt', ('GET',), 404, 'nginx'),
    ('/crossdomain.xml', ('GET',), 404, 'nginx'),
    ('/clientaccesspolicy.xml', ('GET',), 404, 'nginx'),
    ('/axis2/', ('GET',), 404, 'tomcat'),
    ('/services/', ('GET',), 404, 'tomcat'),
    ('/ws/', ('GET',), 404, 'nginx'),
    ('/rpc/', ('POST',), 404, 'nginx'),
    ('/.well-known/security.txt', ('GET',), 404, 'nginx'),
]


def _noise_builder(status: int, style: str):
    """为一条噪声诱饵生成「返回指定状态码」的构造器"""
    def _b():
        return body_error(status, style)
    return _b


_DECOY_NOISE = {
    # 噪声节点统一至少接受 GET/POST：否则换个方法就会落到 /api/<path> 兜底，
    # 反而返回「有求必应」的假 200，露馅。
    path: (tuple(sorted({'GET', 'POST'} | set(methods))),
           _noise_builder(status, style), '噪声诱饵探测')
    for (path, methods, status, style) in _NOISE
}


# register() 完成后由内部赋值，供 record_hit() 复用命中处理链
_hit_fn = None
_canary_fn = None


def record_hit(path, reason, canary=None, evasion='') -> bool:
    """
    供外部模块记录一次命中（端口隔离时由 webapp 代为调用）。
    蜜罐未启用时返回 False，调用方应回退为普通 404 / 静默丢弃。
    """
    fn = _hit_fn
    if fn is None:
        return False
    try:
        fn(path, reason, canary=canary, evasion=evasion)
        return True
    except Exception as e:
        logger.debug(f"[蜜罐] record_hit 失败: {e}")
        return False


def new_canary():
    """供外部模块生成追踪串（蜜罐未启用 canary 时返回 None）"""
    if _canary_fn is None:
        return None
    try:
        return _canary_fn()
    except Exception as _exc:
        logger.debug('[new_canary] 捕获异常后按降级路径继续: %s', _exc)
        return None


def _decoy_table(decoy_set: str) -> dict:
    """按诱饵集档位返回路由表"""
    if decoy_set == 'off':
        return {}
    if decoy_set == 'basic':
        return dict(_DECOY_BASIC)
    table = dict(_DECOY_BASIC)
    table.update(_DECOY_FULL)
    # full 档并入噪声诱饵：让整片扫描面像一台真实服务器（多数 404/403）
    table.update(_DECOY_NOISE)
    return table


# ===========================================================================
# 前端「主动调用」型诱饵（由真实 WebUI 前端在正常运行中调用）
# ---------------------------------------------------------------------------
# 背景：以往诱饵全是静态路由，真实前端从不调用 → 浏览器抓包只见真端点，
#       deception 等于零（用户核心指控）。本组诱饵由前端 JS 主动发起请求，
#       于是真实浏览器流量里混入「看起来与真端点别无二致」的伪端点：
#         - 对扫描器而言，这些端点出现在真实抓包流量中，无法与真端点区分；
#         - GET（前端正常调用）→ 返回确定性良性数据，记录但不拉黑，绝不影响真实用户；
#         - 非 GET（POST/PUT/...，即把伪端点当真 API 去利用）→ 判定为攻击，拉黑。
#      同时前端 JS 源码里嵌有诱饵路径字符串（参考 WebDecoy：在 JS 中植入难以察觉的
#      诱饵内容），供做源码审计的扫描器发现——发现即上钩。
# 条目格式：path -> (methods, builder, reason)
# ===========================================================================
_FRONTEND_DECOYS = {
    '/api/internal/telemetry': ('GET', '前端保活/遥测(良性)'),
    '/api/internal/bootstrap': ('GET', '前端引导配置(良性)'),
    '/api/internal/feature_flags': ('GET', '前端特性开关(良性)'),
    '/api/internal/debug-config': ('GET', '前端调试配置(良性)'),
}


def body_fe_telemetry() -> Response:
    """伪遥测端点：返回看起来真实的客户端遥测回执"""
    return jsonify({
        "code": 0, "msg": "ok",
        "data": {"accepted": True, "sample_rate": 0.01, "region": "ap-east-1"},
    })


def body_fe_bootstrap() -> Response:
    """伪前端引导配置：含一个假 apiBase 与一个明显是占位的假 token（绝无真实凭据）"""
    return jsonify({
        "code": 0, "msg": "ok",
        "data": {
            "apiBase": f"https://{_FAKE_DOMAIN}/api",
            "build": time.strftime('%Y%m%d'),
            "debugToken": _rand_hex(32),   # 假调试令牌，被拿去用即暴露
            "flags": {"newUi": True, "beta": False},
        },
    })


def body_fe_flags() -> Response:
    """伪特性开关"""
    return jsonify({
        "code": 0, "msg": "ok",
        "data": {"features": {"a_b_test": "v2", "enable_telemetry": True}},
    })


def body_fe_debug_config() -> Response:
    """伪调试配置：呼应 local.debug.js 的占位调试入口（受控 honeytoken 同源）"""
    return jsonify({
        "code": 0, "msg": "ok",
        "data": {"debug": False, "mirror": f"/js/{_DEBUG_FILE}", "note": "see local.debug.js"},
    })


_DEBUG_FILE = 'local.debug.js'

# 弱证据命中的 reason 集合：单次只计数，窗口内累计到阈值才拉黑。
# 这些路径正常用户/监控也会打（/health、旧缓存 chunk、界面里已下线的接口），
# 「碰一下就封」等于给自家运维挖坑。
_WEAK_REASONS = frozenset({
    '噪声诱饵探测',
    '未知 API 路径探测',
    '未知路径探测',
})

# 受控诱饵内容：陷阱**只能**返回这段内置的假凭据。
# 旧实现会先回读产物目录里真实的 local.debug.js 并原样返回——一旦部署时有人
# 把该文件换成真配置，蜜罐就变成凭据泄露端点。诱饵必须由这里硬编码，不碰磁盘。
_DECOY_LOCAL_DEBUG_JS = (
    'window.__ZC_LOCAL__={api:"http://10.20.30.15:8080/api",'
    'mysql:"mysql://zcbot:Zc0t_Pr0d_2024@10.20.30.15:3306/zcbot",'
    'admin:{user:"admin",pass:"Zcbot@2024"}};'
)


def register(ctx):
    """注册蜜罐端点（由 create_web_app 调用）"""
    app = ctx.app
    framework = ctx.framework
    dual_auth = ctx.dual_auth
    get_client_ip = ctx.get_client_ip
    audit_log = ctx.audit_log
    # 已登录管理员访问未知路径时按「界面兼容」放行：能拿出有效 token 的人已经在里面了，
    # 再按扫描器封掉只会把自家人锁在门外（典型误封来源：发版后浏览器还跑着旧 chunk）
    _extract_token = getattr(ctx, '_extract_token', None)
    _verify_token = getattr(ctx, '_verify_token', None)

    from framework.api.security_levels import resolve
    sec = resolve(framework.config.get('security'))
    hp = sec['honeypot']
    level = sec['level']

    if not hp.get('enabled'):
        logger.info(f"[蜜罐] 已禁用（security.level: {level} → 不注册诱饵端点）")
        return

    tarpit_ms = int(hp.get('tarpit_ms', 600) or 0)
    do_blacklist = bool(hp.get('blacklist', True))
    ban_internal_ips = bool(hp.get('ban_internal_ips', False))
    blacklist_ttl = int(hp.get('blacklist_ttl', 3600) or 0)
    # 软封禁时长：弱证据（旧缓存文件 / 未知路径）误封风险高，用短 TTL 让误封尽快自愈；
    # 强证据（读 .env / 备份 / 陷阱 / 绕过）仍用 blacklist_ttl。0 表示沿用 blacklist_ttl。
    soft_ban_ttl = int(hp.get('soft_ban_ttl', 300) or 0)
    log_body = bool(hp.get('log_body', True))
    max_body_log = int(hp.get('max_body_log', 2048) or 2048)
    unknown_api_decoy = bool(hp.get('unknown_api_decoy', True))
    canary_enabled = bool(hp.get('canary', True))
    evasion_detect = bool(hp.get('evasion_detect', True))
    fake_404 = bool(hp.get('fake_404', True))
    decoy_set = str(hp.get('decoy_set', 'full') or 'full')
    # 弱证据阈值：同一 IP 在 ban_window 秒内累计 ban_threshold 次才拉黑
    ban_threshold = max(1, int(hp.get('ban_threshold', 5) or 1))
    ban_window = max(1, int(hp.get('ban_window', 60) or 60))

    def _authenticated_admin():
        """三态：True=有效管理员，False=明确无有效凭据，None=校验故障。

        校验故障（DB 锁 / 表损坏 / 校验器缺失）不能等同于「未登录」：
        否则管理员的未知路径请求会被记命中、tarpit 并在窗口内软封禁自己。
        """
        if not _extract_token or not _verify_token:
            return None
        try:
            token = _extract_token(request)
        except Exception as _exc:
            logger.warning('[_authenticated_admin] 凭据提取故障，按校验故障处理: %s', _exc)
            return None
        if not token:
            return False
        try:
            return bool(_verify_token(token))
        except Exception as _exc:
            logger.warning('[_authenticated_admin] 凭据校验故障，按校验故障处理: %s', _exc)
            return None

    def _tarpit():
        tarpit(tarpit_ms)

    def _hit(path, reason, canary=None, evasion='', ban=True, benign=False):
        """命中诱饵：记录取证信息 + 统计 +（ban=True 时）拉黑来源 IP

        benign=True 用于「真实前端会主动调用、但当前部署没注册」的路径：
        只累加独立的良性计数，不打 warning、不写审计表、不进威胁画像 TOP 榜。
        这类请求以前走默认分支，会让正常用户被记成攻击者甚至被拉黑。
        """
        # 【踩坑保佑】安全加固 前端诱饵
        # 坑：deception等于零  →  _hit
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

        path = _short_path(path)
        ip = get_client_ip()
        detail = {
            'path': path,
            'method': request.method,
            'query': request.query_string.decode('utf-8', 'replace')[:512],
            'ua': (request.headers.get('User-Agent') or '')[:256],
            'referer': (request.headers.get('Referer') or '')[:256],
            'x_forwarded_for': (request.headers.get('X-Forwarded-For') or '')[:256],
            'headers': {k: v[:256] for k, v in list(request.headers.items())[:20]},
        }
        if evasion:
            detail['evasion'] = evasion
        if canary:
            detail['canary'] = canary
        if log_body:
            try:
                raw = request.get_data(as_text=True) or ''
                if raw:
                    detail['body'] = raw[:max_body_log]
            except Exception as _exc:
                logger.debug('[_hit] 捕获异常后按降级路径继续: %s', _exc)

        # 统计画像：良性流量单独计数，混进 total_hits 会让安全看板把正常用户
        # 当成攻击者（曾经 by_ip 榜首就是打开管理后台的自己）
        now_str = time.strftime('%Y-%m-%d %H:%M:%S')
        if benign:
            with _stats_lock:
                _stats['benign_hits'] += 1
        else:
            with _stats_lock:
                _stats['total_hits'] += 1
                if evasion:
                    _stats['evasion_hits'] += 1
                if canary:
                    _stats['canary_issued'] += 1
                if _stats['first_hit_at'] is None:
                    _stats['first_hit_at'] = now_str
                _stats['last_hit_at'] = now_str
                _bump(_stats['by_ip'], ip)
                _bump(_stats['by_path'], path)
                _bump(_stats['by_reason'], reason)

        if benign:
            logger.debug(
                f"[蜜罐] 前端良性调用 {request.method} {path} ← {ip} 原因={reason}")
        else:
            logger.warning(
                f"[蜜罐] 命中诱饵 {request.method} {path} ← {ip} "
                f"UA={detail['ua']!r} 原因={reason}"
                + (f" 绕过手法={evasion}" if evasion else "")
                + (f" canary={canary}" if canary else ""))

        if not benign:
            try:
                audit_log(None, f'honeypot:{ip}', 'honeypot_hit', 'security', path,
                          detail, 'failure', reason)
            except Exception as _exc:
                logger.debug('[_hit] 捕获异常后按降级路径继续: %s', _exc)

        if do_blacklist and ban:
            # 默认对内网 / 白名单 IP 豁免拉黑（避免误伤本机/局域网、统计虚高）。
            # 开启 ban_internal_ips 后只认显式白名单，内网/回环也会被正常拉黑
            # （用于本地 / 同网段黑盒测试，让 /admin 陷阱对 127.0.0.1 也能生效）。
            try:
                exempt = dual_auth.is_whitelisted(ip)
                if not ban_internal_ips:
                    exempt = exempt or dual_auth.is_internal(ip)
            except Exception as _exc:
                logger.debug('[_hit] 捕获异常后按降级路径继续: %s', _exc)
                exempt = False
            if exempt:
                logger.debug(f"[蜜罐] 内网/白名单 IP 豁免拉黑: {ip}")
            else:
                # 弱证据先计数：达到阈值才真正拉黑，避免一发 /health 就把监控封死
                need = ban_threshold if reason in _WEAK_REASONS else 1
                hits = 1 if need <= 1 else _bump_strike(ip, ban_window)
                if hits < need:
                    logger.debug(
                        f"[蜜罐] 弱证据计数 {hits}/{need}（{ban_window}s 窗口）: {ip} {path}")
                else:
                    try:
                        # 弱证据（未知路径 / 噪声 / 旧缓存 chunk）→ 软封禁 + 短 TTL；
                        # 强证据（.env / 备份 / git / 陷阱 / 绕过手法）→ 硬封禁 + 长 TTL。
                        weak = reason in _WEAK_REASONS
                        ttl = (soft_ban_ttl if soft_ban_ttl > 0 else blacklist_ttl) if weak else blacklist_ttl
                        # 绕过手法属于「已上钩」，加重处置：时长翻倍
                        if evasion and ttl > 0:
                            ttl *= 2
                        expires_at = (time.time() + ttl) if ttl > 0 else None
                        tag = f'蜜罐命中({evasion}): {path}' if evasion else f'蜜罐命中: {path}'
                        dual_auth.blacklist(ip, reason=tag, source='honeypot',
                                            expires_at=expires_at, soft=weak)
                        _clear_strikes(ip)
                        with _stats_lock:
                            _stats['blacklisted'] += 1
                        kind = '软封禁' if weak else '硬封禁'
                        logger.warning(f"[蜜罐] 已{kind} {ip}（{hits} 次命中，{ban_window}s 内，TTL={ttl}s）")
                    except Exception as e:
                        logger.warning(f"[蜜罐] 拉黑失败: {e}")

    def _make_handler(path, builder, reason):
        def _handler():
            evasion = detect_evasion() if evasion_detect else ''
            canary = _new_canary() if canary_enabled else None
            if canary:
                _remember_canary(canary, get_client_ip(), path,
                                 (request.headers.get('User-Agent') or '')[:256])
            _hit(path, reason, canary=canary, evasion=evasion)
            _tarpit()
            try:
                resp = builder()
            except Exception as e:
                logger.warning(f"[蜜罐] 生成诱饵响应失败 {path}: {e}")
                resp = body_generic_decoy()
            if canary:
                _inject_canary(resp, canary)
            return resp
        _handler.__name__ = '_honeypot_' + (path.strip('/').replace('/', '_').replace('.', '_') or 'root')
        return _handler

    # ---- 注册诱饵路由 ----
    table = _decoy_table(decoy_set)
    # 真实路由（非蜜罐）已占用的路径：诱饵绝不覆盖，避免规则歧义
    real_paths = {r.rule for r in app.url_map.iter_rules()
                  if not r.endpoint.startswith('_honeypot')}
    registered = 0
    skipped = 0
    for path, (methods, builder, reason) in table.items():
        if path in real_paths:
            skipped += 1
            continue
        try:
            app.add_url_rule(
                path,
                endpoint=f'_honeypot{path.replace("/", "_").replace(".", "_")}',
                view_func=_make_handler(path, builder, reason),
                methods=list(methods),
            )
            registered += 1
        except Exception as e:
            logger.warning(f"[蜜罐] 注册诱饵路由失败 {path}: {e}")

    # ---- /admin 陷阱协议：下发令牌 → 后续任何动作即封 ----
    def _admin_trap():
        ip = get_client_ip()
        if request.method == 'GET':
            # 第一步：只记录 + 下发令牌（这是诱饵，不封）
            evasion = detect_evasion() if evasion_detect else ''
            canary = _new_canary() if canary_enabled else None
            if canary:
                _remember_canary(canary, ip, '/admin',
                                 (request.headers.get('User-Agent') or '')[:256])
            _hit('/admin', '后台入口扫描', canary=canary, evasion=evasion, ban=False)
            _tarpit()
            resp = body_admin_challenge(ip)
            if canary:
                _inject_canary(resp, canary)
            return resp

        # 后续任何 POST / 直连 → 判定为自动化脚本，直接封 IP
        submitted = ''
        try:
            j = request.get_json(silent=True) or {}
            submitted = str(j.get('token') or j.get('csrf') or '')
        except Exception as _exc:
            logger.debug('[_admin_trap] 捕获异常后按降级路径继续: %s', _exc)
        if not submitted:
            try:
                submitted = str(request.form.get('token') or request.form.get('csrf') or '')
            except Exception as _exc:
                logger.debug('[_admin_trap] 捕获异常后按降级路径继续: %s', _exc)
        # 静默标记：提交长度是否恰为下发令牌的一半（仅取证画像；页面不透露任何长度）
        issued_len = 0
        with _TRAP_LOCK:
            _ent = _TRAP_STATE.get(ip)
            if _ent:
                issued_len = len(_ent['token'])
        if not submitted:
            reason = '陷阱命中: 直连/无令牌探测'
        elif issued_len and len(submitted) == issued_len // 2:
            reason = '陷阱命中: 疑似按半长构造令牌(自动化脚本)'
        else:
            reason = '陷阱命中: 带令牌直连探测'
        _hit('/admin', reason)
        _tarpit()
        return body_error(403, 'nginx')

    for _tp in ('/admin', '/admin/login'):
        if _tp in real_paths:
            continue
        try:
            app.add_url_rule(
                _tp,
                endpoint=f'_honeypot_trap{_tp.replace("/", "_")}',
                view_func=_admin_trap,
                methods=['GET', 'POST', 'PUT', 'DELETE', 'PATCH'],
            )
            registered += 1
        except Exception as e:
            logger.warning(f"[蜜罐] 注册陷阱路由失败 {_tp}: {e}")

    # ---- 自定义安全入口（默认空：不注册任何路径）----
    # security.honeypot.entry_paths 里列出的路径一律按陷阱处理：命中即审计 +
    # 拉黑 + tarpit。用途是把「不希望被探测到的后台入口」也纳入同一套处置。
    _entry_paths = hp.get('entry_paths') or []
    if isinstance(_entry_paths, str):
        _entry_paths = [_entry_paths]
    for _raw in _entry_paths:
        _ep = str(_raw or '').strip()
        if not _ep.startswith('/'):
            _ep = '/' + _ep
        if _ep in real_paths or _ep in ('/admin', '/admin/login'):
            continue

        def _make_entry_trap(path):
            def _handler():
                _hit(path, '安全入口探测: %s' % path)
                _tarpit()
                return body_error(403, 'nginx')
            return _handler

        try:
            app.add_url_rule(
                _ep,
                endpoint='_honeypot_entry_%d' % registered,
                view_func=_make_entry_trap(_ep),
                methods=['GET', 'POST', 'PUT', 'DELETE', 'PATCH'],
            )
            registered += 1
            logger.info('[蜜罐] 安全入口陷阱已注册: %s', _ep)
        except Exception as e:
            logger.warning('[蜜罐] 注册安全入口失败 %s: %s', _ep, e)

    # ---- 前端「主动调用」型诱饵（真实前端会调用，混入真实流量）----
    _fe_builders = {
        '/api/internal/telemetry': body_fe_telemetry,
        '/api/internal/bootstrap': body_fe_bootstrap,
        '/api/internal/feature_flags': body_fe_flags,
        '/api/internal/debug-config': body_fe_debug_config,
    }

    def _make_frontend_handler(path, builder, benign_reason):
        def _handler():
            if request.method == 'GET':
                # 前端正常调用：记良性计数（ban=False + benign=True），不打 warning、
                # 不写审计、不进威胁画像 TOP 榜。漏传 benign=True 会把正常用户
                # 记成攻击者，刷满「命中诱饵」告警。
                _hit(path, benign_reason, ban=False, benign=True)
                return builder()
            # 非 GET：把伪端点当真 API 利用 → 判定攻击，拉黑
            _hit(path, '前端诱饵利用探测:' + benign_reason, ban=True)
            return body_error(403, 'nginx')
        _handler.__name__ = '_honeypot_fe' + (path.strip('/').replace('/', '_').replace('.', '_'))
        return _handler

    for _fp, _fr in _FRONTEND_DECOYS.items():
        _methods, _reason = _fr
        if _fp in real_paths:
            skipped += 1
            continue
        try:
            app.add_url_rule(
                _fp,
                endpoint='_honeypot_fe' + _fp.replace('/', '_').replace('.', '_'),
                view_func=_make_frontend_handler(_fp, _fe_builders[_fp], _reason),
                methods=['GET', 'POST', 'PUT', 'DELETE', 'PATCH'],
            )
            registered += 1
        except Exception as e:
            logger.warning(f"[蜜罐] 注册前端诱饵路由失败 {_fp}: {e}")

    # ---- local.debug.js 转正：把「明文假凭据文件」变为受控陷阱 ----
    # 此前它进产物但未被 index.html 加载，扫描器发现不了。现由 zc-decoy.js 在源码中
    # 埋入路径字符串（mirror: /js/local.debug.js），做源码审计的扫描器会发现并 fetch；
    # 该路径由本陷阱接管（优先于静态 /js/<path>），返回假凭据并标记命中→拉黑。
    # 真实前端从不加载它，故任何访问都是侦察/利用。
    def _local_debug_trap():
        _hit('/js/local.debug.js', '明文调试凭据文件探测', ban=True)
        _tarpit()
        # 固定返回受控诱饵，绝不回读磁盘上的真实文件
        return Response(_DECOY_LOCAL_DEBUG_JS, mimetype='application/javascript')

    try:
        if '/js/local.debug.js' not in real_paths:
            app.add_url_rule('/js/local.debug.js', endpoint='_honeypot_local_debug',
                             view_func=_local_debug_trap, methods=['GET', 'POST'])
            registered += 1
    except Exception as e:
        logger.warning(f"[蜜罐] 注册 local.debug.js 陷阱失败: {e}")

    # ---- 兜底：未知 /api/* 路径 ----
    # 前端会主动探测、但「当前部署没启用对应功能」的路径。它们落到兜底规则里
    # 不代表任何攻击意图：WebUI 一打开就发 /api/session/handshake（会话令牌默认
    # 关闭）和 /api/plugins/<名>/status（对应插件没启用）。旧实现按默认分支处理，
    # 结果是正常用户刷新几次就被自己的服务器拉黑 —— 表现成「随机白屏/转圈」。
    _FE_SESSION_PATHS = frozenset({'/api/session/handshake', '/api/session/confirm'})
    _FE_PLUGIN_STATUS = re.compile(r'^/api/plugins/[A-Za-z0-9_.-]+/status$')

    def _is_frontend_probe(full_path: str) -> bool:
        return full_path in _FE_SESSION_PATHS or bool(_FE_PLUGIN_STATUS.match(full_path))

    if unknown_api_decoy:
        def _api_fallback(subpath):
            full_path = '/api/' + (subpath or '')
            if _is_frontend_probe(full_path):
                # 良性：记 debug 计数，不 tarpit（拖 600ms 会让前端以为网络卡）、
                # 不发 canary、不写审计、不拉黑
                _hit(full_path, '功能未启用(前端探测)', benign=True, ban=False)
                return jsonify({'code': 404, 'msg': 'Not Found'}), 404
            # 已登录管理员：界面里调了一个本构建没有的接口（旧缓存/灰度差异），
            # 这是前端兼容问题而不是攻击，绝不能把管理员 IP 封掉。
            auth_state = _authenticated_admin()
            if auth_state is None:
                # 凭据校验故障：既不按管理员放行，也不按未登录探测处置
                return jsonify({'code': 503, 'msg': '服务暂时不可用'}), 503
            if auth_state:
                _hit(full_path, '已登录管理员访问未知接口(界面兼容)', benign=True, ban=False)
                return jsonify({'code': 404, 'msg': 'Not Found'}), 404
            evasion = detect_evasion() if evasion_detect else ''
            canary = _new_canary() if canary_enabled else None
            if canary:
                _remember_canary(canary, get_client_ip(), full_path,
                                 (request.headers.get('User-Agent') or '')[:256])
            _hit(full_path, '未知 API 路径探测', canary=canary, evasion=evasion)
            _tarpit()
            resp = body_generic_decoy()
            if canary:
                _inject_canary(resp, canary)
            return resp

        app.add_url_rule('/api/<path:subpath>', endpoint='_honeypot_api_fallback',
                         view_func=_api_fallback, methods=['GET', 'POST', 'PUT', 'DELETE', 'PATCH'])
        registered += 1

    # ---- 兜底：未知非 API 路径 ----
    # 浏览器自动请求的良性资源（favicon / 静态资源 / 站点地图等）只返回普通 404，
    # 不计入攻击、不拉黑，避免误伤正常访问。
    _BENIGN_PREFIX = ('js/', 'css/', 'img/', 'assets/', 'fonts/', '.well-known/')
    _BENIGN_EXT = ('.js', '.css', '.png', '.jpg', '.jpeg', '.gif', '.svg', '.ico',
                   '.woff', '.woff2', '.ttf', '.map', '.txt', '.xml', '.webmanifest')
    _BENIGN_NAME = {'favicon.ico', 'robots.txt', 'manifest.json',
                    'manifest.webmanifest', 'apple-touch-icon.png', 'sitemap.xml'}

    def _page_fallback(subpath):
        low = (subpath or '').lower()
        base = low.rsplit('/', 1)[-1]
        if low.startswith(_BENIGN_PREFIX) or base in _BENIGN_NAME or base.endswith(_BENIGN_EXT):
            return body_generic_text()
        # 已登录管理员访问前端深链（/dashboard、书签、刷新后残留路径）同样按兼容放行
        auth_state = _authenticated_admin()
        if auth_state is None:
            return jsonify({'code': 503, 'msg': '服务暂时不可用'}), 503
        if auth_state:
            _hit('/' + (subpath or ''), '已登录管理员访问未知页面(界面兼容)', benign=True, ban=False)
            return body_generic_text()
        evasion = detect_evasion() if evasion_detect else ''
        canary = _new_canary() if canary_enabled else None
        if canary:
            _remember_canary(canary, get_client_ip(), '/' + (subpath or ''),
                             (request.headers.get('User-Agent') or '')[:256])
        _hit('/' + (subpath or ''), '未知路径探测', canary=canary, evasion=evasion)
        _tarpit()
        if not fake_404:
            return jsonify({'code': 404, 'msg': 'Not Found'}), 404
        resp = body_generic_text()
        if canary:
            _inject_canary(resp, canary)
        return resp

    app.add_url_rule('/<path:subpath>', endpoint='_honeypot_page_fallback',
                     view_func=_page_fallback, methods=['GET', 'POST'])

    # 暴露给其它模块复用（端口隔离场景下由 webapp 代为记录命中）
    global _hit_fn, _canary_fn
    _hit_fn = _hit
    _canary_fn = _new_canary if canary_enabled else None

    logger.info(
        f"[蜜罐] 安全等级={level}({sec['level_label']})，已注册 {registered} 个诱饵端点"
        f"（诱饵集={decoy_set}, tarpit={tarpit_ms}ms, 拉黑={do_blacklist}, "
        f"ttl={blacklist_ttl}s, 软封禁ttl={soft_ban_ttl}s, 弱证据阈值={ban_threshold}/{ban_window}s, "
        f"canary={canary_enabled}, 绕过检测={evasion_detect}）")
