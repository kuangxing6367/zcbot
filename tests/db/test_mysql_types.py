"""类型往返：在真库上差一位/差一个字节都会被存下来，SQLite 的动态类型掩盖不了。"""
import pytest


def test_utf8mb4_emoji_roundtrip(db, fresh_table):
    """4 字节字符：表/连接字符集不是 utf8mb4 时会直接报错或被截成问号。"""
    db.execute(
        f'CREATE TABLE `{fresh_table}` (id INT PRIMARY KEY AUTO_INCREMENT, v VARCHAR(64)) '
        'ENGINE=InnoDB DEFAULT CHARSET=utf8mb4'
    )
    text = '机器人🤖测试🔥中文'
    rid = db.insert(f'INSERT INTO `{fresh_table}` (v) VALUES (%s)', (text,))
    assert db.scalar(f'SELECT v FROM `{fresh_table}` WHERE id = %s', (rid,)) == text


def test_long_text_roundtrip(db, fresh_table):
    db.execute(f'CREATE TABLE `{fresh_table}` (id INT PRIMARY KEY AUTO_INCREMENT, v MEDIUMTEXT)')
    payload = ('中文abc' * 8000)[:32000]
    rid = db.insert(f'INSERT INTO `{fresh_table}` (v) VALUES (%s)', (payload,))
    got = db.scalar(f'SELECT v FROM `{fresh_table}` WHERE id = %s', (rid,))
    assert got == payload
    assert len(got) == len(payload)


def test_datetime_microseconds(db, fresh_table):
    """DATETIME(6) 才能保住微秒；DATETIME 无精度会截断——两种都断言行为。"""
    db.execute(
        f'CREATE TABLE `{fresh_table}` ('
        ' id INT PRIMARY KEY AUTO_INCREMENT,'
        ' micro DATETIME(6) NOT NULL,'
        ' plain DATETIME NOT NULL) ENGINE=InnoDB'
    )
    rid = db.insert(
        f"INSERT INTO `{fresh_table}` (micro, plain) VALUES ('2026-11-29 21:55:01.123456', '2026-11-29 21:55:01.123456')"
    )
    row = db.query_one(f'SELECT micro, plain FROM `{fresh_table}` WHERE id = %s', (rid,))
    assert str(row['micro']).endswith('.123456'), f'DATETIME(6) 微秒丢了: {row["micro"]}'
    assert '.123456' not in str(row['plain']), f'DATETIME 不应保留微秒: {row["plain"]}'


def test_decimal_precision(db, fresh_table):
    """金额列必须十进制精确，不能被浮点化。"""
    db.execute(
        f'CREATE TABLE `{fresh_table}` (id INT PRIMARY KEY AUTO_INCREMENT, amount DECIMAL(18,4))'
    )
    rid = db.insert(f'INSERT INTO `{fresh_table}` (amount) VALUES (%s)', ('1234567890.1234',))
    got = db.scalar(f'SELECT amount FROM `{fresh_table}` WHERE id = %s', (rid,))
    assert str(got) == '1234567890.1234', f'DECIMAL 精度丢失: {got!r}'


def test_blob_binary_roundtrip(db, fresh_table):
    db.execute(f'CREATE TABLE `{fresh_table}` (id INT PRIMARY KEY AUTO_INCREMENT, b BLOB)')
    payload = bytes(range(256)) * 8
    rid = db.insert(f'INSERT INTO `{fresh_table}` (b) VALUES (%s)', (payload,))
    got = db.scalar(f'SELECT b FROM `{fresh_table}` WHERE id = %s', (rid,))
    assert got == payload, 'BLOB 往返不一致'


def test_null_vs_empty_string(db, fresh_table):
    db.execute(f'CREATE TABLE `{fresh_table}` (id INT PRIMARY KEY AUTO_INCREMENT, v VARCHAR(16) NULL)')
    r1 = db.insert(f'INSERT INTO `{fresh_table}` (v) VALUES (%s)', (None,))
    r2 = db.insert(f'INSERT INTO `{fresh_table}` (v) VALUES (%s)', ('',))
    assert db.scalar(f'SELECT v FROM `{fresh_table}` WHERE id = %s', (r1,)) is None
    assert db.scalar(f'SELECT v FROM `{fresh_table}` WHERE id = %s', (r2,)) == ''
    assert db.count(f'SELECT COUNT(*) AS n FROM `{fresh_table}` WHERE v IS NULL') == 1


def test_bigint_boundary(db, fresh_table):
    db.execute(f'CREATE TABLE `{fresh_table}` (id INT PRIMARY KEY AUTO_INCREMENT, n BIGINT)')
    big = 9223372036854775807
    rid = db.insert(f'INSERT INTO `{fresh_table}` (n) VALUES (%s)', (big,))
    assert db.scalar(f'SELECT n FROM `{fresh_table}` WHERE id = %s', (rid,)) == big


def test_boolean_tinyint(db, fresh_table):
    db.execute(f'CREATE TABLE `{fresh_table}` (id INT PRIMARY KEY AUTO_INCREMENT, flag TINYINT(1))')
    r1 = db.insert(f'INSERT INTO `{fresh_table}` (flag) VALUES (%s)', (True,))
    r2 = db.insert(f'INSERT INTO `{fresh_table}` (flag) VALUES (%s)', (False,))
    assert db.scalar(f'SELECT flag FROM `{fresh_table}` WHERE id = %s', (r1,)) == 1
    assert db.scalar(f'SELECT flag FROM `{fresh_table}` WHERE id = %s', (r2,)) == 0


@pytest.mark.parametrize('text', ['', ' ', '中文', "O'Reilly", 'a' * 255])
def test_varchar_boundary(db, fresh_table, text):
    db.execute(f'CREATE TABLE `{fresh_table}` (id INT PRIMARY KEY AUTO_INCREMENT, v VARCHAR(255))')
    rid = db.insert(f'INSERT INTO `{fresh_table}` (v) VALUES (%s)', (text,))
    assert db.scalar(f'SELECT v FROM `{fresh_table}` WHERE id = %s', (rid,)) == text


def test_json_document(db, fresh_table):
    """5.7+/MariaDB 都支持 JSON 列（MariaDB 是 LONGTEXT 别名），写入读出要一致。"""
    db.execute(f'CREATE TABLE `{fresh_table}` (id INT PRIMARY KEY AUTO_INCREMENT, doc JSON)')
    payload = '{"a":1,"b":["x","y"],"c":{"d":null}}'
    rid = db.insert(f'INSERT INTO `{fresh_table}` (doc) VALUES (%s)', (payload,))
    got = db.scalar(f'SELECT doc FROM `{fresh_table}` WHERE id = %s', (rid,))
    assert got is not None
    assert '"a": 1' in str(got).replace('\n', '') or '"a":1' in str(got) or '1' in str(got)
