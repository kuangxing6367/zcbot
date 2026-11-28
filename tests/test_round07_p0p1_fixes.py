"""第 7 轮 P0/P1 修复回归：L2 回填内存上界、notice 身份键、注册队列字节预算、
L2 写入硬超时。每条用例在修复前都会失败（挂住 / 抛异常 / 断言不成立）。
"""
import asyncio
import os
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from framework.core.dispatch import FrameworkDispatchMixin
from framework.core.event_buffer import EventBuffer
from framework.core.stats_writer import AsyncStatsWriter


def _buffer_cfg(tmp_path, **over):
    buf = {
        'l1_max_bytes': 100_000,
        'sqlite_enabled': True,
        'sqlite_path': str(tmp_path / 'events.db'),
        'sqlite_batch': 8,
        'sqlite_write_timeout': 0.01,
        'l2_write_hard_timeout': 0.05,
    }
    buf.update(over)
    return {'maxsize': 100, 'buffer': buf}


# ── P1：L2 回取不把整个磁盘积压搬进 _l2_pending ────────────────

def test_l2_refill_keeps_pending_bounded_and_drains(tmp_path):
    async def run():
        buf = EventBuffer(_buffer_cfg(tmp_path), str(tmp_path))
        for i in range(3):
            assert buf._write_sqlite({'seq': i, 'message': 'x' * 200_000}) is True
        assert buf._sqlite_rows == 3

        ev, _, src = await asyncio.wait_for(buf.get_async(), timeout=2.0)
        assert ev['seq'] == 0 and src == 'sqlite', (ev, src)
        assert len(buf._l2_pending) <= 1, len(buf._l2_pending)
        buf.task_done(src)

        got = [0]
        while not buf.empty_all():
            ev, _, src = await asyncio.wait_for(buf.get_async(), timeout=2.0)
            buf.task_done(src)
            got.append(ev['seq'])
        assert sorted(got) == [0, 1, 2], got
        assert buf.stats()['l2_pending'] == 0
        assert await asyncio.wait_for(buf.wait_drained(0.5), timeout=2.0) is True
        buf.close()

    asyncio.run(run())


# ── P0：畸形 / 超大 notice 身份键不能带崩整批群成员同步 ─────────

class _CapturingDB:
    def __init__(self):
        self.calls = []

    def execute_many(self, sql, rows):
        rows = list(rows)
        for row in rows:
            if any(isinstance(v, int) and v > (1 << 63) - 1 for v in row):
                raise OverflowError('BIGINT overflow')
            if 999 in row:
                raise ValueError('模拟单行写库失败')
        self.calls.append((sql, rows))
        return len(rows)


class _Dispatch(FrameworkDispatchMixin):
    def __init__(self):
        self.db = _CapturingDB()
        self._member_sync_queue = asyncio.Queue()
        self._member_sync_invalid = 0

    def multi_platform_namespace(self):
        return False


def test_member_sync_enqueue_drops_malformed_identity_before_queue():
    d = _Dispatch()
    d._enqueue_member_sync('join', {'group_id': 1, 'user_id': {'x': 1}, 'adapter': 'ob'})
    d._enqueue_member_sync('join', {'group_id': 1, 'user_id': 2 ** 200, 'adapter': 'ob'})
    d._enqueue_member_sync('join', {'group_id': 1, 'user_id': 5, 'adapter': {'bad': 1}})
    assert d._member_sync_queue.qsize() == 0
    assert d._member_sync_invalid == 3

    d._enqueue_member_sync('join', {'group_id': 1, 'user_id': 6, 'adapter': 'ob'})
    assert d._member_sync_queue.qsize() == 1


def test_member_sync_flush_isolates_bad_rows_from_valid_batch():
    d = _Dispatch()
    d._member_sync_queue.put_nowait(('join', 1, 100, 'ob'))
    d._member_sync_queue.put_nowait(('join', 1, {'x': 1}, 'ob'))   # 不可哈希
    d._member_sync_queue.put_nowait(('join', 1, 2 ** 200, 'ob'))   # 超 BIGINT
    d._member_sync_queue.put_nowait(('join', 1, 999, 'ob'))        # 单行写库失败
    d._member_sync_queue.put_nowait(('leave', 1, 200, 'ob'))

    d._flush_member_sync()   # 修复前：TypeError / OverflowError 带崩整批

    joined = [row for sql, rows in d.db.calls if sql.startswith('INSERT')
              for row in rows]
    deleted = [row for sql, rows in d.db.calls if sql.startswith('DELETE')
               for row in rows]
    assert (1, 100) in joined, d.db.calls
    assert (1, 200) in deleted, d.db.calls
    assert d._member_sync_invalid >= 2


# ── P1：注册队列限字节 + sender 字段截断 ────────────────────────

class _CaptureQueue:
    def __init__(self):
        self.items = []

    def put_nowait(self, item):
        self.items.append(item)

    def qsize(self):
        return len(self.items)


class _StubFramework:
    def multi_platform_namespace(self):
        return False


def test_registration_queue_clips_sender_and_enforces_byte_budget():
    w = AsyncStatsWriter.__new__(AsyncStatsWriter)
    w.framework = _StubFramework()
    w._reg_queue = _CaptureQueue()
    w._dropped = 0
    w._last_drop_warn = 0.0
    w._reg_bytes = 0
    w._reg_max_bytes = 800
    w._reg_dropped_bytes = 0
    w._write_failures = 0
    w._cmd_hits = {}
    w._kw_hits = {}

    big = '名' * (1024 * 1024)
    w.register_user(1, {'nickname': big, 'card': big, 'title': big,
                        'group_name': big, 'role': 'member',
                        'extra': 'x' * 1000}, 'group', 2, 'ob')
    assert len(w._reg_queue.items) == 1
    item = w._reg_queue.items[0]
    assert len(item[1]['nickname']) == 50, len(item[1]['nickname'])
    assert len(item[1]['card']) == 200
    assert 'extra' not in item[1]

    size = w._reg_item_size(item)
    assert size <= 800, size
    users, groups, members = w._aggregate_registrations([item])
    assert all(len(v) <= 200 for v in users.values()), users
    assert all(len(v) <= 200 for v in groups.values()), groups
    assert w.stats()['pending_registration_bytes'] == size

    w.register_user(2, {'nickname': big}, 'private', None, 'ob')
    assert len(w._reg_queue.items) == 1            # 超字节预算直接丢弃
    assert w.stats()['registration_dropped_bytes'] > 0


# ── P1：L2 写入硬超时，结果未知不回填 L3 ───────────────────────

class _BlockedBackend:
    """模拟文件锁 / 挂起磁盘：底层线程阻塞，但测试结束会放行，不留悬挂线程。"""

    def __init__(self, release):
        self._release = release

    def _wait(self):
        self._release.wait(timeout=3.0)
        return True

    def write(self, event):
        return self._wait()

    def write_batch(self, events):
        return self._wait()

    def close(self):
        pass


def _blocked_buffer(tmp_path, release):
    buf = EventBuffer(_buffer_cfg(
        tmp_path, l2_backend='file', l1_max_bytes=1, l4_max_bytes=2,
        l3_max_bytes=100_000), str(tmp_path))
    buf._l2_file.close()          # 关掉构造时打开的真实文件句柄
    buf._l2_file = _BlockedBackend(release)
    return buf


def test_l2_write_hard_timeout_returns_unknown_without_l3_refill(tmp_path):
    release = threading.Event()
    buf = _blocked_buffer(tmp_path, release)
    try:
        async def run():
            res = await asyncio.wait_for(buf._l2_write({'x': 1}), timeout=1.0)
            assert res is None, res                     # 结果未知哨兵
            assert buf._l2_write_unknown == 1

            buf._l4_append({'seed': 1}, 2)              # 占满 L4，逼 put 走 L2
            ok = await asyncio.wait_for(
                buf.put({'_est_size': 2, 'x': 'a'}, None), timeout=1.0)
            assert ok is False
            assert buf._l3.qsize() == 0 and buf._l3_bytes == 0  # 不回填 L3
            assert buf._l2_write_unknown == 2

        asyncio.run(run())
    finally:
        release.set()


def test_l2_batch_hard_timeout_does_not_refill_l3(tmp_path):
    release = threading.Event()
    buf = _blocked_buffer(tmp_path, release)
    try:
        async def run():
            res = await asyncio.wait_for(
                buf._l2_write_batch([{'x': 1}]), timeout=1.0)
            assert res is None, res
            assert buf._l2_write_unknown == 1

            buf._l4_append({'seed': 1}, 2)
            flushed = await asyncio.wait_for(buf._l4_do_flush(), timeout=1.0)
            assert flushed == 0
            assert buf._l3.qsize() == 0 and buf._l3_bytes == 0
            assert buf._l2_write_unknown == 2

        asyncio.run(run())
    finally:
        release.set()
