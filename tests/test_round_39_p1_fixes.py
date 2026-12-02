"""第 39 轮 P1 回归：工作流解析超时 + 快照加载行数上界。"""
import asyncio
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from framework.core.dispatch import FrameworkDispatchMixin
from framework.workflow import WorkflowStore
from framework.workflow import store as workflow_store_mod


def test_workflow_resolve_timeout_releases_event_loop():
    """store.for_user 卡住时，消息分发必须在超时后放行，不能被拖住。"""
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

    async def _run():
        started = time.monotonic()
        handled = await inst._dispatch_raw_message_handlers({}, 'bot')
        return handled, time.monotonic() - started

    handled, elapsed = asyncio.run(_run())
    assert handled is False
    assert elapsed < 0.2, f'工作流解析阻塞了事件循环 {elapsed:.2f}s'


class _RecordingDB:
    """记录 _load 下发的 SQL；故意忽略 LIMIT，模拟不落实分页的驱动/桩。"""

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


def test_load_bounds_snapshot_rows_when_db_ignores_limit():
    """记录数远超上界时，_load 仍须把快照体积限制在固定行数内。"""
    db = _RecordingDB()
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
