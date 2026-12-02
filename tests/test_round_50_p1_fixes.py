"""第 50 轮 P1 修复的回归测试。

对应 findings 里的唯一 P1：RemoteTxManager 跨事务 tx_map 竞态访问。
修复前 run/commit/rollback 不持有 self._lock 即访问 _tx_map，本用例失败。
"""
import os
import sqlite3
import sys
import tempfile
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from framework.ipc.remote_tx import RemoteTxManager


class _TrackingLock:
    """可重入锁替身，记录当前 with 进入深度，用于观测加锁纪律。"""

    def __init__(self):
        self._real = threading.RLock()
        self.depth = 0

    def __enter__(self):
        self._real.acquire()
        self.depth += 1
        return self

    def __exit__(self, exc_type, exc, tb):
        self.depth -= 1
        self._real.release()
        return False


def _make_mgr():
    class _Db:
        db_type = 'sqlite'

    d = tempfile.mkdtemp(prefix='txlock50_')
    path = os.path.join(d, 'tx.db')
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, name TEXT)")
    c.commit()
    c.close()

    db = _Db()
    db._db_path = path
    mgr = RemoteTxManager(db)

    lock = _TrackingLock()
    mgr._lock = lock
    return mgr, lock, path


def test_remote_tx_map_access_is_protected_by_lock():
    """run/commit/rollback 访问 _tx_map 时必须持有 self._lock。"""
    mgr, lock, _path = _make_mgr()
    seen = []

    class _TrackingMap(dict):
        def get(self, key, default=None):
            seen.append(('get', lock.depth))
            return super().get(key, default)

        def pop(self, key, *args):
            seen.append(('pop', lock.depth))
            return super().pop(key, *args)

    mgr._tx_map = _TrackingMap(mgr._tx_map)

    tx1 = mgr.begin()
    tx2 = mgr.begin()
    lock.depth = 0  # begin 已结束，归零后只观察 run/commit/rollback

    mgr.run(tx1, 'query_one', sql="SELECT 1")
    mgr.commit(tx1)
    mgr.rollback(tx2)

    kinds = [k for k, _ in seen]
    depths = [d for _, d in seen]
    assert 'get' in kinds and kinds.count('pop') == 2, seen
    assert all(d >= 1 for d in depths), f'_tx_map 访问未持有 self._lock: {seen}'


def test_remote_tx_recursive_run_does_not_deadlock():
    """run 内部递归调用 run（scalar/count/exists/table_has_column）不得死锁。"""
    mgr, _lock, _path = _make_mgr()
    tx = mgr.begin()
    result = {}
    errors = []

    def worker():
        try:
            result['count'] = mgr.run(tx, 'count', sql="SELECT COUNT(*) FROM t")
        except Exception as exc:
            errors.append(exc)

    t = threading.Thread(target=worker, daemon=True)
    t.start()
    t.join(timeout=5)
    assert not t.is_alive(), '递归 run 调用死锁：锁必须是可重入的'
    assert not errors, errors
    assert result['count'] == 0, result
    mgr.rollback(tx)
