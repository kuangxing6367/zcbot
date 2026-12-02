"""回归测试：round_35 两条 P1 修复（framework/dual_auth.py）。

- 风险 IP 观察表在大量探针请求下必须有硬上限，且活跃 IP 不被淘汰。
- 内存黑名单缓存必须有硬上限；过期条目先清，淘汰后仍由数据库记录兜底封禁。
"""
import time

from framework import dual_auth

DualRequestAuthSystem = dual_auth.DualRequestAuthSystem
_MAX_RISK_IPS = dual_auth._MAX_RISK_IPS
_MAX_BLACKLIST = dual_auth._MAX_BLACKLIST


def _unique_ip(i: int) -> str:
    return f'198.51.100.{i // 250}.{i % 250}'


def test_risk_ip_set_is_bounded_and_keeps_recent_prober():
    """大量唯一 IP 探针后风险集合有上界，最新探针的 IP 仍在集合内。"""
    auth = DualRequestAuthSystem({'whitelist_ips': [], 'nonce_expiry': 60})
    fake = 'x' * auth.fake_token_len

    for i in range(_MAX_RISK_IPS + 200):
        status, resp = auth.handle_request(_unique_ip(i), fake, None)
        assert status == 200 and resp.get('nonce'), (i, status, resp)

    assert len(auth._risk_ips) <= _MAX_RISK_IPS, (
        f'风险 IP 集合无界增长: {len(auth._risk_ips)} > {_MAX_RISK_IPS}')
    assert len(auth.get_status()['risk_ips']) <= _MAX_RISK_IPS

    fresh = '203.0.113.9'
    status, resp = auth.handle_request(fresh, fake, None)
    assert status == 200, (status, resp)
    assert fresh in auth._risk_ips, '容量淘汰把刚探针的活跃 IP 清掉了'


class _MemDB:
    """最小数据库替身：只覆盖 ip_blacklist 的读写。"""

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


def test_blacklist_cache_is_bounded_and_evicted_ban_still_enforced():
    """黑名单缓存有上界；被淘汰的永久封禁在数据库里仍必须生效。"""
    db = _MemDB()
    auth = DualRequestAuthSystem({'whitelist_ips': []}, db=db)
    first = _unique_ip(0)
    total = _MAX_BLACKLIST + 200

    for i in range(total):
        auth.blacklist(_unique_ip(i), 'flood', source='manual')

    assert len(auth._blacklist) <= _MAX_BLACKLIST, (
        f'内存黑名单无界增长: {len(auth._blacklist)} > {_MAX_BLACKLIST}')
    assert first not in auth._blacklist, '最老条目应已被容量淘汰'
    assert auth.is_blacklisted(first), '淘汰后库里的永久封禁必须继续生效'

    recent = _unique_ip(total - 1)
    assert recent in auth._blacklist
    assert auth.is_blacklisted(recent)


def test_expired_blacklist_entries_are_swept_when_cache_is_full():
    """容量淘汰先清过期条目，不能把已过期的封禁一直留在内存里。"""
    db = _MemDB()
    auth = DualRequestAuthSystem({'whitelist_ips': []}, db=db)
    past = time.time() - 10

    for i in range(_MAX_BLACKLIST):
        auth.blacklist(_unique_ip(i), 'old', source='manual', expires_at=past)

    auth.blacklist('203.0.113.8', 'new', source='manual')

    assert len(auth._blacklist) <= _MAX_BLACKLIST
    assert not any(
        d['expires_at'] is not None and d['expires_at'] <= time.time()
        for d in auth._blacklist.values()
    ), '容量淘汰应先清掉已过期条目'
