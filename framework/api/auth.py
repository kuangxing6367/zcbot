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

# 历史公开弱口令 admin123 的 bcrypt 哈希，仅用于识别存量部署中仍在使用该口令的账号。
# 首次初始化已不再种入该口令（改为交互设定或随机生成）；登录命中此哈希一律 403 拒绝，
# 并给 WebUI 返回 default_password 标记提示改密。
# 注意：若 sql/init.sql 中的历史种子哈希变更，此处必须同步更新，否则识别失效。
DEFAULT_ADMIN_PASSWORD_HASH = b'$2b$12$YsniVDvsFqQU0ENEUQNVhuVqpbr/e03SBWLSEcaUFkmeQzOaMujpq'

# 进程内登录记账（best-effort 遥测 + 条目上限约束），不承担认证正确性。
# 「同一账号只有一个活跃会话」由 login() 内对 admin_users.token_hash 的
# 数据库级 compare-and-swap 保证：多进程部署下同样成立，不依赖本进程状态。
_LOGIN_STATE_LOCK = threading.Lock()
_LOGIN_STATE_CHANGED = threading.Condition(_LOGIN_STATE_LOCK)
_LOGIN_ACCOUNT_LOCKS = {}   # 用户名 -> 记账占位锁（不参与写库串行）
_LOGIN_SEQUENCES = {}       # 用户名 -> 最近到达序号
_LOGIN_INFLIGHT = {}        # 用户名 -> 在途请求序号集合
_LOGIN_CANDIDATES = {}      # 用户名 -> {已通过密码校验的序号: 时间}
_LOGIN_LAST_SEEN = {}       # 用户名 -> 最近到达时间（monotonic）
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
                'source': 'file',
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
                "SELECT id, username, password_hash, role, is_active, token_hash "
                "FROM admin_users WHERE username = %s",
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

        # 默认口令属于已知弱口令：数据库来源也不允许继续放行（应急文件来源单独禁止设置）。
        if _is_default_password(row['password_hash']):
            audit_log(row['id'], username, 'login', result='failure',
                      error_message='默认口令被拒绝')
            return jsonify({'code': 403, 'msg': '默认密码 admin123 已被禁止登录，请先通过应急管理员或重置流程修改密码'}), 403

        # 登录成功，清除失败计数并解除弱证据软封禁（能登录即证明是真人，不必继续拦）
        _clear_login_failures(client_ip)
        dual_auth.clear_soft_blacklist(client_ip)

        # 数据库级原子抢占（compare-and-swap）：以登录开始前读到的 token_hash
        # 作为期望值，只有该行此刻仍是期望值时 UPDATE 才命中一行。SQLite 的写串行
        # 与 MySQL InnoDB 的行锁保证两个并发 UPDATE 恰好一个成功；另一个 rowcount
        # 为 0，判为冲突返回 409。不依赖时间窗或进程内状态，多进程部署同样成立。
        # 进程内的 _track_login_attempt 只做记账，不参与 200/409 判定。
        expected_hash = row['token_hash']
        token = secrets.token_hex(1024)  # 2048 字符：明文只随响应 / Cookie 返回客户端
        token_hash = _hash_token(token)  # 库里只存哈希；token 列显式置 NULL 为双保险
        if expected_hash is None:
            claim_sql = (
                "UPDATE admin_users SET token = NULL, token_hash = %s, "
                "token_created_at = NOW(), last_login_at = NOW(), last_login_ip = %s "
                "WHERE id = %s AND token_hash IS NULL")
            claim_params = (token_hash, client_ip, row['id'])
        else:
            claim_sql = (
                "UPDATE admin_users SET token = NULL, token_hash = %s, "
                "token_created_at = NOW(), last_login_at = NOW(), last_login_ip = %s "
                "WHERE id = %s AND token_hash = %s")
            claim_params = (token_hash, client_ip, row['id'], expected_hash)
        changed = db.execute(claim_sql, claim_params)
        if changed != 1:
            # 期望值已被别人改写：本响应若报成功，token 会立刻失效。明确报冲突，
            # 且不签发 token（抢输的一方拿不到任何可用凭据）。
            audit_log(row['id'], username, 'login', result='failure',
                      error_message='同账号并发登录冲突')
            return jsonify({'code': 409, 'msg':
                            '该账号正在另一处登录，请稍后重试（本次登录未生效）'}), 409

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
