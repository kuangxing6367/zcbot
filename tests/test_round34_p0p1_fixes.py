"""回归测试：round_34 审计的两条 P1 修复（framework/dual_auth.py）。

- 同一 IP 的第二次探针不得覆盖第一个 nonce（否则合法用户被错误封禁）。
- handle_request 黑名单快照检查与探针/认证处理之间不得存在 TOCTOU 窗口。
"""
from framework.dual_auth import DualRequestAuthSystem


def test_second_probe_does_not_invalidate_first_nonce():
    """连续两次探针后第一个 nonce 仍可认证，合法 IP 不得因此被拉黑。"""
    auth = DualRequestAuthSystem({'whitelist_ips': []})
    ip = '198.51.100.23'
    fake = 'x' * auth.fake_token_len
    real = 'y' * auth.real_token_len

    s1, r1 = auth.handle_request(ip, fake, None)
    assert s1 == 200 and r1.get('nonce'), (s1, r1)
    nonce1 = r1['nonce']

    s2, r2 = auth.handle_request(ip, fake, None)
    assert s2 == 200 and r2.get('nonce'), (s2, r2)
    assert r2['nonce'] != nonce1

    # 用第一个探针的 nonce 认证：旧实现会被第二个探针覆盖 → 403 + 拉黑
    s3, r3 = auth.handle_request(ip, real, nonce1)
    assert s3 == 200, (s3, r3)
    assert not auth.is_blacklisted(ip), '合法 IP 不应因第二个探针覆盖 nonce 而被封禁'

    # 一次性语义仍然成立：同一 nonce 重放必须失败
    s4, _ = auth.handle_request(ip, real, nonce1)
    assert s4 == 403


def test_blacklist_added_after_check_denies_probe():
    """快照检查后 IP 被拉黑时，探针处理必须在锁内复查并拒绝该请求。"""
    auth = DualRequestAuthSystem({'whitelist_ips': []})
    ip = '203.0.113.7'
    real_check = auth.is_blacklisted
    injected = []

    def racing_check(target):
        if not injected:
            injected.append(target)
            # 模拟另一线程在检查通过后、探针处理前拉黑该 IP
            auth.blacklist(ip, 'raced between check and act')
            return False  # 本次快照仍是「未封禁」
        return real_check(target)

    auth.is_blacklisted = racing_check

    status, resp = auth.handle_request(ip, 'x' * auth.fake_token_len, None)
    assert status == 403, (status, resp)
    assert auth.is_blacklisted(ip), '竞态拉黑必须保持生效'
