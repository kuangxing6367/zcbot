"""迁移并发用例的子进程入口：一个进程跑一次 run_pending，把报告打成 JSON。

PYTHONPATH 由调用方（test_mysql_migrations.py）设置，本模块不依赖 pytest fixture。
"""
import json
import sys

from _dsn import db_config
from _migration_fixture import registry

from framework.database.db import Database
from framework.database.migrations import MigrationContext, run_pending

PREFIX = 'ZC_MATRIX_REPORT='


def main():
    db = Database(db_config())
    try:
        report = run_pending(
            db, registry(), MigrationContext(source='matrix-concurrent'),
            lock_timeout=8)
        payload = {
            'ok': bool(report['ok']),
            'applied': [x['version'] for x in report['applied']],
            'failed': report['failed'],
            'blocked': report['blocked'],
            'elapsed_ms': report['elapsed_ms'],
        }
    finally:
        db.shutdown()
    print(PREFIX + json.dumps(payload, ensure_ascii=False), flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
