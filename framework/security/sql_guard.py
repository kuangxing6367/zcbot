"""插件 SQL 边界：核心表不可破坏，畸形与多语句一律拒。

背景：``ctx.db`` 是通用 SQL 接口，插件可以 ``DROP TABLE users``、
``DELETE FROM commands`` 直接摧毁框架状态，也可以用拼接畸形语句、多语句
注入绕开纯模式匹配。本模块三层校验：

1. 词法层：自己切 token。未闭合引号/块注释/方括号、控制字符、空语句直接拒；
   分号切出的第二条语句直接拒（``executescript`` 逐条校验）。
2. 语义层：定位主动词与目标表。破坏性动词命中 ``CORE_TABLES`` 即拒；
   认不出的动词、解析不出的目标表 fail-closed。
3. 引擎层：把语句交给真实 SQLite 引擎 ``EXPLAIN`` 编译一遍，语法畸形当场
   暴露（``DELETE FROM WHERE``、``INSERT INTO (a)`` 这类）；同时用
   ``authorizer`` 取引擎解析出的真实表名做二次比对，覆盖 CTE、schema 限定、
   ``DROP TABLE IF EXISTS`` 等静态抽取容易漏的写法。

设计取舍：
- 纯标准库，不引入 SQL 解析器依赖。
- 引擎层只当语法裁判，不做方言翻译：MySQL 写法先做最小归一
  （``%s``→``?``、``INSERT IGNORE``、``ON DUPLICATE KEY UPDATE``、尾部
  ``LIMIT``），归一后仍报语法错才判畸形。
- 实测结论（sqlite 3.50）：``UPDATE users SET 不存在的列`` 在 prepare 阶段就
  失败，authorizer 不会回调 UPDATE，所以语义层不能只靠 authorizer。
- 插件自有表不受限；核心表允许 SELECT 与纯 INSERT（``ON CONFLICT`` 升级成
  破坏性处理，否则 upsert 可以改核心表任意列）。
- 这是「防误伤 + 防恶意」的边界，不是沙箱：插件自己 ``sqlite3.connect`` 仍能
  绕过，故 ``db_connection()`` / ``db_transaction()`` 另做连接包装。
"""
from __future__ import annotations

import logging
import re
import sqlite3
import threading
from dataclasses import dataclass
from functools import lru_cache

logger = logging.getLogger('zcbot')

__all__ = [
    'CORE_TABLES',
    'GuardedConnection',
    'GuardedCursor',
    'PluginSQLError',
    'check_plugin_script',
    'check_plugin_sql',
]

# 框架自己维护的表：插件不得删除/改结构/批量更新。
# 与 sql/*.sql 和 framework/database/schema.py 的建表清单保持一致。
CORE_TABLES = frozenset({
    'users', 'groups_info', 'group_members', 'admin_users',
    'commands', 'tasks', 'dynamic_commands', 'plugins', 'plugin_configs',
    'system_config', 'core_config', 'api_tokens', 'perm_groups',
    'perm_group_nodes', 'perm_user_nodes', 'perm_tracks', 'perm_audit',
    'audit_logs', 'ip_blacklist', 'webchat_messages', 'media_messages',
    'group_plugin_settings', 'workflows', 'workflow_bindings', 'drive',
    'framework_images', 'event_buffer', 'schema_migrations',
    'schema_migration_runs', 'console_access',
})


# 系统表同样不许碰：sqlite_sequence 可重置自增，sqlite_master 是结构字典
_SYSTEM_TABLES = frozenset({
    'sqlite_master', 'sqlite_schema', 'sqlite_temp_master',
    'sqlite_temp_schema', 'sqlite_sequence', 'sqlite_stat1',
    'information_schema', 'performance_schema', 'mysql', 'sys',
})
_PROTECTED_TABLES = CORE_TABLES | _SYSTEM_TABLES


class PluginSQLError(PermissionError):
    """插件 SQL 触犯框架边界。"""


class _Deny(Exception):
    """内部拒绝信号，不对外暴露。"""


# ---------------------------------------------------------------- 词法层

@dataclass(frozen=True, slots=True)
class _Tok:
    kind: str   # word | ident | string | num | punct | semi
    value: str


_WS = ' \t\r\n\f\v'
_QUOTES = {'"': '"', "'": "'", '`': '`'}
_IDENT_START = frozenset(
    'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_')
_IDENT_REST = _IDENT_START | frozenset('0123456789$')
_BAD_CHARS = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')


def _tokenize(sql: str) -> list[_Tok]:
    """切 token；引号/注释/方括号未闭合等畸形直接拒。"""
    if not isinstance(sql, str):
        raise _Deny(f'SQL 必须是字符串，收到 {type(sql).__name__}')
    if _BAD_CHARS.search(sql):
        raise _Deny('SQL 含控制字符')
    s = sql.strip()
    if not s:
        raise _Deny('空 SQL')

    toks: list[_Tok] = []
    i, n = 0, len(s)
    while i < n:
        ch = s[i]
        if ch in _WS:
            i += 1
            continue
        if ch == '-' and s.startswith('--', i):
            j = s.find('\n', i + 2)
            i = n if j < 0 else j + 1
            continue
        if ch == '/' and s.startswith('/*', i):
            j = s.find('*/', i + 2)
            if j < 0:
                raise _Deny('块注释未闭合')
            i = j + 2
            continue
        if ch in _QUOTES:
            j = i + 1
            closed = False
            while j < n:
                if s[j] == ch:
                    if j + 1 < n and s[j + 1] == ch:
                        j += 2
                        continue
                    closed = True
                    break
                j += 1
            if not closed:
                raise _Deny(f'引号 {ch} 未闭合')
            toks.append(_Tok('string' if ch == "'" else 'ident', s[i + 1:j]))
            i = j + 1
            continue
        if ch == '[':
            j = s.find(']', i + 1)
            if j < 0:
                raise _Deny('方括号标识符未闭合')
            toks.append(_Tok('ident', s[i + 1:j]))
            i = j + 1
            continue
        if ch.isdigit():
            j = i + 1
            while j < n and (s[j].isdigit() or s[j] == '.'):
                j += 1
            toks.append(_Tok('num', s[i:j]))
            i = j
            continue
        if ch in _IDENT_START:
            j = i + 1
            while j < n and s[j] in _IDENT_REST:
                j += 1
            toks.append(_Tok('word', s[i:j]))
            i = j
            continue
        toks.append(_Tok('semi' if ch == ';' else 'punct', ch))
        i += 1

    if not toks:
        raise _Deny('空 SQL')
    return toks


def _split(toks: list[_Tok]) -> list[list[_Tok]]:
    """按分号切语句；只允许末尾一个可选分号。"""
    body = list(toks)
    while body and body[-1].kind == 'semi':
        body.pop()
    if not body:
        raise _Deny('空 SQL')
    stmts: list[list[_Tok]] = []
    cur: list[_Tok] = []
    for t in body:
        if t.kind == 'semi':
            if not cur:
                raise _Deny('语句间出现空语句')
            stmts.append(cur)
            cur = []
            continue
        cur.append(t)
    if cur:
        stmts.append(cur)
    if len(stmts) > 1:
        raise _Deny(f'检测到 {len(stmts)} 条语句，插件入口只接受单语句')
    return stmts


# ---------------------------------------------------------------- 语义层

_KNOWN_VERBS = frozenset({
    'select', 'values', 'insert', 'replace', 'update', 'delete', 'with',
    'explain', 'create', 'drop', 'alter', 'truncate', 'pragma', 'analyze',
    'reindex', 'begin', 'commit', 'end', 'rollback', 'savepoint', 'release',
})

# 不管作用在哪张表都拒：这些语句本身能绕开或放大边界
_ALWAYS_DENIED = {
    'attach': 'ATTACH 可挂载外部库，绕开表边界',
    'detach': 'DETACH 会解绑数据库',
    'vacuum': 'VACUUM 会重写数据库文件',
    'load': 'LOAD DATA 可读取服务器文件',
    'set': 'SET 会改动连接上的共享会话状态',
    'call': 'CALL 会执行存储过程',
    'use': 'USE 会切换当前库',
    'show': 'SHOW 不属于插件可用面',
    'describe': 'DESCRIBE 不属于插件可用面',
    'rename': 'RENAME TABLE 会重排表的身份',
    'optimize': 'OPTIMIZE TABLE 会重建表文件',
    'repair': 'REPAIR TABLE 会改写表文件',
    'flush': 'FLUSH 需要管理员权限',
    'grant': 'GRANT 属于权限管理',
    'revoke': 'REVOKE 属于权限管理',
    'lock': 'LOCK TABLES 会阻塞框架自身写入',
    'unlock': 'UNLOCK TABLES 会破坏锁状态',
    'handler': 'HANDLER 绕开正常执行路径',
    'prepare': '服务端 PREPARE 会延迟校验',
    'execute': '服务端 EXECUTE 会延迟校验',
}

_DML = ('select', 'values', 'insert', 'replace', 'update', 'delete')
_DESTRUCTIVE = frozenset({'delete', 'update', 'replace', 'truncate', 'drop', 'alter'})
_MODIFIERS = frozenset({
    'low_priority', 'high_priority', 'delayed', 'quick', 'ignore',
    'temporary', 'temp', 'online', 'offline', 'only',
})
_PRAGMA_READONLY = frozenset({
    'table_info', 'table_xinfo', 'table_list', 'index_list', 'index_info',
    'index_xinfo', 'foreign_key_list', 'database_list', 'collation_list',
    'function_list', 'module_list', 'pragma_list', 'compile_options',
})


def _word(toks: list[_Tok], i: int) -> str | None:
    if 0 <= i < len(toks) and toks[i].kind == 'word':
        return toks[i].value.lower()
    return None


def _skip_words(toks: list[_Tok], i: int, allowed: frozenset[str] | set[str]) -> int:
    while _word(toks, i) in allowed:
        i += 1
    return i


def _skip_or(toks: list[_Tok], i: int) -> int:
    """跳过 UPDATE OR ROLLBACK / INSERT OR REPLACE 里的 OR 修饰。"""
    while _word(toks, i) == 'or' and _word(toks, i + 1) is not None:
        i += 2
    return i


def _skip_if_exists(toks: list[_Tok], i: int) -> int:
    if _word(toks, i) == 'if':
        if _word(toks, i + 1) == 'not' and _word(toks, i + 2) == 'exists':
            return i + 3
        if _word(toks, i + 1) == 'exists':
            return i + 2
        raise _Deny('IF 子句不完整')
    return i


def _name_at(toks: list[_Tok], i: int) -> str | None:
    """读 ``[schema.]table``，返回最后一段（表名）小写。"""
    parts: list[str] = []
    while i < len(toks) and toks[i].kind in ('word', 'ident'):
        parts.append(toks[i].value.lower())
        i += 1
        if i < len(toks) and toks[i].kind == 'punct' and toks[i].value == '.':
            i += 1
            continue
        break
    return parts[-1] if parts else None


def _require_name(toks: list[_Tok], i: int, verb: str) -> str:
    name = _name_at(toks, i)
    if not name:
        raise _Deny(f'{verb} 解析不出目标表，按 fail-closed 拒绝')
    return name


def _verb_index(toks: list[_Tok]) -> int:
    i = 0
    if _word(toks, 0) == 'explain':
        i = 1
        while _word(toks, i) in ('query', 'plan'):
            i += 1
        if i >= len(toks):
            raise _Deny('EXPLAIN 后缺少语句')
    if toks[i].kind != 'word':
        raise _Deny('语句不以 SQL 动词开头')
    if toks[i].value.lower() != 'with':
        return i

    depth = 0
    j = i + 1
    while j < len(toks):
        t = toks[j]
        if t.kind == 'punct' and t.value == '(':
            depth += 1
        elif t.kind == 'punct' and t.value == ')':
            depth -= 1
        elif depth == 0 and t.kind == 'word' and t.value.lower() in _DML:
            return j
        j += 1
    raise _Deny('WITH 子句后定位不到主语句')


def _targets(toks: list[_Tok], vi: int) -> tuple[list[str], bool]:
    """返回 (目标表名列表, 是否按破坏性处理)。"""
    verb = toks[vi].value.lower()

    if verb == 'update':
        j = _skip_or(toks, vi + 1)
        j = _skip_words(toks, j, _MODIFIERS)
        return [_require_name(toks, j, 'UPDATE')], True

    if verb == 'delete':
        j = _skip_words(toks, vi + 1, _MODIFIERS)
        if _word(toks, j) == 'from':
            j += 1
        return [_require_name(toks, j, 'DELETE')], True

    if verb in ('insert', 'replace'):
        j = _skip_or(toks, vi + 1)
        j = _skip_words(toks, j, _MODIFIERS)
        if _word(toks, j) == 'into':
            j += 1
        name = _require_name(toks, j, verb.upper())
        if verb == 'replace':
            # REPLACE 先删后插，对核心表等于删除
            return [name], True
        # upsert 能改核心表已有行，按破坏性处理
        upsert = False
        for k in range(vi, len(toks) - 1):
            if _word(toks, k) == 'on' and _word(toks, k + 1) in ('conflict', 'duplicate'):
                upsert = True
                break
        return [name], upsert

    if verb == 'truncate':
        j = vi + 1
        if _word(toks, j) == 'table':
            j += 1
        return [_require_name(toks, j, 'TRUNCATE')], True

    if verb == 'drop':
        j = vi + 1
        kind = _word(toks, j)
        if kind is None:
            raise _Deny('DROP 缺少对象类型')
        j += 1
        if kind == 'temporary':
            kind = _word(toks, j)
            j += 1
        if kind not in ('table', 'index', 'view', 'trigger'):
            raise _Deny(f'DROP {kind or "?"} 不在允许范围')
        j = _skip_if_exists(toks, j)
        name = _require_name(toks, j, 'DROP')
        if kind != 'table':
            return [], False
        return [name], True

    if verb == 'alter':
        j = _skip_words(toks, vi + 1, _MODIFIERS)
        if _word(toks, j) != 'table':
            raise _Deny('ALTER 只允许 TABLE 形式')
        j += 1
        old = _require_name(toks, j, 'ALTER')
        names = [old]
        # ALTER TABLE t RENAME TO users 会把插件表改名顶掉核心表
        for k in range(j, len(toks) - 1):
            if _word(toks, k) == 'rename' and _word(toks, k + 1) in ('to', 'as'):
                new = _name_at(toks, k + 2)
                if new:
                    names.append(new)
        return names, True

    if verb == 'create':
        j = _skip_words(toks, vi + 1, {'or', 'replace', 'unique', 'temporary', 'temp', 'virtual'})
        kind = _word(toks, j)
        if kind is None:
            raise _Deny('CREATE 缺少对象类型')
        j += 1
        if kind == 'trigger':
            raise _Deny('插件不得创建触发器（可在框架写入时篡改数据）')
        if kind not in ('table', 'index', 'view'):
            raise _Deny(f'CREATE {kind} 不在允许范围')
        j = _skip_if_exists(toks, j)
        _require_name(toks, j, 'CREATE')
        return [], False

    if verb == 'pragma':
        j = vi + 1
        name = _name_at(toks, j)
        if not name:
            raise _Deny('PRAGMA 缺少名称')
        if name not in _PRAGMA_READONLY:
            raise _Deny(f'PRAGMA {name} 不允许由插件设置')
        rest = toks[j:]
        for t in rest:
            if t.kind == 'punct' and t.value == '=':
                raise _Deny(f'PRAGMA {name} 只允许只读查询')
        return [], False

    return [], False


def _check_outfile(toks: list[_Tok]) -> None:
    for k in range(len(toks) - 1):
        if _word(toks, k) == 'into' and _word(toks, k + 1) in ('outfile', 'dumpfile'):
            raise _Deny('SELECT ... INTO OUTFILE 可写服务器文件')


def _check(toks: list[_Tok]) -> None:
    _check_outfile(toks)
    vi = _verb_index(toks)
    verb = toks[vi].value.lower()
    if verb in _ALWAYS_DENIED:
        raise _Deny(_ALWAYS_DENIED[verb])
    if verb not in _KNOWN_VERBS:
        raise _Deny(f'未识别的语句动词 {verb!r}，按 fail-closed 拒绝')

    names, destructive = _targets(toks, vi)
    if not destructive:
        return
    for name in names:
        if name in _PROTECTED_TABLES:
            raise _Deny(f'{verb.upper()} 命中框架核心表 {name}')


# ---------------------------------------------------------------- 引擎层

_DRY_LOCK = threading.Lock()
_DRY_CONN: sqlite3.Connection | None = None

# MySQL 写法 → SQLite 可编译形态；只做语法归一，不改语义
_DIALECT_NORMALIZE = (
    (re.compile(r'%\(\w+\)s|%s|%d'), '?'),
    (re.compile(r'\bINSERT\s+IGNORE\b', re.IGNORECASE), 'INSERT OR IGNORE'),
    (re.compile(r'\bON\s+DUPLICATE\s+KEY\s+UPDATE\b', re.IGNORECASE),
     'ON CONFLICT DO UPDATE SET'),
    (re.compile(r'\s+LIMIT\s+\d+(?:\s*,\s*\d+)?\s*$', re.IGNORECASE), ''),
)

# SQLite 引擎不认识的 MySQL 写法：报语法错不代表语句畸形，不采信
_SQLITE_UNSUPPORTED = re.compile(
    r'\btruncate\b|\bmodify\s+column\b|\bchange\s+column\b'
    r'|\border\s+by\b[\s\S]*\blimit\b|\bengine\s*=|\bauto_increment\b'
    r'|\bunsigned\b|\bzerofill\b|\bstraight_join\b',
    re.IGNORECASE,
)

_SYNTAX_MARKERS = ('syntax error', 'incomplete input', 'unrecognized token',
                   'near ', 'malformed')

# authorizer 里代表「写」的操作码
_HIT_DELETE = sqlite3.SQLITE_DELETE
_HIT_UPDATE = sqlite3.SQLITE_UPDATE
_HIT_DROP_TABLE = sqlite3.SQLITE_DROP_TABLE
_HIT_ALTER_TABLE = sqlite3.SQLITE_ALTER_TABLE
_HIT_PRAGMA = sqlite3.SQLITE_PRAGMA


def _dry_connection() -> sqlite3.Connection:
    """模块级内存库，只建核心表的结构桩。"""
    global _DRY_CONN
    if _DRY_CONN is None:
        conn = sqlite3.connect(':memory:', check_same_thread=False)
        for table in sorted(CORE_TABLES):
            conn.execute(f'CREATE TABLE "{table}" (__stub)')
        _DRY_CONN = conn
    return _DRY_CONN


def _normalize(sql: str) -> str:
    s = sql.strip().rstrip(';')
    for pattern, repl in _DIALECT_NORMALIZE:
        s = pattern.sub(repl, s)
    return s.strip()


def _judge_hits(hits: list[tuple[int, str | None, str | None]]) -> str | None:
    # 引擎层只看框架核心表：DDL 会顺带 UPDATE sqlite_master，那是引擎内部动作
    for op, a1, a2 in hits:
        if op == _HIT_DELETE and a1 in CORE_TABLES:
            return f'DELETE 命中框架核心表 {a1}'
        if op == _HIT_UPDATE and a1 in CORE_TABLES:
            return f'UPDATE 命中框架核心表 {a1}'
        if op == _HIT_DROP_TABLE and a1 in CORE_TABLES:
            return f'DROP TABLE 命中框架核心表 {a1}'
        if op == _HIT_ALTER_TABLE and a2 in CORE_TABLES:
            return f'ALTER TABLE 命中框架核心表 {a2}'
        if op == _HIT_PRAGMA and a1 not in _PRAGMA_READONLY:
            return f'PRAGMA {a1} 不允许由插件设置'
    return None


def _engine_check(sql: str) -> str | None:
    """真实引擎编译一遍：返回畸形理由，None 表示语法可编译。

    只把 syntax error 一类判畸形；``no such table/column`` 说明语法本身合法，
    属结构桩不完整，放行交给语义层。
    """
    s = _normalize(sql)
    if not s:
        return '空语句'
    with _DRY_LOCK:
        conn = _dry_connection()
        hits: list[tuple[int, str | None, str | None]] = []

        def _auth(op, a1, a2, _db, _trig):
            hits.append((op, a1, a2))
            return sqlite3.SQLITE_OK

        conn.set_authorizer(_auth)
        try:
            conn.execute('EXPLAIN ' + s)
        except sqlite3.ProgrammingError as exc:
            if 'one statement' in str(exc):
                return '检测到多条语句'
            return f'语句无法编译：{exc}'
        except sqlite3.OperationalError as exc:
            msg = str(exc)
            if any(mark in msg for mark in _SYNTAX_MARKERS):
                # SQLite 不认识的 MySQL 写法：编译失败不说明语句畸形
                if _SQLITE_UNSUPPORTED.search(sql):
                    return None
                return f'语法畸形：{msg}'
            return None
        except sqlite3.Error as exc:
            return f'语句无法编译：{exc}'
        finally:
            conn.set_authorizer(None)
    return _judge_hits(hits)


# ---------------------------------------------------------------- 对外入口

@lru_cache(maxsize=2048)
def _statement_verdict(sql: str) -> str | None:
    try:
        toks = _tokenize(sql)
        _check(_split(toks)[0])
    except _Deny as exc:
        return str(exc)
    # 语义层已放行：写/DDL 再让真实引擎编译一次，拦语法畸形
    return _engine_check(sql)


def check_plugin_sql(sql: str, plugin_name: str = '?') -> str:
    """校验插件 SQL；越界或畸形则抛 ``PluginSQLError``。

    返回原 SQL（调用方可直接执行）；合法语句不做任何改写。
    """
    if not isinstance(sql, str):
        logger.warning('[sql-guard] 插件 [%s] SQL 类型非法: %s',
                       plugin_name, type(sql).__name__)
        raise PluginSQLError(f'插件 [{plugin_name}] 的 SQL 必须是字符串')

    reason = _statement_verdict(sql)
    if reason is None:
        return sql

    logger.warning('[sql-guard] 插件 [%s] SQL 被拒绝: %s | %s',
                   plugin_name, reason, sql[:160])
    raise PluginSQLError(f'插件 [{plugin_name}] SQL 被拒绝：{reason}')


def check_plugin_script(sql: str, plugin_name: str = '?') -> None:
    """``executescript`` 入口：逐条校验，任一条越界整段拒绝。"""
    if not isinstance(sql, str):
        raise PluginSQLError(f'插件 [{plugin_name}] 的 SQL 必须是字符串')
    try:
        statements = _split(_tokenize(sql))
    except _Deny as exc:
        logger.warning('[sql-guard] 插件 [%s] 脚本被拒绝: %s | %s',
                       plugin_name, exc, sql[:160])
        raise PluginSQLError(f'插件 [{plugin_name}] 脚本被拒绝：{exc}') from None
    for stmt in statements:
        try:
            _check(stmt)
        except _Deny as exc:
            logger.warning('[sql-guard] 插件 [%s] 脚本被拒绝: %s | %s',
                           plugin_name, exc, sql[:160])
            raise PluginSQLError(f'插件 [{plugin_name}] 脚本被拒绝：{exc}') from None


# 连接包装暴露这些属性等于把原连接递出去
_UNSAFE_ATTRS = frozenset({
    'connection', 'create_function', 'create_aggregate', 'create_collation',
    'set_authorizer', 'set_progress_handler', 'set_trace_callback',
    'enable_load_extension', 'load_extension', 'backup', 'iterdump',
    'serialize', 'deserialize', 'blobopen',
})


class GuardedConnection:
    """原生连接的薄包装：``cursor()`` / ``execute()`` / ``executescript()``
    都过 SQL 边界，危险属性不再透传。

    ``commit`` / ``rollback`` / ``close`` 原样透传，保证
    ``with ctx.db_transaction() as conn`` 的既有写法不变。
    """

    def __init__(self, conn, plugin_name: str = '?'):
        object.__setattr__(self, '_conn', conn)
        object.__setattr__(self, '_plugin', plugin_name)

    def execute(self, sql, params=()):
        check_plugin_sql(sql, self._plugin)
        return self._conn.execute(sql, params)

    def executemany(self, sql, seq):
        check_plugin_sql(sql, self._plugin)
        return self._conn.executemany(sql, seq)

    def executescript(self, sql):
        check_plugin_script(sql, self._plugin)
        return self._conn.executescript(sql)

    def cursor(self):
        return GuardedCursor(self._conn.cursor(), self._plugin)

    def commit(self):
        return self._conn.commit()

    def rollback(self):
        return self._conn.rollback()

    def close(self):
        return self._conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return self._conn.__exit__(*args)

    def __getattr__(self, name):
        # 其余属性（row_factory 等）透传；会泄漏原连接的属性一律不给
        if name in _UNSAFE_ATTRS:
            logger.warning('[sql-guard] 插件 [%s] 尝试访问受保护连接属性 %s',
                           self._plugin, name)
            raise AttributeError(name)
        return getattr(self._conn, name)


class GuardedCursor:
    """游标包装：所有 execute 变体过 SQL 边界。"""

    def __init__(self, cursor, plugin_name: str):
        object.__setattr__(self, '_cursor', cursor)
        object.__setattr__(self, '_plugin', plugin_name)

    def execute(self, sql, params=()):
        check_plugin_sql(sql, self._plugin)
        return self._cursor.execute(sql, params)

    def executemany(self, sql, seq):
        check_plugin_sql(sql, self._plugin)
        return self._cursor.executemany(sql, seq)

    def __getattr__(self, name):
        if name in _UNSAFE_ATTRS:
            logger.warning('[sql-guard] 插件 [%s] 尝试访问受保护游标属性 %s',
                           self._plugin, name)
            raise AttributeError(name)
        return getattr(self._cursor, name)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return self._cursor.__exit__(*args)
