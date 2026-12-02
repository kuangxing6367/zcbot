"""插件 ctx.db 只读代理与 db_transaction 回归测试。"""
import asyncio
import os
import tempfile
import types

from framework.ctx.base import PluginContext
from framework.database.db import Database


def _ctx(tmp_dir):
    db = Database({'type': 'sqlite', 'path': os.path.join(tmp_dir, 'api.db'), 'name': 't'})
    db.execute('CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)')
    ctx = PluginContext('db_api_demo', types.SimpleNamespace(db=db))
    return ctx, db


def test_ctx_db_proxy_hides_lifecycle_methods():
    ctx, db = _ctx(tempfile.mkdtemp())
    assert ctx.db is not db
    for name in ('close', 'shutdown', 'get_connection', '_db'):
        assert not hasattr(ctx.db, name), name

    ctx.db.execute('INSERT INTO t (v) VALUES (%s)', ('a',))
    assert ctx.db.query('SELECT * FROM t')[0]['v'] == 'a'
    assert ctx.db.count('SELECT COUNT(*) FROM t') == 1
    assert ctx.db.scalar('SELECT v FROM t LIMIT 1') == 'a'
    assert ctx.db.exists('SELECT * FROM t LIMIT 1') is True
    assert isinstance(ctx.db.pool_status, dict)
    db.shutdown()


def test_ctx_db_transaction_commits_and_rolls_back():
    ctx, db = _ctx(tempfile.mkdtemp())
    with ctx.db_transaction():
        ctx.db_execute('INSERT INTO t (v) VALUES (%s)', ('commit',))
    assert len(ctx.db.query('SELECT * FROM t')) == 1

    try:
        with ctx.db.transaction():
            ctx.db.execute('INSERT INTO t (v) VALUES (%s)', ('rollback',))
            raise RuntimeError('force rollback')
    except RuntimeError:
        pass
    assert len(ctx.db.query('SELECT * FROM t')) == 1
    assert ctx.db.query_one('SELECT * FROM t')['v'] == 'commit'
    db.shutdown()


def test_ctx_db_async_proxy_methods():
    ctx, db = _ctx(tempfile.mkdtemp())

    async def run():
        await ctx.db.execute_async('INSERT INTO t (v) VALUES (%s)', ('async',))
        rows = await ctx.db.query_async('SELECT * FROM t')
        return rows

    rows = asyncio.run(run())
    assert rows[0]['v'] == 'async'
    db.shutdown()
