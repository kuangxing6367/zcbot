"""第 22 轮 P0/P1 回归测试（framework/messaging 并发与状态一致性）。

1. 角色缓存读取期间被失效，不能让 move_to_end 抛错并降级为 member。
2. to_thread 解析权限期间发生失效，旧权限快照不能写回缓存或注入事件。
3. 两条并发媒体下载不能抢到同一个目标文件名并互相覆盖。
"""
import asyncio
import base64
import os
import sys
import threading
import time
from collections import OrderedDict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import framework.messaging.event as event_mod
from framework.messaging import media_io
from framework.messaging.event import (
    Event,
    invalidate_group_role_cache,
    invalidate_user_role_cache,
)
from framework.messaging.router import MessageRouter


def test_role_cache_invalidation_during_read_never_downgrades_blacklist():
    """失效清掉缓存后 move_to_end 撞空键，不能把黑名单用户降级成 member。"""
    class _Db:
        def query_one(self, sql, args=()):
            if 'FROM users' in sql:
                return {'role': '', 'is_blacklist': 1}
            return None

    class _Fw:
        db = _Db()

        def multi_platform_namespace(self):
            return False

    uid = 880022
    original_cache = event_mod._user_role_cache
    fired = []

    class _RacyCache(OrderedDict):
        def get(self, key, default=None):
            value = super().get(key, default)
            if value is not None and not fired:
                fired.append(key)
                # 模拟 Web 写请求在 get 之后、move_to_end 之前清空缓存
                invalidate_user_role_cache()
            return value

    try:
        event_mod._user_role_cache = _RacyCache()
        event_mod._user_role_cache[uid] = ('', 1, time.time())
        ev = Event({'post_type': 'message', 'message_type': 'private',
                    'user_id': uid, 'message': 'x',
                    'sender': {'role': 'member'}}, '')
        ev._framework = _Fw()
        assert ev.role == 'blacklist', '失效竞态下已查得的黑名单身份不能被吞掉'
        assert fired, '测试必须在读取过程中触发一次失效'
        assert event_mod._user_role_cache.get(uid) is None, '失效应确实清空缓存'
    finally:
        event_mod._user_role_cache = original_cache
        event_mod._group_role_cache.clear()


def test_permission_prepare_discards_snapshot_invalidated_during_resolve():
    """to_thread 解析期间权限被撤销，旧快照不能进缓存也不能进事件。"""
    class _Fw:
        db = object()

    router = MessageRouter(_Fw())
    ev = Event({'post_type': 'message', 'message_type': 'private',
                'user_id': 880033, 'message': 'x',
                'sender': {'role': 'admin'}}, '')
    key = router._perm_key(ev)

    def _resolve(_ev):
        # 解析挂起期间 Web 端完成一次权限写并失效
        router.invalidate_permissions()
        return 'admin', object()

    original = router._resolve_permissions_sync
    router._resolve_permissions_sync = _resolve
    try:
        asyncio.run(router._prepare_permissions(ev))
        assert router._perm_cache.get(key) is None, '失效前的权限快照不能被缓存命中'
        assert ev._role_cache is None and ev._perm_cache is None, (
            '该事件不能继续使用失效前的权限快照')
    finally:
        router._resolve_permissions_sync = original


def test_concurrent_media_downloads_get_distinct_paths(tmp_path):
    """两线程同时下载同名媒体：各自独占文件名，字节不能串到对方文件里。"""
    first = b'FIRST-media-bytes'
    second = b'SECOND-media-bytes'
    payloads = [base64.b64encode(first).decode(), base64.b64encode(second).decode()]

    replaced = []
    reached = threading.Event()
    release = threading.Event()
    original_replace = media_io.os.replace

    def tracked_replace(src, dst):
        replaced.append(dst)
        if len(replaced) == 1:
            reached.set()
            assert release.wait(5), '并发下载没有同时进入转正阶段'
        else:
            release.set()
        return original_replace(src, dst)

    results = [None, None]
    barrier = threading.Barrier(2)

    def worker(index):
        barrier.wait()
        results[index] = media_io.download(
            'base64://' + payloads[index], dest_dir=str(tmp_path))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    media_io.os.replace = tracked_replace
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
    finally:
        media_io.os.replace = original_replace

    assert all(not t.is_alive() for t in threads), '下载线程超时，可能已死锁'
    r1, r2 = results
    assert r1['status'] == 'ok' and r2['status'] == 'ok', (r1['msg'], r2['msg'])
    assert r1['path'] != r2['path'], '并发下载落到同一路径会互相覆盖'
    with open(r1['path'], 'rb') as f:
        assert f.read() == first, '第一条消息读到了第二条消息的文件内容'
    with open(r2['path'], 'rb') as f:
        assert f.read() == second, '第二条消息读到了第一条消息的文件内容'
