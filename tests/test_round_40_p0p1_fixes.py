"""第 40 轮 P1 回归：解析超时上界、快照加载上界、CRUD 原子性、读入口锁保护。"""
import asyncio
import os
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from framework.core.dispatch import FrameworkDispatchMixin
from framework.workflow import WorkflowStore
from framework.workflow import store as workflow_store_mod


class _DepthRLock:
    """可重入锁替身：记录进入次数与当前嵌套深度。"""

    def __init__(self):
        self._real = threading.RLock()
        self.enters = 0
        self.depth = 0

    def __enter__(self):
        self._real.acquire()
        self.enters += 1
        self.depth += 1
        return self

    def __exit__(self, exc_type, exc, tb):
        self.depth -= 1
        self._real.release()
        return False


class _LockAwareDB:
    """记录每次 execute 时调用方持有 store 锁的深度。"""

    def __init__(self, lock):
        self.workflows = []
        self.bindings = []
        self.next_id = 1
        self.lock = lock
        self.exec_depths = []

    def query(self, sql, params=None):
        if 'SELECT id FROM workflows WHERE name=' in sql:
            return [{'id': r['id']} for r in self.workflows if r['name'] == params[0]]
        if 'FROM workflow_bindings' in sql:
            return [dict(r) for r in self.bindings]
        if 'FROM workflows' in sql:
            return [dict(r) for r in self.workflows]
        return []

    def execute(self, sql, params=None):
        self.exec_depths.append(self.lock.depth)
        if sql.startswith('INSERT INTO workflows'):
            self.workflows.append({
                'id': self.next_id, 'name': params[0], 'description': params[1],
                'nodes': params[2], 'enabled': params[3], 'is_default': params[4],
            })
            self.next_id += 1
        return 1


def _tracked_store():
    lock = _DepthRLock()
    db = _LockAwareDB(lock)
    store = WorkflowStore(db)
    store._lock = lock
    invalidate_depths = []
    original_invalidate = store.invalidate

    def tracked_invalidate():
        invalidate_depths.append(lock.depth)
        return original_invalidate()

    store.invalidate = tracked_invalidate
    return store, db, lock, invalidate_depths


def test_workflow_resolve_timeout_bounds_blocking_store():
    """P1 超时：for_user 卡住时，消息分发须在配置上界后放行。"""
    class _SlowStore:
        def for_user(self, user_id):
            time.sleep(0.3)

    inst = FrameworkDispatchMixin()
    inst.config = {'framework': {'workflow_resolve_timeout': 0.02}}
    inst._raw_message_handlers = [{
        'plugin_name': 'echo', 'priority': 50,
        'handler': lambda data, bot_name: False,
    }]
    inst.workflow_store = _SlowStore()
    assert inst._workflow_resolve_timeout() == 0.02

    async def _run():
        started = time.monotonic()
        handled = await inst._dispatch_raw_message_handlers({}, 'bot')
        return handled, time.monotonic() - started

    handled, elapsed = asyncio.run(_run())
    assert handled is False
    assert elapsed < 0.15, f'解析阻塞了事件循环 {elapsed:.2f}s'


class _IgnoringLimitDB:
    """故意忽略 LIMIT，模拟不落实分页的驱动/桩。"""

    def __init__(self):
        self.workflows = []
        self.bindings = []
        self.queries = []

    def query(self, sql, params=None):
        self.queries.append((sql, params))
        if 'FROM workflow_bindings' in sql:
            return [dict(row) for row in self.bindings]
        if 'FROM workflows' in sql:
            return [dict(row) for row in self.workflows]
        return []

    def execute(self, sql, params=None):
        return 1


def test_load_caps_snapshot_when_db_ignores_limit():
    """P1 无界加载：DB 返回全量时，快照仍须按固定上界截断。"""
    db = _IgnoringLimitDB()
    for i in range(1, workflow_store_mod._MAX_LOAD_WORKFLOWS + 11):
        db.workflows.append({
            'id': i, 'name': f'wf-{i}', 'nodes': '[]', 'enabled': 1,
            'is_default': 0,
        })
    for i in range(workflow_store_mod._MAX_LOAD_BINDINGS + 11):
        db.bindings.append({
            'user_id': str(900000 + i), 'workflow_id': 1, 'enabled': 1,
        })

    snap = WorkflowStore(db)._load()

    assert len(snap['workflows']) == workflow_store_mod._MAX_LOAD_WORKFLOWS
    assert len(snap['by_user']) == workflow_store_mod._MAX_LOAD_BINDINGS
    assert len(db.queries) == 2
    assert all('LIMIT' in sql for sql, _ in db.queries)


def test_crud_writes_share_lock_scope_with_invalidate():
    """P1 非原子写：create/update/delete 的 DB 写入与 invalidate 须同锁。"""
    store, db, _lock, invalidate_depths = _tracked_store()

    for call in (
        lambda: store.create('原子写', []),
        lambda: store.update(1, '原子写2', []),
        lambda: store.delete(1),
    ):
        db.exec_depths.clear()
        invalidate_depths.clear()
        call()
        assert db.exec_depths and all(d >= 1 for d in db.exec_depths), \
            f'DB 写入不在锁内: {db.exec_depths}'
        assert len(invalidate_depths) == 1 and invalidate_depths[0] >= 1, \
            f'invalidate 与 DB 写入不在同一锁作用域: {invalidate_depths}'


def test_direct_read_apis_acquire_store_lock():
    """P1 缺失锁保护：list/get/bindings 各自须进入 store._lock。"""
    store, _db, lock, _depths = _tracked_store()
    for call, label in (
        (lambda: store.list(), 'list()'),
        (lambda: store.get(1), 'get()'),
        (lambda: store.bindings(), 'bindings()'),
    ):
        before = lock.enters
        call()
        assert lock.enters > before, f'{label} 未持有 _lock'
