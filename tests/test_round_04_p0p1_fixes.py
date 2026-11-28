"""第 4 轮 P0/P1 修复回归：表重建原子性、恢复前留档、WAL 备份、NOW() 字面量、账本缺失闸门。

每条用例钉住一个具体故障路径；修复前会失败（表消失 / 不尝试恢复 / 备份丢提交 /
参数错位 / 无授权执行 destructive）。
"""
import json
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pytest

from framework.database import backup as backup_mod
from framework.database import integrity
from framework.database import migrations as M
from framework.database import recovery as rc
from framework.database import schema as S
from framework.database.db import Database
from framework.database.dialect import _replace_now
from framework.database.init_db import _REQUIRED_TABLES

_APPLIED = []


def _add(db):
    _APPLIED.append('add')
    db.execute("CREATE TABLE IF NOT EXISTS t_r04 (id INTEGER)")


def _drop(db):
    _APPLIED.append('drop')
    db.execute("DROP TABLE IF EXISTS t_r04")


def _registry():
    return [
        M.Migration(901, 'r04.add', _add, '建探针表'),
        M.Migration(902, 'r04.drop', _drop, '删探针表',
                    level=M.LEVEL_DESTRUCTIVE),
    ]


# ── P0：NOW() 扫描必须跳过引号内的 %s / NOW() ─────────────────

def test_replace_now_skips_quoted_literals():
    sql = ("UPDATE t SET updated_at=NOW(), tag='%s', note=\"NOW()\" "
           "WHERE id=%s AND ts=NOW()")
    out, params = _replace_now(sql, (123,))
    assert "'%s'" in out and '"NOW()"' in out, out
    assert out.count('?') == 3, out
    assert len(params) == 3, params
    assert params[1] == 123, params


def test_write_with_now_and_literal_percent_s_updates_matching_row(tmp_path):
    db = Database({'type': 'sqlite', 'path': str(tmp_path / 'now.db')})
    db.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, updated_at TEXT, tag TEXT)")
    db.execute("INSERT INTO t (id, tag) VALUES (%s, %s)", (1, 'old'))
    n = db.execute("UPDATE t SET updated_at=NOW(), tag='%s' WHERE id=%s", (1,))
    row = db.query_one("SELECT updated_at, tag FROM t WHERE id=%s", (1,))
    assert n == 1, (n, row)
    assert row['tag'] == '%s', row
    assert row['updated_at'], row


# ── P0：SQLite 身份列重建失败必须整段回滚 ─────────────────────

def test_sqlite_identity_rebuild_rolls_back_on_rename_failure(tmp_path, monkeypatch):
    path = str(tmp_path / 'rebuild.db')
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE t_id (id INTEGER PRIMARY KEY, openid BIGINT NOT NULL, name TEXT)")
    con.executemany(
        "INSERT INTO t_id (openid, name) VALUES (?, ?)",
        [('12345678901234567890', 'a'), ('12345678901234567891', 'b')])
    con.commit()
    con.close()

    db = Database({'type': 'sqlite', 'path': path})
    real_execute = db.execute

    def fail_rename(sql, params=None):
        if str(sql).startswith('ALTER TABLE t_id__idtype_new RENAME TO'):
            raise RuntimeError('模拟改名失败')
        return real_execute(sql, params)

    monkeypatch.setattr(db, 'execute', fail_rename)
    with pytest.raises(RuntimeError, match='模拟改名失败'):
        S._rebuild_sqlite_text_column(db, 't_id', 'openid')

    db.refresh_schema_snapshot()
    assert db.table_exists('t_id') is True, '失败后原表必须还在'
    assert db.count('SELECT COUNT(*) FROM t_id') == 2, '失败后数据行数不变'
    assert not db.table_exists('t_id__idtype_old'), '回滚后不能残留旧表'
    assert not db.table_exists('t_id__idtype_new'), '回滚后不能残留新表'


# ── P1：损坏源库的恢复前留档不能被 quick_check 卡住 ────────────

def test_recovery_keeps_unverified_archive_and_attempts_on_corrupt_source(
        tmp_path, monkeypatch):
    home = tmp_path / 'home'
    (home / 'data').mkdir(parents=True)
    path = home / 'data' / 'zcbot.db'
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    con.execute("INSERT INTO t (v) VALUES ('alive')")
    con.commit()
    con.close()

    monkeypatch.setattr(rc, 'get_config', lambda: {})

    def fake_verify(path, expect_bytes=None, sqlite_check=True):
        # 源库 quick_check 不通过时标准校验必然失败；关掉 sqlite 校验只核体积。
        if sqlite_check:
            return {'ok': False, 'kind': 'sqlite', 'note': 'quick_check 未通过: 模拟损坏'}
        return {'ok': True, 'kind': 'size', 'note': '体积核对通过'}

    monkeypatch.setattr(backup_mod, 'verify_backup', fake_verify)
    calls = []

    def fake_attempt(method, current, workdir):
        calls.append(method)
        return {'ok': False, 'path': '', 'note': '故意失败'}

    monkeypatch.setattr(rc, 'attempt', fake_attempt)
    report = rc.run_recovery(str(path), home=str(home), methods=['reindex'])
    assert calls == ['reindex'], report
    assert os.path.isfile(report['backup_path']), report
    assert '未验证' in (report['backup'].get('note') or ''), report


# ── P1：VACUUM INTO 失败时退化复制必须带上 WAL 中的提交 ─────────

def test_backup_snapshot_checkpoints_wal_when_vacuum_into_fails(tmp_path, monkeypatch):
    path = str(tmp_path / 'wal.db')
    con = sqlite3.connect(path)
    con.execute('PRAGMA journal_mode=WAL')
    con.execute("CREATE TABLE t (id INTEGER)")
    con.execute("INSERT INTO t VALUES (1)")
    con.commit()  # WAL 中的提交尚未 checkpoint；连接保持打开

    db = Database({'type': 'sqlite', 'path': path})
    real_execute = db.execute

    def fail_vacuum(sql, params=None):
        if str(sql).startswith('VACUUM INTO'):
            raise RuntimeError('模拟 VACUUM INTO 不可用')
        return real_execute(sql, params)

    monkeypatch.setattr(db, 'execute', fail_vacuum)
    snap = M.backup_snapshot(db, tag='wal')
    assert snap.get('ok') is True, snap
    check = sqlite3.connect(snap['path'])
    try:
        rows = check.execute('SELECT id FROM t').fetchall()
    finally:
        check.close()
        con.close()
    assert rows == [(1,)], rows


def test_destructive_migration_blocked_when_backup_fails(tmp_path, monkeypatch):
    db = Database({'type': 'sqlite', 'path': str(tmp_path / 'mig.db')})
    _APPLIED.clear()
    M.run_pending(db, _registry()[:1])  # 先建立账本
    _APPLIED.clear()

    monkeypatch.setattr(
        M, 'backup_snapshot',
        lambda *a, **k: {'ok': False, 'path': '', 'note': '模拟备份失败'})
    ctx = M.MigrationContext(source='cli', operator='ops', ticket='CHG-1',
                             allow_destructive=True, backup=True)
    report = M.run_pending(db, _registry(), ctx)
    assert report['ok'] is False, report
    assert any(b['version'] == 902 for b in report['blocked']), report
    assert _APPLIED == [], _APPLIED


# ── P1：账本丢失但库已被用过，不能按首次接管放行 destructive ───

def test_ledger_missing_with_core_tables_blocks_destructive(tmp_path):
    db = Database({'type': 'sqlite', 'path': str(tmp_path / 'wiped.db')})
    for name in _REQUIRED_TABLES:
        db.execute(f"CREATE TABLE IF NOT EXISTS {name} (id INTEGER PRIMARY KEY, v TEXT)")
    db.execute("INSERT INTO system_config (v) VALUES (%s)", ('seed',))
    db.execute("CREATE TABLE t_r04 (id INTEGER)")
    db.execute("INSERT INTO t_r04 VALUES (1)")
    _APPLIED.clear()

    report = M.run_pending(db, _registry()[1:])
    assert report['first_run'] is False, report
    assert report['ok'] is False, report
    assert any(b['version'] == 902 for b in report['blocked']), report
    assert '账本缺失' in report['blocked'][0]['reason'], report
    assert _APPLIED == [], _APPLIED
    assert db.count('SELECT COUNT(*) FROM t_r04') == 1, '有数据时不得删除行'


def test_backfilled_marker_with_data_blocks_destructive(tmp_path):
    """启动路径：标记缺失会被 auto_init 补写（带 evidence），同样不能放行 destructive。"""
    db = Database({'type': 'sqlite', 'path': str(tmp_path / 'backfilled.db')})
    for name in _REQUIRED_TABLES:
        db.execute(f"CREATE TABLE IF NOT EXISTS {name} (id INTEGER PRIMARY KEY, v TEXT)")
    db.execute("INSERT INTO system_config (v) VALUES (%s)", ('seed',))
    db.execute("CREATE TABLE t_r04 (id INTEGER)")
    db.execute("INSERT INTO t_r04 VALUES (1)")
    with open(integrity.marker_path(db), 'w', encoding='utf-8') as f:
        json.dump({'tables': list(_REQUIRED_TABLES),
                   'evidence': '库内已有业务数据（标记文件缺失）'}, f)
    _APPLIED.clear()

    report = M.run_pending(db, _registry()[1:])
    assert report['first_run'] is False, report
    assert any(b['version'] == 902 for b in report['blocked']), report
    assert _APPLIED == [], _APPLIED
    assert db.count('SELECT COUNT(*) FROM t_r04') == 1, '补写标记后仍不得删除数据'


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-q']))
