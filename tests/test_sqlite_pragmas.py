"""
SQLite 连接 PRAGMA 回归测试（fix_03）。

验证新建 SQLite 连接时关键并发/空间参数已设置：
- busy_timeout 足够长，避免短暂写锁竞争直接 SQLITE_BUSY
- journal_size_limit 限制 WAL 文件无界增长
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from framework.database.db import Database
from framework.database.init_db import auto_init_database


def _new_db(path) -> Database:
    db = Database({'type': 'sqlite', 'path': str(path), 'name': 't'})
    auto_init_database(db)
    return db


def _pragma_int(db: Database, name: str) -> int:
    row = db.query_one(f"PRAGMA {name}")
    assert row is not None, f"PRAGMA {name} returned no row"
    # sqlite pragma row keys vary by pragma name; take the single value.
    if name in row:
        return int(row[name])
    if len(row) == 1:
        return int(next(iter(row.values())))
    raise AssertionError(f"Unexpected PRAGMA {name} row shape: {row!r}")


def test_sqlite_busy_timeout_is_30000(tmp_path):
    db = _new_db(tmp_path / 'pragma_busy.db')
    try:
        assert _pragma_int(db, 'busy_timeout') == 30000
    finally:
        db.shutdown()


def test_sqlite_journal_size_limit_is_64m(tmp_path):
    db = _new_db(tmp_path / 'pragma_wal.db')
    try:
        assert _pragma_int(db, 'journal_size_limit') == 67108864
    finally:
        db.shutdown()
