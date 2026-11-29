"""迁移矩阵用的注册表。

迁移体必须定义在模块级：migrations.checksum_of() 用 inspect.getsource 取源码，
两个并发进程要算出同样的校验和，才能验证「第二进程不重复应用」。
"""
import os
import time

from framework.database import migrations as M

TABLE = 'zc_migration_matrix'


def apply_create(db):
    # 并发用例设这个变量，把持锁时间拉长到足以让另一个进程真的走到 GET_LOCK 等待。
    delay = float(os.environ.get('ZC_MATRIX_MIG_DELAY', '0') or 0)
    if delay:
        time.sleep(delay)
    db.execute(
        'CREATE TABLE IF NOT EXISTS `zc_migration_matrix` ('
        ' id INT PRIMARY KEY AUTO_INCREMENT,'
        ' a INT NOT NULL DEFAULT 0,'
        ' b VARCHAR(32) NULL'
        ') ENGINE=InnoDB DEFAULT CHARSET=utf8mb4')


def apply_add_b(db):
    # MySQL 5.7 不支持 ADD COLUMN IF NOT EXISTS，按信息结构判断再改。
    if not db.table_has_column(TABLE, 'b'):
        db.execute(f'ALTER TABLE `{TABLE}` ADD COLUMN b VARCHAR(32) NULL')


def registry():
    return [
        M.Migration(1, 'matrix.create', apply_create, '建矩阵验证表'),
        M.Migration(2, 'matrix.add_b', apply_add_b, '幂等加列 b'),
    ]
