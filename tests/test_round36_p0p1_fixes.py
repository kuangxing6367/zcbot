"""回归测试：round_36 两条 P1 修复（framework/dual_auth.py）。

- P1 `_risk_ips` 无界增长：大量唯一 IP 探针后集合必须有硬上限；即便 nonce
  远未过期（按时间淘汰失效），也必须靠容量截断保住上界，且最新探针 IP 保留。
- P1 `_blacklist` 无界增长：内存黑名单缓存必须有硬上限；被容量淘汰的永久
  封禁仍须由数据库记录兜底封禁（对应 findings 中的“缓存穿透”症状）。

这两条测试若移除 dual_auth.py 中的 _evict_risk_ips / _evict_blacklist 调用即会失败。
"""
from framework import dual_auth

DualRequestAuthSystem = dual_auth.DualRequestAuthSystem


class _MemDB:
    """最小数据库替身：只覆盖 ip_blacklist 的读写与过期字段。"""

    def __init__(self):
        self.rows = {}

    def query(self, sql, params=None):
        if params is None and 'FROM ip_blacklist' in sql:
            return [
                {'ip': ip, 'reason': '', 'source': 'manual', 'expires_at': exp}
                for ip, exp in self.rows.items()
            ]
        return []

    def query_one(self, sql, params):
        ip = params[0]
        if ip not in self.rows:
            return None
        return {'id': 1, 'ip': ip, 'expires_at': self.rows[ip]}

    def execute(self, sql, params):
        if sql.startswith('DELETE'):
            self.rows.pop(params[-1], None)
        elif sql.startswith('INSERT'):
            self.rows[params[0]] = params[3]
        elif sql.startswith('UPDATE'):
            self.rows[params[-1]] = params[2]


def test_risk_ips_hard_capped_even_when_nonces_never_expire(monkeypatch):
    """P1 #1：nonce 不过期时探针洪泛仍须靠硬上限截断 _risk_ips。"""
    monkeypatch.setattr(dual_auth, '_MAX_RISK_IPS', 8)
    auth = DualRequestAuthSystem({'whitelist_ips': [], 'nonce_expiry': 3600})
    fake = 'x' * auth.fake_token_len

    for i in range(60):
        status, resp = auth.handle_request(f'198.51.100.{i}', fake, None)
        assert status == 200 and resp.get('nonce'), (i, status, resp)

    assert len(auth._risk_ips) <= 8, (
        f'_risk_ips 无界增长: {len(auth._risk_ips)} > 8')
    assert len(auth._risk_ip_times) <= 8, (
        f'_risk_ip_times 与 _risk_ips 失配: {len(auth._risk_ip_times)}')
    # 淘汰的是最老探针，刚写入的活跃 IP 必须保留
    assert '198.51.100.59' in auth._risk_ips, '容量淘汰清掉了最新探针 IP'
    assert len(auth.get_status()['risk_ips']) <= 8


def test_blacklist_hard_capped_and_evicted_ban_enforced_from_db(monkeypatch):
    """P1 #2：黑名单缓存有硬上限，淘汰条目仍由 DB 兜底封禁。"""
    monkeypatch.setattr(dual_auth, '_MAX_BLACKLIST', 8)
    db = _MemDB()
    auth = DualRequestAuthSystem({'whitelist_ips': []}, db=db)
    first = '198.51.100.0'

    for i in range(60):
        auth.blacklist(f'198.51.100.{i}', 'flood', source='manual')

    assert len(auth._blacklist) <= 8, (
        f'_blacklist 无界增长: {len(auth._blacklist)} > 8')
    assert first not in auth._blacklist, '最老条目应已被容量淘汰'
    assert auth.is_blacklisted(first), '淘汰后库里的永久封禁必须继续生效'
    assert '198.51.100.59' in auth._blacklist, '容量淘汰清掉了最新封禁 IP'
    assert auth.is_blacklisted('198.51.100.59')

    # 无数据库兜底（纯内存模式）时，硬上限同样成立
    memory_only = DualRequestAuthSystem({'whitelist_ips': []}, db=None)
    for i in range(60):
        memory_only.blacklist(f'203.0.113.{i}', 'flood', source='manual')
    assert len(memory_only._blacklist) <= 8, (
        f'纯内存模式 _blacklist 无界增长: {len(memory_only._blacklist)} > 8')
