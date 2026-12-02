"""回归：同一 handler 注册多条命令时触发词不能静默失效。

commands 表以 (plugin_name, handler) 为唯一键，逐条 UPSERT 会让后一条覆盖
前一条的 pattern。框架在落库前按 handler 合并，额外 pattern 收进 alias
（alias 参与路由匹配），保证所有触发词都可用。
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from framework.loader.base import PluginLoader
from tests.test_db_regression import _new_db


def _cmd(pattern, handler_name, alias=None):
    return {
        'plugin_name': 'demo', 'pattern': pattern, 'alias': alias,
        'description': '', 'priority': 50, 'handler_name': handler_name,
        'is_dynamic': 0, 'require_level': '', 'require_perm': '',
    }


def _loader(db):
    loader = PluginLoader.__new__(PluginLoader)
    loader.db = db
    loader._cmd_has_perm_col = True
    return loader


def test_same_handler_patterns_merge_into_alias(tmp_path):
    db = _new_db(tmp_path / 'dup.db')
    loader = _loader(db)

    loader._sync_commands('demo', [
        _cmd('/foo', 'shared'),
        _cmd('/bar', 'shared'),
    ])

    rows = db.query('SELECT pattern, alias, handler FROM commands ORDER BY id')
    assert len(rows) == 1, rows
    assert rows[0]['pattern'] == '/foo'
    assert rows[0]['handler'] == 'shared'
    assert '/bar' in (rows[0]['alias'] or ''), rows


def test_existing_alias_is_preserved(tmp_path):
    db = _new_db(tmp_path / 'alias.db')
    loader = _loader(db)

    loader._sync_commands('demo', [
        _cmd('/foo', 'shared', alias='/f,/fo'),
        _cmd('/bar', 'shared'),
    ])

    row = db.query_one('SELECT alias FROM commands')
    aliases = [a.strip() for a in (row['alias'] or '').split(',')]
    assert '/f' in aliases and '/fo' in aliases and '/bar' in aliases, row


def test_three_patterns_all_registered(tmp_path):
    db = _new_db(tmp_path / 'three.db')
    loader = _loader(db)

    loader._sync_commands('demo', [
        _cmd('/a', 'h'), _cmd('/b', 'h'), _cmd('/c', 'h'),
    ])

    row = db.query_one('SELECT pattern, alias FROM commands')
    assert row['pattern'] == '/a'
    for p in ('/b', '/c'):
        assert p in (row['alias'] or ''), row


def test_regex_extra_pattern_keeps_own_row(tmp_path):
    db = _new_db(tmp_path / 'regex.db')
    loader = _loader(db)

    loader._sync_commands('demo', [
        _cmd('/foo', 'h'),
        _cmd(r'^/bar\s+(.+)$', 'h'),
    ])

    rows = db.query('SELECT pattern, alias, handler FROM commands ORDER BY id')
    assert len(rows) == 2, rows
    assert rows[0]['pattern'] == '/foo'
    assert rows[0]['handler'] == 'h'
    assert rows[1]['pattern'] == r'^/bar\s+(.+)$'
    assert rows[1]['handler'] == 'h#2'
    assert r'^/bar\s+(.+)$' not in (rows[0]['alias'] or '')


def test_regex_split_avoids_existing_handler_name(tmp_path):
    db = _new_db(tmp_path / 'regex_collision.db')
    loader = _loader(db)

    loader._sync_commands('demo', [
        _cmd('/foo', 'h'),
        _cmd('/h2', 'h#2'),
        _cmd(r'^/bar$', 'h'),
    ])

    rows = db.query('SELECT pattern, handler FROM commands ORDER BY id')
    assert len(rows) == 3, rows
    assert {r['handler'] for r in rows} == {'h', 'h#2', 'h#3'}


def test_different_handlers_are_not_merged(tmp_path):
    db = _new_db(tmp_path / 'distinct.db')
    loader = _loader(db)

    loader._sync_commands('demo', [
        _cmd('/foo', 'h1'), _cmd('/bar', 'h2'),
    ])

    rows = db.query('SELECT pattern, handler FROM commands ORDER BY id')
    assert len(rows) == 2, rows
    assert {r['pattern'] for r in rows} == {'/foo', '/bar'}


def test_alias_from_merge_is_matchable_by_router():
    """合并进 alias 的触发词必须能被路由真正匹配到。"""
    from framework.messaging.router_match import RouterMatchMixin

    m = RouterMatchMixin._match_simple('/bar', '/bar arg')
    assert m is not None
    assert m.group(0) == '/bar arg'
    assert m.group(1) == 'arg'
