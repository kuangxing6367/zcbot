"""事务语义：pin、提交/回滚、嵌套、事务内 close()。

MySQL 与 SQLite 的事务模型差异最大，也是最容易写出「看起来成功、其实没落库」
或者「回滚把外层也撤了」的地方。这里的每条用例都对应过一次真实修复。
"""
import pytest


@pytest.fixture
def tx_table(db, request):
    name = 'zc_tx_' + request.node.name.replace('[', '_').replace(']', '')[:36].lower()
    db.execute(f'DROP TABLE IF EXISTS `{name}`')
    db.execute(f'CREATE TABLE `{name}` (id INT PRIMARY KEY AUTO_INCREMENT, v INT NOT NULL) ENGINE=InnoDB')
    yield name
    db.execute(f'DROP TABLE IF EXISTS `{name}`')


def test_commit_persists(db, tx_table):
    with db.transaction():
        db.insert(f'INSERT INTO `{tx_table}` (v) VALUES (%s)', (1,))
    assert db.count(f'SELECT COUNT(*) AS n FROM `{tx_table}`') == 1


def test_rollback_discards(db, tx_table):
    with pytest.raises(RuntimeError):
        with db.transaction():
            db.insert(f'INSERT INTO `{tx_table}` (v) VALUES (%s)', (2,))
            raise RuntimeError('boom')
    assert db.count(f'SELECT COUNT(*) AS n FROM `{tx_table}`') == 0, '回滚后仍有数据'


def test_nested_error_keeps_all_writes_on_same_transaction(db, tx_table):
    """嵌套事务是扁平复用：内层异常不回滚，外层写入必须保住且一起提交。

    这与 tests/db_conformance/test_transaction_regressions.py 的既有契约一致，
    不是 savepoint 语义；MySQL 下额外验证内外两层确实落在同一连接上。
    """
    ids = []
    with db.transaction():
        db.insert(f'INSERT INTO `{tx_table}` (v) VALUES (%s)', (10,))
        try:
            with db.transaction():
                db.insert(f'INSERT INTO `{tx_table}` (v) VALUES (%s)', (11,))
                ids.append(db.scalar('SELECT CONNECTION_ID()'))
                raise RuntimeError('inner')
        except RuntimeError:
            pass
        ids.append(db.scalar('SELECT CONNECTION_ID()'))
        db.insert(f'INSERT INTO `{tx_table}` (v) VALUES (%s)', (12,))
    vals = sorted(r['v'] for r in db.query(f'SELECT v FROM `{tx_table}`'))
    assert vals == [10, 11, 12], f'嵌套事务写入丢失或被提前提交: {vals}'
    assert len(set(ids)) == 1, f'嵌套事务发生连接漂移: {ids}'


def test_close_inside_transaction_does_not_kill_pinned_connection(db, tx_table):
    """事务里调 db.close() 不能把已 pin 的连接关掉（round 02 的修复）。"""
    with db.transaction():
        db.insert(f'INSERT INTO `{tx_table}` (v) VALUES (%s)', (20,))
        db.close()
        db.insert(f'INSERT INTO `{tx_table}` (v) VALUES (%s)', (21,))
    vals = sorted(r['v'] for r in db.query(f'SELECT v FROM `{tx_table}`'))
    assert vals == [20, 21]


def test_transaction_uses_same_connection(db, tx_table):
    """事务内两次插入必须落在同一连接上，否则「一起成功/一起失败」不成立。"""
    ids = []
    with db.transaction() as conn:
        cid = db.scalar('SELECT CONNECTION_ID()')
        db.insert(f'INSERT INTO `{tx_table}` (v) VALUES (%s)', (30,))
        ids.append(db.scalar('SELECT CONNECTION_ID()'))
        db.insert(f'INSERT INTO `{tx_table}` (v) VALUES (%s)', (31,))
        ids.append(db.scalar('SELECT CONNECTION_ID()'))
    assert ids == [cid, cid], f'事务内连接发生漂移: {cid} vs {ids}'


def test_rollback_after_ddl_failure_keeps_consistency(db, tx_table):
    """事务里语句报错后连接必须可用（不能留下半开事务）。"""
    try:
        with db.transaction():
            db.insert(f'INSERT INTO `{tx_table}` (v) VALUES (%s)', (40,))
            db.execute('INSERT INTO no_such_table_xyz (v) VALUES (1)')
    except Exception:
        pass
    assert db.scalar('SELECT 1') == 1, '回滚后连接不可用'
    db.insert(f'INSERT INTO `{tx_table}` (v) VALUES (%s)', (41,))
    assert db.count(f'SELECT COUNT(*) AS n FROM `{tx_table}` WHERE v = 41') == 1
