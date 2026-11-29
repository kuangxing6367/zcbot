"""真实 MySQL / MariaDB 上的数据库层测试。

只在显式开启时运行：没有 ZC_DB_MATRIX=1 就整目录跳过，因此 `pytest` 全量跑
不会因为它们变红或变慢。由 tools/db_matrix/run_matrix.sh 负责
「起一个实例 → 建库 → 跑本目录 → 停实例」，一次只起一个版本（机器内存有限）。

为什么必须有这层：现有 tests/ 里的数据库用例全跑在 SQLite 上，
framework/database 中 MySQL 专属的分支（连接池、重连、方言翻译、事务 pin、
行锁与死锁）在 CI 里从来没有被真实执行过。

本 conftest 只负责测试环境问题：建库（幂等）、为每个用例提供干净的临时表、
会话结束时清理本次运行新建的表。绝不 DROP 整个库——同一个库可能被别的东西用。
"""
import os
import re

import pytest
from _dsn import db_config, raw_connect

from framework.database.db import Database

ENABLED = os.environ.get('ZC_DB_MATRIX') == '1'


def pytest_collection_modifyitems(config, items):
    """未开启矩阵时把本目录用例整体标 skip，避免它们去连一个不存在的端口。"""
    if ENABLED:
        return
    skip = pytest.mark.skip(
        reason='未设置 ZC_DB_MATRIX=1（由 tools/db_matrix/run_matrix.sh 设置）')
    for item in items:
        path = str(getattr(item, 'path', item.fspath)).replace('\\', '/')
        if '/tests/db/' in path:
            item.add_marker(skip)


def _safe_name(name: str) -> str:
    """库名/表名只允许标识符字符，避免拼 DDL 时被环境变量注入。"""
    if not re.fullmatch(r'[A-Za-z0-9_]+', str(name)):
        raise ValueError(f'非法的数据库/表名: {name!r}')
    return str(name)


def _table_names(cfg: dict) -> set:
    conn = raw_connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                'SELECT table_name AS tbl FROM information_schema.tables '
                'WHERE table_schema = %s', (cfg['database'],))
            return {row['tbl'] for row in cur.fetchall()}
    finally:
        conn.close()


@pytest.fixture(scope='session')
def db_cfg():
    return db_config()


@pytest.fixture(scope='session')
def db_env(db_cfg):
    """建库并记住运行前已有的表；会话结束只删新表，不 DROP 库。"""
    if not ENABLED:
        pytest.skip('未设置 ZC_DB_MATRIX=1')
    name = _safe_name(db_cfg['database'])
    conn = raw_connect(with_database=False)
    try:
        with conn.cursor() as cur:
            cur.execute(
                f'CREATE DATABASE IF NOT EXISTS `{name}` '
                'CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci')
    finally:
        conn.close()
    before = _table_names(db_cfg)
    yield before
    # 只清理本次运行新建的表；已有表一律不碰。
    leftovers = sorted(_table_names(db_cfg) - before)
    if not leftovers:
        return
    conn = raw_connect()
    try:
        with conn.cursor() as cur:
            for table in leftovers:
                cur.execute(f'DROP TABLE IF EXISTS `{_safe_name(table)}`')
    finally:
        conn.close()


@pytest.fixture(scope='session')
def db(db_cfg, db_env):
    """整轮共用一个 Database 实例（连池也在其中）。"""
    inst = Database(db_cfg)
    try:
        yield inst
    finally:
        inst.shutdown()


@pytest.fixture
def isolated_db(db_cfg, db_env):
    """需要 shutdown()/池干扰的用例用独立实例，避免污染会话级 db。"""
    inst = Database(db_cfg)
    try:
        yield inst
    finally:
        try:
            inst.shutdown()
        except Exception:
            pass


@pytest.fixture
def raw_db(db_cfg, db_env):
    """一条绕过连接池的裸连接，用完关闭。用于死锁/并发/杀连接类用例。"""
    conn = raw_connect()
    try:
        yield conn
    finally:
        try:
            conn.close()
        except Exception:
            pass


@pytest.fixture
def fresh_table(db, request):
    """建一张一次性表，用完删掉；表名带用例名后缀，避免互相踩。"""
    name = 'zc_t_' + re.sub(r'[^A-Za-z0-9_]', '_',
                            request.node.name)[:48].lower()
    db.execute(f'DROP TABLE IF EXISTS `{name}`')
    yield name
    try:
        db.execute(f'DROP TABLE IF EXISTS `{name}`')
    except Exception:
        pass


@pytest.fixture
def version(db):
    return str(db.scalar('SELECT VERSION()'))
