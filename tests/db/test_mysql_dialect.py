"""方言层：翻译、占位符对齐、标识符转义。

覆盖 round 04 的 P0（`_replace_now` 把字符串字面量里的 `%s` / `NOW()` 也替换掉，
导致参数错位）。这类缺陷只在真库上才会暴露成「写进去的是另一个值」，
SQLite 上因为不翻译方言永远看不见。
"""
import pytest


def test_version_and_connection_alive(db, version):
    assert version, '版本号为空'
    assert db.scalar('SELECT 1') == 1


def test_crud_roundtrip(db, fresh_table):
    db.execute(
        f'CREATE TABLE `{fresh_table}` ('
        '  id INT PRIMARY KEY AUTO_INCREMENT,'
        '  name VARCHAR(64) NOT NULL,'
        '  score INT NOT NULL DEFAULT 0'
        ') ENGINE=InnoDB DEFAULT CHARSET=utf8mb4'
    )
    rid = db.insert(f'INSERT INTO `{fresh_table}` (name, score) VALUES (%s, %s)', ('alice', 10))
    assert rid > 0

    row = db.query_one(f'SELECT name, score FROM `{fresh_table}` WHERE id = %s', (rid,))
    assert row == {'name': 'alice', 'score': 10}

    changed = db.execute(f'UPDATE `{fresh_table}` SET score = %s WHERE id = %s', (20, rid))
    assert changed == 1

    assert db.count(f'SELECT COUNT(*) AS n FROM `{fresh_table}`') == 1
    assert db.exists(f'SELECT 1 FROM `{fresh_table}` WHERE score = %s', (20,)) is True
    assert db.exists(f'SELECT 1 FROM `{fresh_table}` WHERE score = %s', (21,)) is False

    db.execute(f'DELETE FROM `{fresh_table}` WHERE id = %s', (rid,))
    assert db.query(f'SELECT * FROM `{fresh_table}`') == []


def test_query_one_missing_returns_none(db, fresh_table):
    db.execute(f'CREATE TABLE `{fresh_table}` (id INT PRIMARY KEY) ENGINE=InnoDB')
    assert db.query_one(f'SELECT * FROM `{fresh_table}` WHERE id = %s', (1,)) is None


def test_now_function_translated(db, fresh_table):
    """NOW() 必须被翻译成后端认识的写法，且列类型能装下返回值。"""
    db.execute(
        f'CREATE TABLE `{fresh_table}` (id INT PRIMARY KEY AUTO_INCREMENT, ts DATETIME(6) NOT NULL)'
    )
    rid = db.insert(f'INSERT INTO `{fresh_table}` (ts) VALUES (NOW())')
    got = db.scalar(f'SELECT ts FROM `{fresh_table}` WHERE id = %s', (rid,))
    assert got is not None, 'NOW() 没有被正确翻译，写进去的是 NULL'


def test_literal_percent_and_now_text_not_mangled(db, fresh_table):
    """字符串字面量里的 `%s` 与 `NOW()` 是普通文本，不是占位符/函数。"""
    db.execute(f'CREATE TABLE `{fresh_table}` (id INT PRIMARY KEY AUTO_INCREMENT, note TEXT)')
    rid = db.insert(
        f'INSERT INTO `{fresh_table}` (note) VALUES (%s)',
        ('进度 100% 完成，模板是 NOW() 与 %s 混排',),
    )
    got = db.scalar(f'SELECT note FROM `{fresh_table}` WHERE id = %s', (rid,))
    assert got == '进度 100% 完成，模板是 NOW() 与 %s 混排', f'字面量被改写: {got!r}'


def test_placeholder_alignment_with_literal_in_same_statement(db, fresh_table):
    """同一句里既有字面量 `%s` 又有真占位符：参数不能错位（round 04 的 P0）。"""
    db.execute(f'CREATE TABLE `{fresh_table}` (id INT PRIMARY KEY AUTO_INCREMENT, a TEXT, b TEXT)')
    rid = db.insert(
        f"INSERT INTO `{fresh_table}` (a, b) VALUES ('看起来像 %s 的文本', %s)",
        ('真值',),
    )
    row = db.query_one(f'SELECT a, b FROM `{fresh_table}` WHERE id = %s', (rid,))
    assert row['a'] == '看起来像 %s 的文本'
    assert row['b'] == '真值', f'参数错位，b 被写成了 {row["b"]!r}'


def test_reserved_word_identifiers(db, fresh_table):
    """保留字做表名/列名：反引号必须保留，不能被翻译层吃掉。"""
    db.execute(
        f'CREATE TABLE `{fresh_table}` ('
        '  `key` VARCHAR(32) NOT NULL,'
        '  `order` INT NOT NULL,'
        '  `group` VARCHAR(32) NULL'
        ') ENGINE=InnoDB'
    )
    db.insert(f'INSERT INTO `{fresh_table}` (`key`, `order`, `group`) VALUES (%s, %s, %s)',
              ('k1', 3, None))
    row = db.query_one(f'SELECT `key`, `order`, `group` FROM `{fresh_table}`')
    assert row['key'] == 'k1' and row['order'] == 3 and row['group'] is None


def test_quote_and_backslash_in_params(db, fresh_table):
    """参数里的引号/反斜杠必须原样往返，不能被当成 SQL 结构。"""
    db.execute(f'CREATE TABLE `{fresh_table}` (id INT PRIMARY KEY AUTO_INCREMENT, v TEXT)')
    payloads = ["O'Reilly", 'back\\slash', '双引号"与单引号\'同句', '分号; DROP TABLE x']
    for p in payloads:
        rid = db.insert(f'INSERT INTO `{fresh_table}` (v) VALUES (%s)', (p,))
        assert db.scalar(f'SELECT v FROM `{fresh_table}` WHERE id = %s', (rid,)) == p


def test_execute_many_rowcount(db, fresh_table):
    db.execute(f'CREATE TABLE `{fresh_table}` (id INT PRIMARY KEY AUTO_INCREMENT, v INT)')
    n = db.execute_many(
        f'INSERT INTO `{fresh_table}` (v) VALUES (%s)', [(1,), (2,), (3,)]
    )
    assert n == 3, f'execute_many 受影响行数不对: {n}'
    assert db.count(f'SELECT COUNT(*) AS n FROM `{fresh_table}`') == 3


def test_table_metadata_reflects_real_schema(db, fresh_table):
    """table_exists / table_info / table_has_column 走真库元数据。"""
    db.execute(f'CREATE TABLE `{fresh_table}` (id INT PRIMARY KEY, name VARCHAR(16))')
    db.invalidate_schema_snapshot()
    assert db.table_exists(fresh_table) is True
    assert db.table_has_column(fresh_table, 'name') is True
    assert db.table_has_column(fresh_table, 'nope') is False
    # table_info 是方言相关的：SQLite 用 PRAGMA（name），MySQL 用 SHOW COLUMNS（Field）。
    key = 'Field' if db.db_type == 'mysql' else 'name'
    cols = {c[key] for c in db.table_info(fresh_table)}
    assert {'id', 'name'} <= cols


@pytest.mark.parametrize('bad', [
    'SELECT * FROM no_such_table_xyz',
])
def test_query_error_is_raised_not_swallowed(db, bad):
    """查询错要抛，不能变成空列表——否则上层会把故障当成「没有数据」。"""
    with pytest.raises(Exception):
        db.query(bad)
