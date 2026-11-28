"""
认证接口：登录 / 登出 / 当前用户 / 改密 + 双请求防破解认证 + 安全黑名单
"""
import functools
import hashlib
import logging
import secrets
import threading
import time

import bcrypt
from flask import jsonify, request

from framework.api import emergency_admin

logger = logging.getLogger('zcbot')

# 初始化种子默认管理员（admin / admin123）的 bcrypt 哈希。
# 用于识别「仍在使用默认密码」的账号，WebUI 据此给出修改建议（建议，不强制）。
# 注意：若 sql/init.sql 的默认管理员种子哈希变更，此处必须同步更新，否则识别失效。
DEFAULT_ADMIN_PASSWORD_HASH = b'$2b$12$YsniVDvsFqQU0ENEUQNVhuVqpbr/e03SBWLSEcaUFkmeQzOaMujpq'

# 同一管理员的登录写库串行化；按到达顺序识别「已被后一次登录覆盖」的旧响应。
_LOGIN_STATE_LOCK = threading.Lock()
_LOGIN_STATE_CHANGED = threading.Condition(_LOGIN_STATE_LOCK)
_LOGIN_ACCOUNT_LOCKS = {}   # 用户名 -> 写库锁
_LOGIN_SEQUENCES = {}       # 用户名 -> 最近到达序号
_LOGIN_INFLIGHT = {}        # 用户名 -> 在途请求序号集合
_LOGIN_CANDIDATES = {}      # 用户名 -> {已通过密码校验的序号: 时间}
_LOGIN_LAST_SEEN = {}       # 用户名 -> 最近到达时间（monotonic）
_LOGIN_CONFLICT_WINDOW = 2  # 秒：候选序号保留时间，覆盖「稍晚到达先返回」的情形
_MAX_LOGIN_KEYS = 512       # 登录状态表的全局条目上限
_LOGIN_KEY_TTL = 600        # 秒：无活动的登录状态过期时间
_MAX_LOGIN_KEY_LEN = 128


def _login_state_key(username: str) -> str:
    """超长用户名保留前缀 + 摘要：状态键定长，且不把不同账号折叠成同一个键。"""
    if len(username) <= _MAX_LOGIN_KEY_LEN:
        return username
    digest = hashlib.sha256(username.encode('utf-8', 'replace')).hexdigest()[:16]
    return username[:_MAX_LOGIN_KEY_LEN - 17] + ':' + digest


def _drop_login_key_locked(key):
    """丢弃一个已无在途请求 / 候选的登录状态键（调用方持有 _LOGIN_STATE_LOCK）。"""
    for mapping in (_LOGIN_SEQUENCES, _LOGIN_ACCOUNT_LOCKS,
                    _LOGIN_INFLIGHT, _LOGIN_CANDIDATES, _LOGIN_LAST_SEEN):
        mapping.pop(key, None)


def _prune_login_keys_locked(now, limit=None):
    """按空闲时间 + 全局上限裁剪登录状态，防止任意 username 撑爆字典。"""
    for key, seen in list(_LOGIN_LAST_SEEN.items()):
        if (now - seen > _LOGIN_KEY_TTL and not _LOGIN_INFLIGHT.get(key)
                and not _LOGIN_CANDIDATES.get(key)):
            _drop_login_key_locked(key)
    cap = _MAX_LOGIN_KEYS if limit is None else limit
    excess = len(_LOGIN_LAST_SEEN) - cap
    if excess > 0:
        ordered = sorted(_LOGIN_LAST_SEEN, key=_LOGIN_LAST_SEEN.get)
        for key in ordered[:excess]:
            if not _LOGIN_INFLIGHT.get(key) and not _LOGIN_CANDIDATES.get(key):
                _drop_login_key_locked(key)


def _track_login_attempt(fn):
    """按用户名登记到达序号，并在请求结束时清理在途标记。"""
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        username = str((request.get_json(silent=True) or {}).get('username') or '').strip()
        key = _login_state_key(username)
        with _LOGIN_STATE_LOCK:
            now = time.monotonic()
            _prune_login_keys_locked(now, _MAX_LOGIN_KEYS - 1)
            _LOGIN_LAST_SEEN[key] = now
            seq = _LOGIN_SEQUENCES.get(key, 0) + 1
            _LOGIN_SEQUENCES[key] = seq
            _LOGIN_ACCOUNT_LOCKS.setdefault(key, threading.Lock())
            _LOGIN_INFLIGHT.setdefault(key, set()).add(seq)
        try:
            return fn(*args, _login_key=key, _login_seq=seq, **kwargs)
        finally:
            with _LOGIN_STATE_CHANGED:
                inflight = _LOGIN_INFLIGHT.get(key)
                if inflight is not None:
                    inflight.discard(seq)
                    if not inflight:
                        _LOGIN_INFLIGHT.pop(key, None)
                    if not inflight and not _LOGIN_CANDIDATES.get(key):
                        _LOGIN_CANDIDATES.pop(key, None)
                _LOGIN_STATE_CHANGED.notify_all()
    return wrapped


def _is_default_password(stored_hash):
    """当前账号密码是否仍为初始化默认密码（admin123）。

    比对的是哈希而非明文，避免任何明文落库/落日志；不依赖新增表字段，
    新老部署（只要还在用 admin123）都能识别。
    """
    if not stored_hash:
        return False
    if isinstance(stored_hash, str):
        stored_hash = stored_hash.encode('utf-8')
    return stored_hash == DEFAULT_ADMIN_PASSWORD_HASH


def register(ctx):
    app = ctx.app
    db = ctx.db
    framework = ctx.framework
    dual_auth = ctx.dual_auth
    web_cfg = ctx.web_cfg
    require_auth = ctx.require_auth
    require_super = ctx.require_super
    get_client_ip = ctx.get_client_ip
    audit_log = ctx.audit_log
    _sync_token_cookie = ctx._sync_token_cookie
    # 会话令牌哈希函数由 webapp 统一注入，保证「登录写入」与「校验读取」算法一致
    _hash_token = ctx._hash_token
    _login_rate_gate = ctx._login_rate_gate
    _clear_login_failures = ctx._clear_login_failures

    # 文件管理员兜底：DB 侧任何认证失败（查询异常 / 无此账号 / 禁用 / 密码错）
    # 之后才尝试；命中且密码正确才签发自包含 token，全程不查库。
    def _try_file_admin(client_ip, username, password):
        if (emergency_admin.is_emergency_user(username)
                and emergency_admin.verify_password(username, password)):
            return _emergency_login(client_ip, username)
        return None

    # 应急登录：不查库，签发自包含 token，审计写独立日志（审计表此刻可能也不可用）
    def _emergency_login(client_ip, username):
        _clear_login_failures(client_ip)
        # 登录成功即解除弱证据带来的软封禁，让用户能自救；硬封禁不受影响
        dual_auth.clear_soft_blacklist(client_ip)
        timeout = (web_cfg.get('token_timeout') or
                   web_cfg.get('session_timeout', 86400))
        token = emergency_admin.issue_token(username, role='super', ttl=timeout)
        emergency_admin.write_audit('login', {'username': username}, ip=client_ip)
        resp = jsonify({
            'code': 0,
            'msg': '登录成功（应急管理员）',
            'data': {
                'token': token,
                'username': username,
                'role': 'super',
                'default_password': False,
                'emergency': True,
            }
        })
        _sync_token_cookie(resp, token)
        return resp

    # ---- 认证接口 ----

    @app.route('/api/login', methods=['POST'])
    @_track_login_attempt
    def login(_login_key='', _login_seq=0):
        """管理员登录"""
        client_ip = get_client_ip()

        # 登录限速：检查与记账原子完成，通过即占用一个失败额度（审计 R10-P1）。
        if not _login_rate_gate(client_ip):
            return jsonify({'code': 429, 'msg': '尝试过于频繁，请 10 分钟后再试'}), 429

        data = request.get_json(silent=True) or {}
        username = data.get('username', '').strip()
        password = data.get('password', '')

        if not username or not password:
            return jsonify({'code': 400, 'msg': '用户名和密码不能为空'}), 400

        # 先查库；查询异常时记下标志，不直接 500 —— 让应急入口有机会接管。
        db_query_failed = False
        try:
            row = db.query_one(
                "SELECT id, username, password_hash, role, is_active FROM admin_users WHERE username = %s",
                (username,)
            )
        except Exception as e:
            logger.error(f"登录查询失败: {e}")
            row = None
            db_query_failed = True

        # DB 查询异常或账号不存在：先给文件管理员一次机会，再按原口径失败。
        if row is None:
            fallback = _try_file_admin(client_ip, username, password)
            if fallback is not None:
                return fallback
            if db_query_failed:
                return jsonify({'code': 500, 'msg': '服务器内部错误'}), 500
            audit_log(None, username, 'login', result='failure', error_message='用户不存在')
            return jsonify({'code': 401, 'msg': '用户名或密码错误'}), 401

        if not row['is_active']:
            # 与「用户不存在/密码错误」返回一致文案，防止用户名枚举
            fallback = _try_file_admin(client_ip, username, password)
            if fallback is not None:
                return fallback
            audit_log(row['id'], username, 'login', result='failure', error_message='账号已禁用')
            return jsonify({'code': 401, 'msg': '用户名或密码错误'}), 401

        # 验证密码
        try:
            stored_hash = row['password_hash']
            if isinstance(stored_hash, str):
                stored_hash = stored_hash.encode('utf-8')
            password_bytes = password.encode('utf-8') if isinstance(password, str) else password
            if not bcrypt.checkpw(password_bytes, stored_hash):
                fallback = _try_file_admin(client_ip, username, password)
                if fallback is not None:
                    return fallback
                audit_log(row['id'], username, 'login', result='failure', error_message='密码错误')
                return jsonify({'code': 401, 'msg': '用户名或密码错误'}), 401
        except Exception as e:
            logger.error(f"密码验证异常: {e}")
            fallback = _try_file_admin(client_ip, username, password)
            if fallback is not None:
                return fallback
            return jsonify({'code': 500, 'msg': '密码验证失败'}), 500

        # 登录成功，清除失败计数并解除弱证据软封禁（能登录即证明是真人，不必继续拦）
        _clear_login_failures(client_ip)
        dual_auth.clear_soft_blacklist(client_ip)

        # 先登记候选（此时还没拿账号写库锁）。若登记放在锁内，后到的请求会先
        # 阻塞在锁上，先到者等待时看不到它，两个请求会先后返回成功、前者 token
        # 被覆盖失效。密码校验已通过才登记，密码错误的请求不会挤掉正常登录。
        with _LOGIN_STATE_CHANGED:
            candidates = _LOGIN_CANDIDATES.setdefault(_login_key, {})
            now = time.monotonic()
            for s, t in list(candidates.items()):
                if now - t > _LOGIN_CONFLICT_WINDOW:
                    candidates.pop(s, None)
            candidates[_login_seq] = now
            later = any(s > _login_seq for s in candidates)
            # 更晚到达的请求还在密码校验中时短暂等它登记；它若密码错误就不会
            # 成为候选，本次照常成功。正常单登录不等待。
            deadline = now + 0.05
            while (not later
                   and any(s > _login_seq for s in _LOGIN_INFLIGHT.get(_login_key, ()))
                   and time.monotonic() < deadline):
                _LOGIN_STATE_CHANGED.wait(deadline - time.monotonic())
                later = any(s > _login_seq for s in candidates)
            _LOGIN_STATE_CHANGED.notify_all()

        if later:
            # 已有更新的登录在途：本响应若报成功，其 token 会立刻被后者
            # 覆盖失效，用户看到「刚登录就掉线」。明确报冲突而不是假成功。
            audit_log(row['id'], username, 'login', result='failure',
                      error_message='同账号并发登录冲突')
            return jsonify({'code': 409, 'msg':
                            '该账号正在另一处登录，请稍后重试（本次登录未生效）'}), 409

        with _LOGIN_STATE_LOCK:
            account_lock = _LOGIN_ACCOUNT_LOCKS.setdefault(_login_key, threading.Lock())

        with account_lock:
            # 等账号写库锁期间可能又有更晚的请求通过密码校验并登记，写库前复核一次。
            with _LOGIN_STATE_LOCK:
                if any(s > _login_seq for s in _LOGIN_CANDIDATES.get(_login_key, ())):
                    audit_log(row['id'], username, 'login', result='failure',
                              error_message='同账号并发登录冲突')
                    return jsonify({'code': 409, 'msg':
                                    '该账号正在另一处登录，请稍后重试（本次登录未生效）'}), 409

            # 生成 2048 位随机 token：明文只随响应 / Cookie 返回客户端，库里只存哈希。
            # token 列显式置 NULL 是双保险（历史明文列恒空），token_hash 覆盖旧值即让
            # 该账号此前的会话立即失效（一个管理员同一时刻只有一个有效会话）。
            token = secrets.token_hex(1024)  # 2048 字符
            token_hash = _hash_token(token)
            db.execute(
                "UPDATE admin_users SET token = NULL, token_hash = %s, "
                "token_created_at = NOW(), last_login_at = NOW(), last_login_ip = %s WHERE id = %s",
                (token_hash, get_client_ip(), row['id'])
            )
            # 返回前复核：库里的 token_hash 必须仍是本次写入值，防止别的写路径
            # （另一进程、改密）覆盖后仍把已失效凭据当成功返回（审计 R10-P1）。
            stored = db.query_one(
                "SELECT token_hash FROM admin_users WHERE id = %s", (row['id'],))
            if not stored or str(stored.get('token_hash') or '') != str(token_hash):
                audit_log(row['id'], username, 'login', result='failure',
                          error_message='登录凭据已被覆盖')
                return jsonify({'code': 409, 'msg':
                                '该账号的会话已被另一处登录替换，请重新登录'}), 409
            audit_log(row['id'], username, 'login', result='success')

            resp = jsonify({
                'code': 0,
                'msg': '登录成功',
                'data': {
                    'token': token,
                    'username': username,
                    'role': row['role'],
                    'default_password': _is_default_password(row['password_hash']),
                }
            })
            _sync_token_cookie(resp, token)
            return resp

    @app.route('/api/logout', methods=['POST'])
    @require_auth
    def logout():
        """退出登录"""
        admin = request.admin
        try:
            db.execute(
                "UPDATE admin_users SET token = NULL, token_hash = NULL, "
                "token_created_at = NULL WHERE id = %s",
                (admin['id'],)
            )
        except Exception as e:
            logger.error(f"清除 token 失败: {e}")
            # 服务端没撤销成功就绝不能报退出成功：否则旧 token 仍然有效，
            # 外层 _auth_wrap 还会把请求里的 token 重新种回 Cookie。
            audit_log(admin['id'], admin['username'], 'logout', result='failure',
                      error_message=str(e))
            return jsonify({'code': 500, 'msg': '退出失败，会话未撤销，请重试'}), 500
        audit_log(admin['id'], admin['username'], 'logout')
        resp = jsonify({'code': 0, 'msg': '已退出'})
        _sync_token_cookie(resp, '')
        return resp

    @app.route('/api/me', methods=['GET'])
    @require_auth
    def me():
        """获取当前登录信息（含是否仍使用默认密码的提示标记）"""
        data = dict(request.admin)
        if data.get('emergency'):
            # 应急身份不从库里取密码状态，DB 不可用也要能返回
            data['default_password'] = False
            return jsonify({'code': 0, 'data': data})
        try:
            row = db.query_one(
                "SELECT password_hash FROM admin_users WHERE id = %s",
                (request.admin['id'],)
            )
        except Exception as e:
            logger.error(f"查询当前用户失败: {e}")
            row = None
        data['default_password'] = _is_default_password(row['password_hash']) if row else False
        return jsonify({'code': 0, 'data': data})

    @app.route('/api/change_password', methods=['POST'])
    @require_auth
    def change_password():
        """修改密码"""
        data = request.get_json(silent=True) or {}
        old_pwd = data.get('old_password', '')
        new_pwd = data.get('new_password', '')

        if not old_pwd or not new_pwd:
            return jsonify({'code': 400, 'msg': '旧密码和新密码不能为空'}), 400
        if len(new_pwd) < 6:
            return jsonify({'code': 400, 'msg': '新密码至少6位'}), 400

        admin = request.admin
        row = db.query_one("SELECT password_hash FROM admin_users WHERE id = %s", (admin['id'],))

        try:
            stored = row['password_hash']
            if isinstance(stored, str):
                stored = stored.encode('utf-8')
            if not bcrypt.checkpw(old_pwd.encode('utf-8'), stored):
                return jsonify({'code': 401, 'msg': '旧密码错误'}), 401
        except Exception as _exc:
            logger.debug('[change_password] 捕获异常后按降级路径继续: %s', _exc)
            return jsonify({'code': 500, 'msg': '密码验证失败'}), 500

        new_hash = bcrypt.hashpw(new_pwd.encode('utf-8'), bcrypt.gensalt(12)).decode('utf-8')
        # 改密必须让所有存量会话失效：清 token_hash（及历史明文列、签发时间），
        # 否则旧 token 在密码改掉后仍能通过 _verify_token 冒用管理员会话。
        db.execute(
            "UPDATE admin_users SET password_hash = %s, token = NULL, "
            "token_hash = NULL, token_created_at = NULL WHERE id = %s",
            (new_hash, admin['id'])
        )
        audit_log(admin['id'], admin['username'], 'change_password', result='success')

        return jsonify({'code': 0, 'msg': '密码已修改'})

    # ---- 双请求防破解认证 ----

    @app.route('/api/auth', methods=['POST'])
    def dual_request_auth():
        """
        双请求防破解认证入口
        第一次请求：{"token": "<8位任意字符串>"}        → 返回 nonce
        第二次请求：{"token": "<8192位Token>", "nonce": "<上一步nonce>"} → 校验通过返回迷惑性数据
        """
        client_ip = get_client_ip()
        data = request.get_json(silent=True) or {}
        token = data.get('token')
        nonce = data.get('nonce')
        status, resp = dual_auth.handle_request(client_ip, token, nonce)
        return jsonify(resp), status

    @app.route('/api/security/status', methods=['GET'])
    @require_super
    def security_status():
        """查看安全系统状态（等级 / 风险 IP / 黑名单 / 蜜罐命中画像）"""
        from framework.api import honeypot as _hp
        from framework.api.security_levels import all_levels
        from framework.api.security_levels import resolve as _resolve
        data = dual_auth.get_status()
        sec = _resolve(framework.config.get('security'))
        data['security_level'] = sec['level']
        data['security_level_label'] = sec['level_label']
        data['effective'] = sec
        data['honeypot'] = _hp.get_stats()
        data['levels'] = all_levels()
        return jsonify({'code': 0, 'data': data})

    @app.route('/api/security/honeypot', methods=['GET'])
    @require_super
    def security_honeypot():
        """蜜罐命中统计；带 ?canary=xxx 可反查该追踪串对应的访问记录"""
        from framework.api import honeypot as _hp
        data = _hp.get_stats()
        canary = str(request.args.get('canary') or '').strip()
        if canary:
            data['canary_lookup'] = _hp.lookup_canary(canary)
        return jsonify({'code': 0, 'data': data})

    @app.route('/api/security/honeypot/reset', methods=['POST'])
    @require_super
    def security_honeypot_reset():
        """重置蜜罐命中统计"""
        from framework.api import honeypot as _hp
        admin = request.admin
        _hp.reset_stats()
        audit_log(admin['id'], admin['username'], 'honeypot_stats_reset', 'security')
        return jsonify({'code': 0, 'msg': '蜜罐统计已重置'})

    @app.route('/api/security/blacklist', methods=['GET'])
    @require_super
    def security_blacklist():
        """查看 IP 黑名单列表（含来源/原因/过期时间）"""
        return jsonify({'code': 0, 'data': dual_auth.get_blacklist()})

    @app.route('/api/security/blacklist', methods=['POST'])
    @require_super
    def security_blacklist_add():
        """手动将 IP 加入黑名单（可设置过期时间，不填则永久）"""
        admin = request.admin
        data = request.get_json(silent=True) or {}
        ip = str(data.get('ip') or '').strip()
        if not ip:
            return jsonify({'code': 400, 'msg': '缺少 ip'}), 400
        reason = str(data.get('reason') or '手动拉黑').strip()
        expires_at = None
        expires_in = data.get('expires_in')
        if isinstance(expires_in, (int, float)) and expires_in > 0:
            import time
            expires_at = time.time() + float(expires_in)
        dual_auth.add_manual_blacklist(ip, reason, expires_at=expires_at)
        audit_log(admin['id'], admin['username'], 'security_blacklist_add', 'security', ip,
                  {'reason': reason, 'expires_in': expires_in}, 'success')
        msg = f'IP [{ip}] 已加入黑名单'
        if expires_in:
            msg += f'（{int(expires_in)} 秒后自动解封）'
        return jsonify({'code': 0, 'msg': msg})

    @app.route('/api/security/unban', methods=['POST'])
    @require_super
    def security_unban():
        """从永久黑名单中移除指定 IP"""
        admin = request.admin
        data = request.get_json(silent=True) or {}
        ip = str(data.get('ip') or '').strip()
        if not ip:
            return jsonify({'code': 400, 'msg': '缺少 ip'}), 400
        ok = dual_auth.unblacklist(ip)
        audit_log(admin['id'], admin['username'], 'security_unban', 'security', ip, {'existed': ok})
        return jsonify({'code': 0, 'msg': f'IP [{ip}] 已{"从黑名单移除" if ok else "不在黑名单中"}'})
