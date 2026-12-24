"""MySQL 严格模式建表兼容性：TEXT 列不能带字面默认值（错误 1101）。

MySQL 5.7+ 严格模式下，BLOB/TEXT/GEOMETRY/JSON 列不允许字面 DEFAULT，
否则 CREATE TABLE 报 (1101, "... can't have a default value")。
扩展表 DDL 由 SQLite/MySQL 共用，故必须去掉 TEXT 列的字面默认值，
由应用层在 INSERT 时显式提供（四条写入路径均已显式给出）。
"""
import re

from framework.database import integrity, schema


def _capture_mysql_ddls(monkeypatch):
    ddls = []

    class FakeDatabase:
        db_type = 'mysql'
        config = {'repair_missing_tables': True}

        def execute(self, sql, params=None):
            ddls.append(sql)

    db = FakeDatabase()
    monkeypatch.setattr(integrity, 'may_create', lambda *a, **k: True)
    monkeypatch.setattr(integrity, 'record_tables', lambda *a, **k: None)
    monkeypatch.setattr(schema, 'run_migrations', lambda *a, **k: None)
    monkeypatch.setattr('framework.database.init_db.missing_required_tables',
                        lambda *a, **k: [])
    schema._auto_create_tables(db)
    return ddls


def test_no_text_column_has_literal_default(monkeypatch):
    """所有扩展表 DDL 中 TEXT 列都不得带字面 DEFAULT（MySQL 1101）。"""
    ddls = _capture_mysql_ddls(monkeypatch)
    assert ddls, '未捕获到任何建表 DDL'
    pattern = re.compile(r'\b(?:TEXT|LONGTEXT|MEDIUMTEXT|TINYTEXT|BLOB|JSON)\b'
                         r'[^,\n]*?\bDEFAULT\s+[\'"]', re.IGNORECASE)
    for ddl in ddls:
        hits = [line.strip() for line in ddl.splitlines() if pattern.search(line)]
        assert not hits, f'TEXT 列带字面默认值，MySQL 严格模式会报 1101: {hits}'


def test_mysql_critical_text_columns_are_not_null_no_default(monkeypatch):
    """历史上报错的三列：workflows.nodes / media_messages.detail / webchat_messages.content。"""
    ddls = _capture_mysql_ddls(monkeypatch)
    joined = '\n'.join(ddls)
    for table, col in (('workflows', 'nodes'),
                       ('media_messages', 'detail'),
                       ('webchat_messages', 'content')):
        m = re.search(rf'CREATE TABLE IF NOT EXISTS {table}\b.*?\n\s*\)',
                      joined, re.IGNORECASE | re.DOTALL)
        assert m, f'缺少 {table} 建表 DDL'
        line = next((ln.strip() for ln in m.group(0).splitlines()
                     if re.match(rf'\s*{col}\b', ln)), '')
        assert 'TEXT' in line.upper(), f'{table}.{col} 应为 TEXT: {line}'
        assert 'NOT NULL' in line.upper(), f'{table}.{col} 应为 NOT NULL: {line}'
        assert 'DEFAULT' not in line.upper(), f'{table}.{col} 不应带 DEFAULT: {line}'
