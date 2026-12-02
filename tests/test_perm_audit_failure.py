"""回归测试：权限审计写入失败不再静默吞掉（round_33 P1）。

覆盖 `framework/perm/admin.py` 的两条新行为：
- 瞬时写库失败会重试，审计记录不丢；
- 重试耗尽按 ERROR 报出并计入失败计数，运维可见、可监控。
"""
import logging

from framework.perm import admin


class _FlakyDB:
    """前 fail_times 次 execute 抛错，之后成功。"""

    def __init__(self, fail_times):
        self.fail_times = fail_times
        self.rows = []

    def execute(self, sql, params):
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError('模拟 perm_audit 写入瞬时失败')
        self.rows.append(params)


def test_audit_retries_transient_failure_and_writes_record():
    db = _FlakyDB(fail_times=2)

    admin.audit(db, 'alice', 'creategroup', 'group', 'vip')

    assert len(db.rows) == 1, '瞬时失败必须重试后写入，审计不能静默丢失'
    assert db.rows[0][0] == 'alice' and db.rows[0][1] == 'creategroup'


def test_audit_exhausted_retries_log_error_and_count_failure(monkeypatch, caplog):
    monkeypatch.setattr(admin, '_audit_failures', 0)
    db = _FlakyDB(fail_times=admin._AUDIT_ATTEMPTS)

    with caplog.at_level(logging.ERROR, logger='zcbot'):
        admin.audit(db, 'alice', 'deletegroup', 'group', 'vip')

    assert admin.audit_failure_count() == 1, '重试耗尽必须计入失败次数，便于监控告警'
    errors = [r for r in caplog.records
              if r.levelno >= logging.ERROR and '权限审计写入失败' in r.getMessage()]
    assert errors, '重试耗尽必须打 ERROR，不能再只留一条 warning 让审计静默丢失'
