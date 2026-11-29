"""第 24 轮 P1 回归：纯富媒体路由收尾 / once 同步 handler 线程 / 适配器同键并发登记。"""
import threading
import time
from types import SimpleNamespace

from framework import blackbox
from framework.hooks import HookPoints, HookRegistry
from framework.messaging.adapter_registry import AdapterRegistry
from framework.messaging.event_bus import EventBus
from framework.messaging.router import MessageRouter


class _FakeFW:
    def __init__(self):
        self.hooks = HookRegistry(self)
        self.event_bus = EventBus()
        self.db = None
        self.plugin_loader = SimpleNamespace(
            is_plugin_enabled_for_group_cached=lambda *a, **k: True)


async def test_non_text_media_route_fires_classified_after_route_and_done():
    """纯图片/卡片消息（无文本段）也必须有 message.classified / after_route / done。

    旧实现在 try 之前直接 return，只有 before_route 没有 after_route，形成扩展点盲区。
    """
    fw = _FakeFW()
    seen = {'classified': [], 'after': []}
    fw.hooks.register(HookPoints.MESSAGE_CLASSIFIED, 't:classified',
                      lambda *a, **k: seen['classified'].append(a[0]))
    fw.hooks.register(HookPoints.ROUTER_AFTER_ROUTE, 't:after',
                      lambda *a, **k: seen['after'].append(a[0]))
    router = MessageRouter(fw)
    event = {
        'post_type': 'message', 'message_type': 'private', 'user_id': 1,
        'message': [{'type': 'image', 'data': {'file': 'abc.jpg'}}],
        '_bb_eid': 'round24-non-text-eid',
    }

    await router.route(event)

    assert len(seen['classified']) == 1, (
        f'纯富媒体消息须触发一次 message.classified，实际 {len(seen["classified"])} 次')
    assert len(seen['after']) == 1, (
        f'纯富媒体消息须触发一次 router.after_route，实际 {len(seen["after"])} 次')
    done = [f for f in blackbox.get_frames(event_id='round24-non-text-eid')
            if f['stage'] == 'done']
    assert len(done) >= 1, '纯富媒体消息须落一条黑匣子 done 记录'


async def test_once_sync_handler_runs_off_event_loop_thread():
    """once() 注册的普通 def handler 必须走线程池，不得阻塞事件循环线程。"""
    bus = EventBus()
    loop_tid = threading.get_ident()
    handler_tids = []
    calls = []

    def blocking(payload):
        handler_tids.append(threading.get_ident())
        calls.append(payload['n'])

    bus.once('ping', 'p', blocking)
    await bus.aemit('ping', {'n': 42})

    assert calls == [42], '一次性 handler 须执行一次'
    assert handler_tids and handler_tids[0] != loop_tid, (
        '同步 once handler 在事件循环线程执行会冻结整条消息管线')
    assert bus.subscribers_of('ping') == 0, 'once 触发后须自动退订'


class _DriveDB:
    """drive 表桩：INSERT ... ON DUPLICATE KEY UPDATE 不更新 uuid（先写者胜出）。"""

    def __init__(self, query_delay=0.0):
        self.rows = {}
        self._lock = threading.Lock()
        self.query_delay = query_delay
        self.inserts = 0

    def query_one(self, sql, params):
        # 进入查库时先记下快照，再放大查库到插入之间的竞态窗口：
        # 这样并发调用方都会观察到「无行」，随后各自生成不同 uuid。
        with self._lock:
            val = self.rows.get(params[0])
        if self.query_delay:
            time.sleep(self.query_delay)
        return {'uuid': val} if val else None

    def execute(self, sql, params):
        with self._lock:
            self.inserts += 1
            self.rows.setdefault(params[0], params[1])


def test_ensure_same_key_concurrently_uses_single_uuid():
    """同键并发 ensure() 须共享一个 uuid，内存缓存与 drive 表一致。"""
    db = _DriveDB(query_delay=0.02)
    reg = AdapterRegistry(db)
    n = 8
    gate = threading.Barrier(n)
    results = [None] * n

    def worker(i):
        gate.wait()
        results[i] = reg.ensure('onebot')

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    db_uuid = db.rows['onebot']
    assert db_uuid, 'drive 表必须有 uuid'
    assert all(r == db_uuid for r in results), (
        f'所有 ensure 返回值须等于 drive 表 uuid，实际 {results} / {db_uuid}')
    assert reg.uuid_for('onebot') == db_uuid, '内存缓存须与落库 uuid 一致'
    assert db.inserts == 1, f'同键并发只应插入一次，实际 {db.inserts} 次'
