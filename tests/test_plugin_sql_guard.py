"""插件 SQL 边界回归：核心表禁止破坏性写，插件自有表不受限。"""
import pytest

from framework.security.sql_guard import (
    CORE_TABLES,
    PluginSQLError,
    check_plugin_sql,
)


@pytest.mark.parametrize('sql', [
    'DROP TABLE users',
    'DELETE FROM commands',
    'UPDATE users SET role="admin"',
    'ALTER TABLE perm_groups ADD COLUMN x TEXT',
    'TRUNCATE TABLE audit_logs',
    'DELETE FROM users WHERE id=1',  # 即便有 WHERE 也不许删核心表
    '/* c */ DROP TABLE plugins',
])
def test_core_tables_blocked(sql):
    with pytest.raises(PluginSQLError):
        check_plugin_sql(sql, 'evil-plugin')


@pytest.mark.parametrize('sql', [
    'SELECT * FROM users',
    'SELECT count(*) FROM commands',
    'INSERT INTO plugin_configs (plugin_name, config_key) VALUES (%s, %s)',
    'DELETE FROM my_plugin_notes WHERE id=%s',
    'UPDATE my_plugin_state SET v=%s',
    'CREATE TABLE IF NOT EXISTS my_plugin_notes (id INTEGER)',
    'DELETE FROM users_log_archive',  # 名字含 users 但不是核心表
])
def test_allowed_statements(sql):
    assert check_plugin_sql(sql, 'good-plugin') == sql


def test_unparsable_destructive_is_fail_closed():
    with pytest.raises(PluginSQLError):
        check_plugin_sql('DELETE', 'evil-plugin')


def test_core_table_list_covers_schema_tables():
    for name in ('users', 'groups_info', 'commands', 'tasks',
                 'plugin_configs', 'perm_groups', 'schema_migrations'):
        assert name in CORE_TABLES
