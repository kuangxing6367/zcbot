"""群成员同步队列丢弃告警回归测试（oc-loop round 05）。"""
import asyncio
import logging

from framework.core import dispatch as dispatch_mod
from framework.core.dispatch import FrameworkDispatchMixin


class _DummyDispatch(FrameworkDispatchMixin):
    def __init__(self):
        self._member_sync_queue = asyncio.Queue(maxsize=1)
        self._member_sync_queue.put_nowait(('seed', 1, 2, 'ob'))
        self._member_sync_dropped = 0
        self._member_sync_last_drop_warn = 0.0


def test_member_sync_drop_warns_with_time_throttle_and_count_readable(caplog, monkeypatch):
    d = _DummyDispatch()
    t = {'v': 1000.0}

    def fake_monotonic():
        t['v'] += 0.1  # 1000 次丢弃跨越 >60s，时间节流应多次告警
        return t['v']

    monkeypatch.setattr(dispatch_mod.time, 'monotonic', fake_monotonic)
    with caplog.at_level(logging.WARNING, logger='zcbot'):
        for i in range(1000):
            d._enqueue_member_sync('join', {'group_id': 1, 'user_id': i, 'adapter': 'ob'})
    warnings = [r for r in caplog.records if '群成员同步队列已满' in r.message]
    assert len(warnings) > 1
    assert d._member_sync_dropped == 1000
