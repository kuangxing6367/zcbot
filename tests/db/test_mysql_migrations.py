"""真库上的迁移：完整跑一次、二次幂等、两进程并发触发。

账本与流水表都在测试库里，用例开始前清掉，会话结束时由 conftest 统一清理。
"""
import json
import os
import subprocess
import sys
from pathlib import Path

from _migration_fixture import TABLE, registry
from _migration_worker import PREFIX

from framework.database.migrations import MigrationContext, run_pending

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parents[1]


def _clean(db):
    for table in (TABLE, 'schema_migration_runs', 'schema_migrations'):
        db.execute(f'DROP TABLE IF EXISTS `{table}`')
    db.invalidate_schema_snapshot()


def _fields(raw_db, table):
    with raw_db.cursor() as cur:
        cur.execute(f'SHOW COLUMNS FROM `{table}`')
        return [row['Field'] for row in cur.fetchall()]


def test_full_migration_then_idempotent_second_run(db, raw_db, version):
    _clean(db)
    first = run_pending(db, registry(), MigrationContext(source='matrix'))
    assert first['ok'] is True, f'首次迁移失败: {first}'
    assert [x['version'] for x in first['applied']] == [1, 2]
    assert first['current'] == 2
    assert TABLE in db.all_table_names()
    fields = _fields(raw_db, TABLE)
    assert fields.count('b') == 1, f'b 列被重复添加: {fields}'

    second = run_pending(db, registry(), MigrationContext(source='matrix'))
    assert second['ok'] is True, f'二次迁移失败: {second}'
    assert second['applied'] == [], f'二次运行重复应用迁移: {second["applied"]}'
    assert second['skipped'] >= 2
    assert _fields(raw_db, TABLE).count('b') == 1
    assert db.count(f'SELECT COUNT(*) AS n FROM `{TABLE}`') == 0


def test_two_processes_concurrent_migration(db, version):
    """两个进程同时起：命名锁串行化，只有一方应用，另一方跳过且不超时。"""
    _clean(db)
    env = dict(os.environ)
    env['PYTHONPATH'] = os.pathsep.join(
        [str(_ROOT), str(_HERE), env.get('PYTHONPATH', '')])
    env['ZC_MATRIX_MIG_DELAY'] = '1.5'
    worker = str(_HERE / '_migration_worker.py')
    procs = [
        subprocess.Popen(
            [sys.executable, worker], env=env, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding='utf-8',
            errors='replace')
        for _ in range(2)
    ]
    reports = []
    for proc in procs:
        out, err = proc.communicate(timeout=45)
        assert proc.returncode == 0, (
            f'迁移子进程退出码 {proc.returncode}: stdout={out!r} stderr={err!r}')
        lines = [line for line in out.splitlines() if line.startswith(PREFIX)]
        assert lines, f'子进程没有产出报告: stdout={out!r} stderr={err!r}'
        reports.append(json.loads(lines[-1][len(PREFIX):]))

    assert all(r['ok'] for r in reports), f'并发迁移有失败: {reports}'
    assert all(not r['failed'] and not r['blocked'] for r in reports), reports
    applied = sorted(v for r in reports for v in r['applied'])
    assert applied == [1, 2], f'迁移被重复应用或漏应用: {applied}'
    assert max(r['elapsed_ms'] for r in reports) < 8000, (
        f'有进程卡到超过锁等待上限: {reports}')
    assert db.count(
        'SELECT COUNT(*) AS n FROM schema_migrations WHERE success = 1') == 2
