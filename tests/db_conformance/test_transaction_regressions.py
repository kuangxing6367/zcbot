"""第 2 轮审计回归：事务内 close、嵌套事务、DDL 回滚与线程连接回收。

这些缺陷只在 SQLite 上可复现（MySQL DDL 隐式提交、连接由池管理），
因此用例直接建临时 SQLite 库，不依赖 --db 后端参数。
"""
import os
import sqlite3
import sys
import threading
from types import SimpleNamespace

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from framework.database.db import Database


def _make_db(tmp_path):
    """建一个独立的临时 SQLite Database。"""
    return Database({'type': 'sqlite', 'path': str(tmp_path / 'regress.db')})


def test_close_inside_transaction_keeps_pinned_conn_usable(tmp_path):
    """事务块内调用 close() 不能关掉 pinned 连接，后续写入与提交照常生效。"""
    db = _make_db(tmp_path)
    try:
        db.execute("CREATE TABLE t_close (v TEXT)")
        with db.transaction():
            db.execute("INSERT INTO t_close (v) VALUES ('before')")
            db.close()
            db.execute("INSERT INTO t_close (v) VALUES ('after')")
        assert db.scalar("SELECT COUNT(*) FROM t_close") == 2
    finally:
        db.shutdown()


def test_nested_transaction_inner_error_keeps_outer_writes(tmp_path):
    """内层事务抛异常被吞掉后，外层仍在同一连接上继续并原子提交。

    内层异常前的写入与外层写入同属一笔事务，异常本身不触发回滚/提交。
    """
    db = _make_db(tmp_path)
    try:
        db.execute("CREATE TABLE t_nested (v TEXT)")
        with db.transaction():
            db.execute("INSERT INTO t_nested (v) VALUES ('outer')")
            inner_error = None
            try:
                with db.transaction():
                    db.execute("INSERT INTO t_nested (v) VALUES ('inner')")
                    raise ValueError('inner boom')
            except Exception as exc:
                inner_error = exc
            assert isinstance(inner_error, ValueError), (
                f"内层事务抛了非预期异常: {inner_error!r}")
            db.execute("INSERT INTO t_nested (v) VALUES ('after')")
        rows = [r['v'] for r in db.query("SELECT v FROM t_nested")]
        assert rows == ['outer', 'inner', 'after'], (
            f"嵌套事务导致写入丢失或被提前提交: {rows}")
    finally:
        db.shutdown()


def test_nested_transaction_outer_rollback_removes_inner_writes(tmp_path):
    """嵌套内层不能提前提交，外层回滚必须撤销内外两层全部写入。"""
    db = _make_db(tmp_path)
    other = _make_db(tmp_path)
    try:
        db.execute("CREATE TABLE t_rollback (v TEXT)")
        with pytest.raises(RuntimeError):
            with db.transaction():
                db.execute("INSERT INTO t_rollback (v) VALUES ('outer')")
                with db.transaction():
                    db.execute("INSERT INTO t_rollback (v) VALUES ('inner')")
                assert other.scalar("SELECT COUNT(*) FROM t_rollback") == 0, (
                    "内层事务退出就把外层尚未提交的数据提交了")
                raise RuntimeError('outer boom')
        assert db.scalar("SELECT COUNT(*) FROM t_rollback") == 0
    finally:
        other.shutdown()
        db.shutdown()


def test_schema_snapshot_invalidated_after_ddl_rollback(tmp_path):
    """事务内 DDL 回滚后，table_exists() 不能继续报表存在。"""
    db = _make_db(tmp_path)
    name = 't_ddl_rollback'
    try:
        assert not db.table_exists(name)  # 先加载快照，确保 _note_ddl 会改到它
        with pytest.raises(RuntimeError):
            with db.transaction():
                db.execute(f"CREATE TABLE {name} (id INTEGER)")
                assert db.table_exists(name)
                raise RuntimeError('boom')
        assert not db.table_exists(name), "回滚后元数据快照仍认为表存在"
        n = db.scalar("SELECT COUNT(*) FROM sqlite_master "
                      "WHERE type='table' AND name=?", (name,))
        assert n == 0
    finally:
        db.shutdown()


def test_dead_thread_conn_reclaimed_when_ident_reused(tmp_path, monkeypatch):
    """已结束线程遗留的连接即使 ident 被活线程复用，也要被 dead_only 清扫。"""
    from framework.database import db_conn

    db = _make_db(tmp_path)
    try:
        db.scalar("SELECT 1")  # 当前线程的连接必须登记在册
        live_conn = db._local.conn

        worker = threading.Thread(target=lambda: db.scalar("SELECT 1"))
        worker.start()
        worker.join()
        assert not worker.is_alive()
        with db._conns_lock:
            stale_entries = [conn for _owner, conn in db._sqlite_conns
                             if conn is not live_conn]
        assert len(stale_entries) == 1, "工作线程遗留连接未登记"
        stale = stale_entries[0]

        # 模拟新线程复用了已退出线程的 ident：运行期判活不能再只看 ident
        original_enumerate = threading.enumerate
        monkeypatch.setattr(
            db_conn.threading, 'enumerate',
            lambda: original_enumerate() + [SimpleNamespace(ident=worker.ident)])
        db.close()
        with pytest.raises(sqlite3.ProgrammingError):
            stale.execute("SELECT 1")
    finally:
        db.shutdown()
