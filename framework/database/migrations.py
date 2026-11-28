"""
数据库迁移引擎：版本账本 + 变更分级 + 授权闸门 + 执行证据链 + 执行前备份

设计依据不是某个迁移工具，而是**变更管控的通行规范**：

- SOC 2 CC8.1（变更须经授权、测试、批准、可追溯）、
- SOX ITGC（DDL/DML 变更需有变更单、申请人与批准人分离、完整执行记录）、
- ITIL 4 变更使能（标准变更预授权 / 正常变更按风险分级授权 / 紧急变更事后复核）、
- 零停机 schema 演进（expand-contract、兼容中间态、可回退）。

落到实现上是四件事：

1. **变更分级**：每条迁移声明 ``level`` = additive / rewrite / destructive。
   分级不是装饰，它直接决定「能不能在启动时自动执行」。
2. **授权闸门**：destructive 默认不允许自动执行，必须由人在 CLI/接口上
   带变更单号显式批准；申请与执行因此天然分离（启动进程不是批准人）。
3. **证据链**：``schema_migration_runs`` 是 append-only 的执行流水（谁、
   何时、哪一版、什么级别、变更单号、原因、耗时、成功与否、备份文件），
   ``schema_migrations`` 只记「当前状态」。审计要的是前者，排障要的是后者。
4. **可回退**：rewrite / destructive 执行前自动备份（SQLite 用 VACUUM INTO
   在线快照），备份路径写进流水；MySQL 记录 binlog 位点作为恢复点。

与主流工具的关系：账本 / 版本单调 / 校验和 / 只前进 对齐 Flyway、Liquibase、
Alembic、Rails；分级授权与执行流水是它们要么放在商业版（Flyway Teams）、
要么外挂到变更平台的，这里内建在引擎里。

边界：
- 本模块只负责「账本 + 调度 + 证据」，不认识任何具体表结构。
- 建表语句（CREATE TABLE IF NOT EXISTS）不属于迁移，仍在 schema.py。

为什么不把账本表写进 sql/init.sql：
账本是**工具自己维护的元数据**（Flyway 的 flyway_schema_history、Rails 的
schema_migrations 同理），不属于业务 schema。写进 init.sql 会让
``missing_required_tables`` 把它当成核心表，一旦缺失就触发整轮「建表 +
种子数据」流程，语义错位。
"""
import ast
import hashlib
import inspect
import logging
import os
import shutil
import textwrap
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Sequence

logger = logging.getLogger('zcbot')

LEDGER_TABLE = 'schema_migrations'
RUNS_TABLE = 'schema_migration_runs'

# 校验和算法代际：
#   空      = v1.22.0 及以前的「函数源码文本」
#   ast-v1  = 直接 ast.dump() 的结构哈希（依赖解释器版本，见 _structural_digest）
#   ast-v2  = 自写序列化的结构哈希（3.10~3.14 输出一致）
CHECKSUM_ALGO = 'ast-v2'

# 账本里 origin 的取值：
#   run      —— 引擎实际执行过
#   baseline —— 运维手工认定「这个库的 schema 已经等于该版本」（不执行，只记账）
ORIGIN_RUN = 'run'
ORIGIN_BASELINE = 'baseline'

# 变更级别（对应 ITIL 的风险分级，而不是变更类型本身）：
#   additive    —— 加表/加列/加索引/放宽约束：旧代码仍能跑，可自动执行
#   rewrite     —— 重建表/改类型/批量回填：不丢数据，但会锁表或产生长事务
#   destructive —— 删表/删列/删行/收紧语义：不可逆，必须人工授权
LEVEL_ADDITIVE = 'additive'
LEVEL_REWRITE = 'rewrite'
LEVEL_DESTRUCTIVE = 'destructive'
LEVELS = (LEVEL_ADDITIVE, LEVEL_REWRITE, LEVEL_DESTRUCTIVE)
_LEVEL_RANK = {LEVEL_ADDITIVE: 0, LEVEL_REWRITE: 1, LEVEL_DESTRUCTIVE: 2}

_LEDGER_SQLITE = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version     INTEGER PRIMARY KEY,
    name        VARCHAR(128) NOT NULL,
    checksum    VARCHAR(64)  DEFAULT '',
    checksum_algo VARCHAR(16) DEFAULT '',
    applied_at  VARCHAR(32)  DEFAULT NULL,
    duration_ms INTEGER      DEFAULT 0,
    success     INTEGER      DEFAULT 1,
    origin      VARCHAR(16)  DEFAULT 'run',
    note        VARCHAR(255) DEFAULT '',
    level       VARCHAR(16)  DEFAULT 'additive',
    operator    VARCHAR(64)  DEFAULT '',
    ticket      VARCHAR(64)  DEFAULT '',
    reason      VARCHAR(255) DEFAULT ''
)
"""

# 不用 AUTOINCREMENT：版本号由注册表给定，主键本身就要显式写入
_LEDGER_MYSQL = """
CREATE TABLE IF NOT EXISTS `schema_migrations` (
    `version`     INT          NOT NULL PRIMARY KEY,
    `name`        VARCHAR(128) NOT NULL,
    `checksum`    VARCHAR(64)  DEFAULT '',
    `checksum_algo` VARCHAR(16) DEFAULT '',
    `applied_at`  VARCHAR(32)  DEFAULT NULL,
    `duration_ms` INT          DEFAULT 0,
    `success`     TINYINT      DEFAULT 1,
    `origin`      VARCHAR(16)  DEFAULT 'run',
    `note`        VARCHAR(255) DEFAULT '',
    `level`       VARCHAR(16)  DEFAULT 'additive',
    `operator`    VARCHAR(64)  DEFAULT '',
    `ticket`      VARCHAR(64)  DEFAULT '',
    `reason`      VARCHAR(255) DEFAULT ''
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""

# 执行流水：append-only，只增不改。审计取样查这张表。
_RUNS_SQLITE = """
CREATE TABLE IF NOT EXISTS schema_migration_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    version     INTEGER      DEFAULT 0,
    name        VARCHAR(128) DEFAULT '',
    level       VARCHAR(16)  DEFAULT 'additive',
    started_at  VARCHAR(32)  DEFAULT NULL,
    duration_ms INTEGER      DEFAULT 0,
    success     INTEGER      DEFAULT 0,
    source      VARCHAR(16)  DEFAULT '',
    operator    VARCHAR(64)  DEFAULT '',
    ticket      VARCHAR(64)  DEFAULT '',
    reason      VARCHAR(255) DEFAULT '',
    error       VARCHAR(500) DEFAULT '',
    backup      VARCHAR(255) DEFAULT '',
    db_type     VARCHAR(16)  DEFAULT '',
    app_version VARCHAR(32)  DEFAULT ''
)
"""

_RUNS_MYSQL = """
CREATE TABLE IF NOT EXISTS `schema_migration_runs` (
    `id`          INT          NOT NULL AUTO_INCREMENT PRIMARY KEY,
    `version`     INT          DEFAULT 0,
    `name`        VARCHAR(128) DEFAULT '',
    `level`       VARCHAR(16)  DEFAULT 'additive',
    `started_at`  VARCHAR(32)  DEFAULT NULL,
    `duration_ms` INT          DEFAULT 0,
    `success`     TINYINT      DEFAULT 0,
    `source`      VARCHAR(16)  DEFAULT '',
    `operator`    VARCHAR(64)  DEFAULT '',
    `ticket`      VARCHAR(64)  DEFAULT '',
    `reason`      VARCHAR(255) DEFAULT '',
    `error`       VARCHAR(500) DEFAULT '',
    `backup`      VARCHAR(255) DEFAULT '',
    `db_type`     VARCHAR(16)  DEFAULT '',
    `app_version` VARCHAR(32)  DEFAULT ''
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""

# 账本后续加的列（老库自动补列，避免又走一遍「查列是否存在」的手工迁移）
_LEDGER_EXTRA_COLUMNS = (
    ('level', "VARCHAR(16) DEFAULT 'additive'"),
    ('operator', "VARCHAR(64) DEFAULT ''"),
    ('ticket', "VARCHAR(64) DEFAULT ''"),
    ('reason', "VARCHAR(255) DEFAULT ''"),
    ('checksum_algo', "VARCHAR(16) DEFAULT ''"),
)

# 执行流水表后续加的列：老库 CREATE TABLE 早于这些列，若不补列，
# _record_run 的显式列 INSERT 会失败，审计流水同样会静默丢失。
_RUNS_EXTRA_COLUMNS = (
    ('level', "VARCHAR(16) DEFAULT 'additive'"),
    ('operator', "VARCHAR(64) DEFAULT ''"),
    ('ticket', "VARCHAR(64) DEFAULT ''"),
    ('reason', "VARCHAR(255) DEFAULT ''"),
    ('backup', "VARCHAR(255) DEFAULT ''"),
    ('db_type', "VARCHAR(16) DEFAULT ''"),
    ('app_version', "VARCHAR(32) DEFAULT ''"),
)

_MYSQL_LOCK_NAME = 'zcbot_schema_migrations'

# SQLite 迁移锁：锁文件放在数据库文件旁的隐藏子目录。文件浏览器会跳过
# startswith('.') 的条目（framework/api/files.py），因此不会作为可下载文件暴露。
_SQLITE_LOCK_DIR = '.zcbot-migration-locks'
_SQLITE_LOCK_FILE = 'migration.lock'
_SQLITE_LOCK_POLL_SECONDS = 0.05

# 同进程内的串行保护（跨进程互斥由下面的文件锁负责）
_PROCESS_LOCK = threading.Lock()


def _now() -> str:
    """UTC ISO 8601（审计要可读、可比、无时区歧义）"""
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


@dataclass(frozen=True)
class Migration:
    """一条迁移定义

    version   : 单调递增的整数版本号，全局唯一
    name      : 短名（写进账本，便于人读，改动视为新迁移）
    apply     : ``fn(database) -> None``，必须幂等；失败抛异常即可
    description: 给人看的说明（状态接口/CLI 展示）
    level     : 变更级别，见 LEVEL_* 常量；默认 additive（不需要授权）
    """
    version: int
    name: str
    apply: Callable
    description: str = ''
    level: str = LEVEL_ADDITIVE

    def __post_init__(self):
        if self.level not in _LEVEL_RANK:
            raise ValueError(
                f"迁移 {self.name} 的 level={self.level!r} 非法，"
                f"只能是 {', '.join(LEVELS)}")


@dataclass
class MigrationContext:
    """执行上下文：谁、从哪、凭什么执行（审计三要素）

    source            : boot / cli / api / test
    operator          : 操作人标识（CLI 取 --operator 或系统用户名，API 取管理员名）
    ticket            : 变更单号（destructive 必填，SOX 的「变更单追溯」）
    reason            : 变更原因（人读）
    allow_destructive : 是否允许执行 destructive 迁移（默认否）
    backup            : 执行 rewrite/destructive 前是否备份（默认是）
    keep_backups      : SQLite 保留最近几份备份（默认 2）
    """
    source: str = 'unknown'
    operator: str = ''
    ticket: str = ''
    reason: str = ''
    allow_destructive: bool = False
    first_run: bool = False
    backup: bool = True
    keep_backups: int = 2
    extra: dict = field(default_factory=dict)

    @classmethod
    def from_config(cls, source: str, config: dict | None = None,
                    **overrides) -> 'MigrationContext':
        """按 database.migrations 配置段构造（缺项取安全默认值）"""
        cfg = (config or {}).get('migrations') or {}
        if not isinstance(cfg, dict):
            cfg = {}
        kwargs = {
            'source': source,
            'operator': str(cfg.get('operator') or ''),
            'ticket': str(cfg.get('ticket') or ''),
            'reason': str(cfg.get('reason') or ''),
            'allow_destructive': bool(cfg.get('auto_apply_destructive', False)),
            'backup': bool(cfg.get('backup_before_rewrite', True)),
            'keep_backups': int(cfg.get('keep_backups', 2) or 2),
        }
        kwargs.update({k: v for k, v in overrides.items() if v is not None})
        return cls(**kwargs)

    def describe(self) -> str:
        who = self.operator or '(未记录)'
        ticket = f" 变更单 {self.ticket}" if self.ticket else ''
        return f"source={self.source} operator={who}{ticket}"


# ── 校验和 ────────────────────────────────────────────────────

_checksum_cache: dict[int, str] = {}
_legacy_checksum_cache: dict[int, str] = {}


def checksum_of(migration: Migration) -> str:
    """迁移体 **AST** 的 sha256（注释 / 空白 / docstring 不参与计算）

    取源码算校验和而不是手工声明字符串：手工声明等于「改代码忘了改校验和」，
    失效点正好在它要防的那件事上。SQL/文件型迁移（Flyway）哈希文件内容，
    这里等价地哈希函数的结构。

    为什么是 AST 而不是文本：文本哈希会把注释、空行、格式化、以及 lint 批量的
    注释清理都算成「迁移内容变了」。v1.23.0 的 RUF100 清理删掉一处 ``# noqa``，
    已应用的 v9 就被判成 drift，此后每次启动都报「已应用的迁移被改动」——
    真正想防的「改逻辑」没变，噪音却常年留着。AST 只描述结构：改逻辑会变，
    改注释/排版/docstring 不会变。老账本由 :func:`resolve_recorded_checksum`
    平滑升级，见 :func:`legacy_checksum_of`。

    为什么不用 ``ast.dump()``：它的输出随解释器版本变。3.12 给
    ``FunctionDef`` / ``AsyncFunctionDef`` / ``ClassDef`` 加了 ``type_params``
    字段（空列表也会打出来），3.13 又让 ``ast.dump`` 默认省略空列表与 None。
    同一份源码在 3.10/3.11/3.12/3.13 上会算出四种不同的哈希 —— 换个 Python
    启动，账本里所有已应用迁移都会被判成「被篡改」，而这个错误恰好会把升级
    解释器这件事挡住。这里改为自己按 ``_fields`` 顺序序列化并跳过空字段，
    3.10~3.14 输出一致；老账本的 ast-v1 值由
    :func:`legacy_ast_checksums` 反推比对。
    """
    # 【踩坑保佑】v1.13.0 迁移校验和
    # 坑：取迁移体源码sha256，已应用被改动报drift不重跑  →  checksum_of
    #                    _ooOoo_
    #                   o8888888o
    #                   88" . "88
    #                   (| -_- |)
    #                    O\ = /O
    #                ____/`---'\____
    #              .   ' \\| |// `.
    #               / \\||| : |||// \
    #             / _||||| -:- |||||- \
    #               | | \\\ - /// | |
    #             | \_| ''\---/'' | |
    #              \ .-\__ `-` ___/-. /
    #           ___`. .' /--.--\ `. . __
    #        ."" '< `.___\_<|>_/___.' >'"".
    #       | | : `- \`.;`\ _ /`;.`/ - ` : | |
    #         \ \ `-. \_ __\ /__ _/ .-` / /
    # ======`-.____`-.___\_____/___.-`____.-'======
    #                    `=---='
    #
    # .............................................
    #          佛祖保佑             永无BUG

    key = id(migration.apply)
    cached = _checksum_cache.get(key)
    if cached is not None:
        return cached
    src = _dedented_source(migration.apply)
    if not src:
        # 冻结分发（.pyc-only / 动态生成）取不到源码：不做校验，不误报
        _checksum_cache[key] = ''
        return ''
    digest = _structural_digest(src)
    _checksum_cache[key] = digest
    return digest


def _dedented_source(func) -> str:
    """取函数源码并去掉公共缩进；冻结分发取不到源码时返回空串"""
    try:
        return textwrap.dedent(inspect.getsource(func)).strip()
    except (OSError, TypeError):
        return ''


def _strip_docstrings(tree):
    """就地删掉 module / class / 函数体首项的字符串常量（docstring）

    递归处理：嵌套函数、内部类的 docstring 一并去掉。只删常量表达式，
    不动任何逻辑节点——目的是让「改文档措辞」不触发迁移 drift。
    """
    for node in ast.walk(tree):
        body = getattr(node, 'body', None)
        if not isinstance(body, list) or not body:
            continue
        first = body[0]
        if (isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)):
            body.pop(0)
    return tree


def _normalize_def_names(tree):
    """把 def / class 的名字归一化（``_``）

    函数名不承载迁移语义：把 ``_migrate_perm_tables`` 改成更清楚的名字，
    迁移体一字未变。但名字属于 AST 字段，不归一化会让重命名误报 drift。
    局部变量名**不**归一化——那是真在描述逻辑，保留才有区分度。
    """
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            node.name = '_'
    return tree


# ``type_params`` 是 3.12 新增的字段：同一份迁移源码在 3.10/3.11 的 AST 里
# 根本没有它，3.12 的 ast.dump() 会把它写成 ``type_params=[]``。旧算法
# （ast-v1）因此跨版本对不上，这里反推老值时把它排除掉。
_LATE_AST_FIELDS = frozenset({'type_params'})

# 老账本的 ast-v1 值可能是这几种形态之一，反推时逐一比对
# （保留 None / 省略 None 两种写法都列上：``ast.dump`` 是否输出可选字段的
#  None，在解释器之间并不完全一致，多算两次比误报 drift 便宜）：
#   (False, False, 去 type_params) —— 3.10 / 3.11，保留 None 与空列表
#   (True,  False, 去 type_params) —— 同上但不输出 None
#   (False, False, 留 type_params) —— 3.12，含 type_params=[]
#   (True,  False, 留 type_params) —— 同上但不输出 None
#   (True,  True,  去 type_params) —— 3.13+（ast.dump 默认省略空字段）
_LEGACY_AST_SHAPES = (
    (False, False, _LATE_AST_FIELDS),
    (True, False, _LATE_AST_FIELDS),
    (False, False, frozenset()),
    (True, False, frozenset()),
    (True, True, _LATE_AST_FIELDS),
)

_legacy_ast_cache: dict[tuple[int, bool, bool, frozenset], str] = {}


def _canonical_ast(node, *, omit_none: bool = True, omit_empty_list: bool = True,
                   drop: frozenset = frozenset()) -> str:
    """把 AST 序列化成与解释器版本无关的文本

    * 只按 ``_fields`` 顺序输出语义字段，不输出行列号等 attributes；
    * 默认跳过 ``None`` 与空列表 —— 这些字段的「不存在」就是它们的语义，
      3.13 的 ``ast.dump`` 也是这么做的；
    * ``drop`` 里的字段整体忽略，用于对齐 3.10/3.11 那种「字段尚未存在」的形态
      （反推老账本时用）。

    与 ``ast.dump`` 的差异只在空字段策略上，非空字段的写法完全一致
    （``Name(field=value, ...)``、列表用 ``', '`` 分隔、叶子用 ``repr``）。
    """
    if isinstance(node, ast.AST):
        parts = []
        for field in node._fields:
            if field in drop or not hasattr(node, field):
                continue
            value = getattr(node, field)
            if omit_none and value is None:
                continue
            if omit_empty_list and isinstance(value, list) and not value:
                continue
            parts.append(
                f'{field}=' + _canonical_ast(
                    value, omit_none=omit_none, omit_empty_list=omit_empty_list, drop=drop))
        return f"{type(node).__name__}({', '.join(parts)})"
    if isinstance(node, list):
        return '[' + ', '.join(
            _canonical_ast(x, omit_none=omit_none, omit_empty_list=omit_empty_list, drop=drop)
            for x in node) + ']'
    return repr(node)


def _structural_digest(src: str, *, omit_none: bool = True, omit_empty_list: bool = True,
                       drop: frozenset = frozenset()) -> str:
    """对迁移体源码的 AST 结构求 sha256（解析失败退回去尾空白的文本哈希）"""
    try:
        tree = _normalize_def_names(_strip_docstrings(ast.parse(src)))
        norm = _canonical_ast(tree, omit_none=omit_none,
                              omit_empty_list=omit_empty_list, drop=drop)
    except SyntaxError:
        norm = '\n'.join(line.rstrip() for line in src.splitlines())
    return hashlib.sha256(norm.encode('utf-8')).hexdigest()


def legacy_ast_checksums(migration: Migration) -> tuple[str, ...]:
    """ast-v1 账本可能记录的值（按 ast.dump 的历史形态逐一反推）

    只用于把 ast-v1 账本平滑升到 ast-v2：命中任意一种形态即说明迁移内容
    没变，只是当年写账本的 Python 版本不同，不该报 drift。
    """
    src = _dedented_source(migration.apply)
    if not src:
        return ()
    out = []
    for omit_none, omit_empty_list, drop in _LEGACY_AST_SHAPES:
        key = (id(migration.apply), omit_none, omit_empty_list, drop)
        digest = _legacy_ast_cache.get(key)
        if digest is None:
            digest = _structural_digest(src, omit_none=omit_none,
                                        omit_empty_list=omit_empty_list, drop=drop)
            _legacy_ast_cache[key] = digest
        out.append(digest)
    return tuple(dict.fromkeys(out))


def legacy_checksum_of(migration: Migration) -> str:
    """v1.22.0 及以前的算法：函数源码文本 sha256（含注释与 docstring）

    只用于把老账本平滑升到 AST 算法：账本记的是旧值、旧算法又能对上当前源码时，
    说明迁移**内容**没变（只是被格式化/清注释碰到过），不该报 drift。
    """
    key = id(migration.apply)
    cached = _legacy_checksum_cache.get(key)
    if cached is not None:
        return cached
    src = _dedented_source(migration.apply)
    if not src:
        _legacy_checksum_cache[key] = ''
        return ''
    norm = '\n'.join(line.rstrip() for line in src.splitlines())
    digest = hashlib.sha256(norm.encode('utf-8')).hexdigest()
    _legacy_checksum_cache[key] = digest
    return digest


def resolve_recorded_checksum(recorded: str, migration: Migration,
                              algo: str = '') -> tuple[str, str]:
    """判定账本校验和与当前迁移是否一致，返回 ``(状态, 需回写的校验和)``

    状态：

    * ``ok``          一致（或本来就没有校验和可比）
    * ``upgraded``    账本按旧算法记、旧算法能对上当前源码 —— 内容逐字未变，只换算法
    * ``reaccepted``  账本按旧算法记、旧算法对不上 —— 旧算法把注释/格式也算进哈希，
                      又无法反推当时的源码，只能一次性重新认定；之后按新算法严格比对
    * ``drift``       账本已按新算法记、内容确实变了（真正的「改已应用的迁移」）

    第二个返回值为空串表示无需回写。
    """
    actual = checksum_of(migration)
    if not recorded or not actual:
        return 'ok', ''
    if recorded == actual:
        # 值对得上，但 algo 还空着（老账本）→ 补个标记，以后走严格分支
        return ('ok', '') if algo == CHECKSUM_ALGO else ('ok', actual)
    if algo == CHECKSUM_ALGO:
        return 'drift', ''
    # ast-v1：换过解释器也能对上（3.10/3.11 无 type_params，3.12 有空 type_params，
    # 3.13+ 默认省略空字段），逐一反推，命中即静默升级，不打扰运维
    if recorded in legacy_ast_checksums(migration):
        return 'upgraded', actual
    if recorded == legacy_checksum_of(migration):
        return 'upgraded', actual
    return 'reaccepted', actual


def _upgrade_checksum(database, migration: Migration, checksum: str,
                      reaccepted: list | None = None) -> None:
    """把账本里的校验和与算法代际一起换成新值（失败不阻断本轮迁移）"""
    try:
        with database.transaction():
            database.execute(
                f"UPDATE {LEDGER_TABLE} SET checksum = %s, checksum_algo = %s "
                "WHERE version = %s",
                (checksum, CHECKSUM_ALGO, int(migration.version)))
        if reaccepted is not None:
            reaccepted.append(f"v{migration.version} {migration.name}")
        else:
            logger.info("数据库迁移: v%d %s 的账本校验和已升级为 %s（迁移内容未变）",
                        migration.version, migration.name, CHECKSUM_ALGO)
    except Exception as e:
        logger.debug("数据库迁移: 升级账本校验和失败（下次启动重试）: %s", e)


# ── 账本 / 流水表 ─────────────────────────────────────────────

def _ensure_columns(database, table: str, columns) -> None:
    """给已有表补列（幂等）。列已存在或方言不支持时静默跳过。"""
    for name, ddl_type in columns:
        try:
            if database.table_has_column(table, name):
                continue
            database.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl_type}")
            logger.info("数据库迁移: 账本表 %s 补充列 %s", table, name)
        except Exception as e:
            logger.debug("数据库迁移: 补充列 %s.%s 失败（可忽略）: %s", table, name, e)


def ensure_ledger(database) -> bool:
    """建账本表 + 补新列（幂等）。失败返回 False —— 退化为「不记账、照旧执行」。"""
    is_mysql = getattr(database, 'db_type', '') == 'mysql'
    ddl = _LEDGER_MYSQL if is_mysql else _LEDGER_SQLITE
    try:
        if not database.table_exists(LEDGER_TABLE):
            database.execute(ddl)
            logger.info("数据库迁移: 建立迁移账本表 %s", LEDGER_TABLE)
        _ensure_columns(database, LEDGER_TABLE, _LEDGER_EXTRA_COLUMNS)
        return True
    except Exception as e:
        logger.warning(
            "数据库迁移: 账本表 %s 不可用（%s），本次退化为不记账执行，"
            "迁移仍会逐条幂等执行但无法记录版本", LEDGER_TABLE, e)
        return False


def ensure_runs(database) -> bool:
    """建执行流水表（幂等）。失败只降级为「没有证据链」，不影响迁移本身。"""
    ddl = _RUNS_MYSQL if getattr(database, 'db_type', '') == 'mysql' else _RUNS_SQLITE
    try:
        if not database.table_exists(RUNS_TABLE):
            database.execute(ddl)
            logger.info("数据库迁移: 建立执行流水表 %s", RUNS_TABLE)
        # 与 ensure_ledger 对齐：老表缺列时补齐，否则 _record_run 写不进去
        _ensure_columns(database, RUNS_TABLE, _RUNS_EXTRA_COLUMNS)
        return True
    except Exception as e:
        logger.warning("数据库迁移: 流水表 %s 不可用（%s），本次执行不留审计记录",
                       RUNS_TABLE, e)
        return False


class _LedgerReadError(Exception):
    """账本读取失败：绝不能当成「空账本」进入首次接管分支。"""


def _ledger_rows(database, *, strict: bool = False) -> dict[int, dict]:
    """读取账本：version -> row

    用 ``SELECT *`` 而不是列清单：老版本的账本表没有 level/operator 等列，
    显式列名会让整表读取失败，进而被误判成「一版都没应用」（危险：会重跑
    迁移）。缺列按默认值补齐即可。

    ``strict=True``（run_pending 专用）时，查询失败或任一行解析失败都抛
    ``_LedgerReadError``；空结果只有「确实读成功且一条记录都没有」才算。
    """
    try:
        rows = database.query(f"SELECT * FROM {LEDGER_TABLE} ORDER BY version")
    except Exception as e:
        if strict:
            raise _LedgerReadError(f"读取账本失败: {e}") from e
        logger.warning("数据库迁移: 读取账本失败: %s", e)
        return {}
    out = {}
    bad = 0
    for r in rows or []:
        try:
            out[int(r['version'])] = {
                'version': int(r['version']),
                'name': r.get('name') or '',
                'checksum': r.get('checksum') or '',
                'checksum_algo': r.get('checksum_algo') or '',
                'applied_at': r.get('applied_at') or '',
                'duration_ms': int(r.get('duration_ms') or 0),
                'success': bool(int(r.get('success') or 0)),
                'origin': r.get('origin') or ORIGIN_RUN,
                'note': r.get('note') or '',
                'level': (r.get('level') or LEVEL_ADDITIVE),
                'operator': r.get('operator') or '',
                'ticket': r.get('ticket') or '',
                'reason': r.get('reason') or '',
            }
        except (KeyError, TypeError, ValueError):
            bad += 1
            continue
    if strict and bad:
        raise _LedgerReadError(
            f"账本有 {bad} 行 version/字段无法解析，不能判定首次接管")
    return out


def _write_record(database, migration: Migration, checksum: str, duration_ms: int,
                  success: bool, note: str = '', origin: str = ORIGIN_RUN,
                  context: MigrationContext | None = None) -> None:
    """写/覆盖账本里的「当前状态」（同版本重试时覆盖上一次的失败记录）"""
    ctx = context or MigrationContext()
    now = str(int(time.time()))
    vals = (migration.name, checksum, CHECKSUM_ALGO, now, int(duration_ms),
            1 if success else 0, origin, (note or '')[:255], migration.level,
            (ctx.operator or '')[:64], (ctx.ticket or '')[:64],
            (ctx.reason or '')[:255])
    existing = database.query_one(
        "SELECT version FROM schema_migrations WHERE version = %s",
        (migration.version,))
    if existing:
        database.execute(
            "UPDATE schema_migrations SET name = %s, checksum = %s, checksum_algo = %s, "
            "applied_at = %s, duration_ms = %s, success = %s, origin = %s, note = %s, "
            "level = %s, operator = %s, ticket = %s, reason = %s WHERE version = %s",
            vals + (migration.version,))
    else:
        database.execute(
            "INSERT INTO schema_migrations "
            "(name, checksum, checksum_algo, applied_at, duration_ms, success, origin, "
            "note, level, operator, ticket, reason, version) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            vals + (migration.version,))


def _record_run(database, migration: Migration | None, context: MigrationContext,
                started_at: str, duration_ms: int, success: bool,
                error: str = '', backup: str = '') -> None:
    """写一条执行流水（append-only）。失败只告警，绝不影响迁移结果。"""
    try:
        version = int(migration.version) if migration else 0
        app_version = ''
        try:
            from framework import __version__ as app_version
        except Exception as _exc:
            logger.debug('[_record_run] 捕获异常后按降级路径继续: %s', _exc)
            app_version = ''
        database.execute(
            "INSERT INTO schema_migration_runs "
            "(version, name, level, started_at, duration_ms, success, source, "
            "operator, ticket, reason, error, backup, db_type, app_version) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (version,
             (migration.name if migration else '(engine)')[:128],
             (migration.level if migration else ''),
             started_at, int(duration_ms), 1 if success else 0,
             (context.source or '')[:16], (context.operator or '')[:64],
             (context.ticket or '')[:64], (context.reason or '')[:255],
             (error or '')[:500], (backup or '')[:255],
             getattr(database, 'db_type', '')[:16], (app_version or '')[:32]))
    except Exception as e:
        logger.debug("数据库迁移: 写执行流水失败（不影响迁移）: %s", e)


def runs(database, limit: int = 100) -> list[dict]:
    """最近 N 条执行流水（新的在前），供接口与 CLI 取证"""
    try:
        if not database.table_exists(RUNS_TABLE):
            return []
        # 必须 SELECT *：老库缺后加列（backup/db_type/app_version 等）时，
        # 显式列清单会整表查询失败，异常被吞成「暂无执行流水」，审计证据链
        # 静默消失。下面 out.append 全部用 r.get() 缺列取默认。
        rows = database.query(
            f"SELECT * FROM {RUNS_TABLE} ORDER BY id DESC LIMIT {int(limit)}")
    except Exception as e:
        logger.warning("数据库迁移: 读取执行流水失败: %s", e)
        return []
    out = []
    for r in rows or []:
        out.append({
            'id': int(r.get('id') or 0),
            'version': int(r.get('version') or 0),
            'name': r.get('name') or '',
            'level': r.get('level') or '',
            'started_at': r.get('started_at') or '',
            'duration_ms': int(r.get('duration_ms') or 0),
            'success': bool(int(r.get('success') or 0)),
            'source': r.get('source') or '',
            'operator': r.get('operator') or '',
            'ticket': r.get('ticket') or '',
            'reason': r.get('reason') or '',
            'error': r.get('error') or '',
            'backup': r.get('backup') or '',
            'db_type': r.get('db_type') or '',
            'app_version': r.get('app_version') or '',
        })
    return out


# ── 执行前备份（可回退承诺的物化） ───────────────────────────

_BACKUP_PREFIX = 'zcbot-schema-'


def backup_snapshot(database, tag: str = '', keep: int = 5) -> dict:
    """执行 rewrite / destructive 前的备份。

    SQLite：``VACUUM INTO`` 在线快照（不需要停写、不受 WAL 影响），落在
    库文件同级的 ``backups/`` 目录，按 ``keep`` 轮转。
    MySQL：不在这里 dump（会长时间锁表且体积不可控），改为记录 binlog 位点
    作为恢复点 —— 前提是实例开启了 binlog；拿不到位点就明确告警让运维
    自己确认备份，不假装有备份。

    返回 ``{'ok', 'kind', 'path'|'position', 'note'}``。
    """
    db_type = getattr(database, 'db_type', '')
    stamp = datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')
    if db_type == 'mysql':
        position = ''
        try:
            row = database.query_one("SHOW MASTER STATUS")
            if row:
                position = f"{row.get('File', '')}:{row.get('Position', '')}"
        except Exception as e:
            logger.debug('[backup_snapshot] 捕获异常后按降级路径继续: %s', e)
            return {'ok': False, 'kind': 'binlog', 'position': '',
                    'note': f"无法读取 binlog 位点（{e}）；请自行确认实例备份后再继续"}
        if not position:
            return {'ok': False, 'kind': 'binlog', 'position': '',
                    'note': '实例未开启 binlog 或无权读取；请自行确认备份后再继续'}
        return {'ok': True, 'kind': 'binlog', 'position': position,
                'note': f'恢复点 binlog {position}'}

    path = ''
    try:
        # 数据库**实际打开**的路径优先。配置里的 `data/zcbot.db` 是相对值，
        # 连接层按 get_home() 解析成 <home>/data/zcbot.db；这里若对它做
        # os.path.abspath()，会被解析成 <cwd>/data/zcbot.db —— 两者在
        # 「工作目录 ≠ home」时（pip 安装态、systemd 的 WorkingDirectory、
        # 容器挂载）根本不是同一个文件。原实现正是这样：备份按 cwd 找库，
        # 找不到就打出「库文件不存在，跳过快照」然后**继续执行 destructive
        # 迁移**——等于把「可回退承诺」静默降级成没有备份。
        path = str(getattr(database, '_db_path', '') or '')
        if not path:
            path = str((getattr(database, 'config', {}) or {}).get('path') or '')
            if path and not os.path.isabs(path):
                # 与 framework/database/db_conn.py 的解析口径保持一致
                try:
                    from framework.config import get_home
                    path = os.path.normpath(os.path.join(get_home(), path))
                except Exception as _exc:
                    logger.debug('[backup_snapshot] 捕获异常后按降级路径继续: %s', _exc)
                    path = os.path.abspath(path)
        if not path:
            return {'ok': False, 'kind': 'file', 'path': '',
                    'note': '数据库路径未知，无法快照'}
        if not os.path.exists(path):
            return {'ok': False, 'kind': 'file', 'path': '',
                    'note': f'库文件不存在，跳过快照: {path}'}
        out_dir = os.path.join(os.path.dirname(path), 'backups')
        os.makedirs(out_dir, exist_ok=True)
        target = os.path.join(
            out_dir, f"{_BACKUP_PREFIX}{stamp}{('-' + tag) if tag else ''}.db")
        try:
            database.execute("VACUUM INTO %s", (target,))
        except Exception as ve:
            # 退化复制前必须把 WAL 中的已提交事务落到主库文件，否则副本会
            # 静默丢掉那批提交，运维以为有回退点，按它恢复才发现数据少了。
            try:
                import sqlite3
                conn = sqlite3.connect(path)
                try:
                    row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                finally:
                    conn.close()
                busy = int(row[0]) if row else 0
            except Exception as ce:
                busy = 1
                logger.warning("数据库迁移: VACUUM INTO 失败后 WAL checkpoint 不可用: %s", ce)
            wal_path = path + '-wal'
            if busy and os.path.exists(wal_path) and os.path.getsize(wal_path) > 0:
                return {'ok': False, 'kind': 'file', 'path': '',
                        'note': f'VACUUM INTO 失败（{ve}）且 WAL 无法 checkpoint，'
                                '副本不可信，已中止备份'}
            shutil.copy2(path, target)
            logger.warning("数据库迁移: VACUUM INTO 不可用，已 checkpoint WAL 后退化为"
                           "文件复制备份（%s）", ve)
        _prune_backups(out_dir, keep)
        logger.info("数据库迁移: 已备份到 %s", target)
        return {'ok': True, 'kind': 'file', 'path': target,
                'note': f'备份 {os.path.basename(target)}'}
    except Exception as e:
        logger.debug('[backup_snapshot] 捕获异常后按降级路径继续: %s', e)
        return {'ok': False, 'kind': 'file', 'path': '',
                'note': f'备份失败（{type(e).__name__}: {e}）'}


def _prune_backups(out_dir: str, keep: int) -> None:
    """只保留最近 keep 份，避免备份把磁盘吃满"""
    if keep is None or keep < 0:
        return
    try:
        files = sorted(
            (os.path.join(out_dir, f) for f in os.listdir(out_dir)
             if f.startswith(_BACKUP_PREFIX)),
            key=lambda p: os.path.getmtime(p), reverse=True)
    except Exception as _exc:
        logger.debug('[_prune_backups] 捕获异常后按降级路径继续: %s', _exc)
        return
    for old in files[keep:]:
        try:
            os.remove(old)
        except Exception as _exc:
            logger.debug('[_prune_backups] 捕获异常后按降级路径继续: %s', _exc)


# ── 注册表校验 ────────────────────────────────────────────────

def _sorted_registry(registry: Sequence[Migration]) -> list[Migration]:
    """按版本排序并校验：版本必须为正整数且不重复"""
    seen = set()
    for m in registry:
        if not isinstance(m.version, int) or m.version <= 0:
            raise ValueError(f"迁移版本号必须是正整数: {m.name} -> {m.version!r}")
        if m.version in seen:
            raise ValueError(
                f"迁移版本号重复: {m.version}（{m.name}）；"
                "并发开发时两人各加一版常撞号，统一在末尾追加并顺延")
        seen.add(m.version)
        if m.level not in _LEVEL_RANK:
            raise ValueError(
                f"迁移 {m.name} 的 level={m.level!r} 非法，只能是 {', '.join(LEVELS)}")
    return sorted(registry, key=lambda m: m.version)


def latest_version(registry: Sequence[Migration]) -> int | None:
    reg = list(registry)
    return max((m.version for m in reg), default=None)


def next_version(registry: Sequence[Migration]) -> int:
    """下一个可用版本号（新增迁移时用）"""
    # 【踩坑保佑】数据库迁移 已发布迁移不可变
    # 坑：改了等于没改  →  next_version
    #                    _ooOoo_
    #                   o8888888o
    #                   88" . "88
    #                   (| -_- |)
    #                    O\ = /O
    #                ____/`---'\____
    #              .   ' \\| |// `.
    #               / \\||| : |||// \
    #             / _||||| -:- |||||- \
    #               | | \\\ - /// | |
    #             | \_| ''\---/'' | |
    #              \ .-\__ `-` ___/-. /
    #           ___`. .' /--.--\ `. . __
    #        ."" '< `.___\_<|>_/___.' >'"".
    #       | | : `- \`.;`\ _ /`;.`/ - ` : | |
    #         \ \ `-. \_ __\ /__ _/ .-` / /
    # ======`-.____`-.___\_____/___.-`____.-'======
    #                    `=---='
    #
    # .............................................
    #          佛祖保佑             永无BUG

    return (latest_version(registry) or 0) + 1


# ── 授权判定 ──────────────────────────────────────────────────

def needs_approval(migration: Migration) -> bool:
    """destructive 一律要人工授权；additive / rewrite 不需要"""
    return migration.level == LEVEL_DESTRUCTIVE


def approval_gap(migration: Migration, context: MigrationContext) -> str:
    """返回「为什么不能执行」的原因；空串表示可以执行"""
    # 【踩坑保佑】v1.14.0 迁移分级
    # 坑：唯一标准：回滚这条语句要不要恢复数据  →  approval_gap
    #                    _ooOoo_
    #                   o8888888o
    #                   88" . "88
    #                   (| -_- |)
    #                    O\ = /O
    #                ____/`---'\____
    #              .   ' \\| |// `.
    #               / \\||| : |||// \
    #             / _||||| -:- |||||- \
    #               | | \\\ - /// | |
    #             | \_| ''\---/'' | |
    #              \ .-\__ `-` ___/-. /
    #           ___`. .' /--.--\ `. . __
    #        ."" '< `.___\_<|>_/___.' >'"".
    #       | | : `- \`.;`\ _ /`;.`/ - ` : | |
    #         \ \ `-. \_ __\ /__ _/ .-` / /
    # ======`-.____`-.___\_____/___.-`____.-'======
    #                    `=---='
    #
    # .............................................
    #          佛祖保佑             永无BUG

    if not needs_approval(migration):
        return ''
    if context.first_run:
        # 首次接管（库里没有任何账本记录）：历史迁移一次性收敛，见 run_pending
        return ''
    if not context.allow_destructive:
        return ('destructive 迁移不允许自动执行（ITIL 变更分级 / SOX 职责分离）：'
                '需人工执行 `python -m framework.database.migrate up '
                '--approve <变更单号> --reason "<原因>"`')
    if not (context.ticket or '').strip():
        return 'destructive 迁移必须提供变更单号（--approve <变更单号>）'
    return ''


# 账本丢失但库已被用过时的统一闸门原因（锁前与锁内两道闸门口径一致）
_LEDGER_WIPED_GAP = ('账本缺失但库内已有核心表和数据证据：需人工 baseline/授权'
                     '后才可执行有损/重写迁移')


# ── MySQL 命名锁 ──────────────────────────────────────────────

def _mysql_lock(database, timeout: int = 30):
    """占用 MySQL 命名锁，返回 (handle, ok, note)

    MySQL 的 GET_LOCK 是**连接级**锁，而 Database 每次执行都会把池连接归还，
    锁会随之释放，所以这里单开一条专用连接持有到迁移结束。
    拿不到锁能力（无驱动/权限不足）不算失败：退化为无锁执行并告警。
    """
    # 【踩坑保佑】v1.13.0 GET_LOCK 连接级锁
    # 坑：不能借池连接，Database执行完即归还  →  _mysql_lock
    #                    _ooOoo_
    #                   o8888888o
    #                   88" . "88
    #                   (| -_- |)
    #                    O\ = /O
    #                ____/`---'\____
    #              .   ' \\| |// `.
    #               / \\||| : |||// \
    #             / _||||| -:- |||||- \
    #               | | \\\ - /// | |
    #             | \_| ''\---/'' | |
    #              \ .-\__ `-` ___/-. /
    #           ___`. .' /--.--\ `. . __
    #        ."" '< `.___\_<|>_/___.' >'"".
    #       | | : `- \`.;`\ _ /`;.`/ - ` : | |
    #         \ \ `-. \_ __\ /__ _/ .-` / /
    # ======`-.____`-.___\_____/___.-`____.-'======
    #                    `=---='
    #
    # .............................................
    #          佛祖保佑             永无BUG

    conn = None
    cur = None
    got_lock = False
    handed_off = False
    try:
        cfg = getattr(database, 'config', {}) or {}
        conn = database._pymysql.connect(
            host=cfg.get('host', '127.0.0.1'),
            port=int(cfg.get('port', 3306)),
            user=cfg.get('user', 'root'),
            password=cfg.get('password', ''),
            charset='utf8mb4',
            autocommit=True,
        )
        cur = conn.cursor()
        cur.execute("SELECT GET_LOCK(%s, %s)", (_MYSQL_LOCK_NAME, timeout))
        row = cur.fetchone()
        if not row or int(row[0]) != 1:
            return None, False, f"等待命名锁超时（{timeout}s）"
        got_lock = True
        handed_off = True
        return (conn, cur), True, ''
    except Exception as e:
        logger.debug('[_mysql_lock] 捕获异常后按降级路径继续: %s', e)
        return None, True, f"命名锁不可用，已退化为无锁执行: {e}"
    finally:
        # 只有成功路径才把 handle 交给调用方释放；其余路径在此收干净，
        # 否则专用连接（以及已获取的命名锁）会随异常一直泄漏。
        if conn is not None and not handed_off:
            if got_lock and cur is not None:
                try:
                    cur.execute("SELECT RELEASE_LOCK(%s)", (_MYSQL_LOCK_NAME,))
                except Exception as _exc:
                    logger.debug('[_mysql_lock] 释放命名锁失败: %s', _exc)
            for obj in (cur, conn):
                if obj is None:
                    continue
                try:
                    obj.close()
                except Exception as _exc:
                    logger.debug('[_mysql_lock] 关闭对象失败: %s', _exc)


def _release_mysql_lock(handle) -> None:
    if not handle:
        return
    conn, cur = handle
    try:
        cur.execute("SELECT RELEASE_LOCK(%s)", (_MYSQL_LOCK_NAME,))
    except Exception as _exc:
        logger.debug('[_release_mysql_lock] 捕获异常后按降级路径继续: %s', _exc)
    finally:
        for closer in (cur.close, conn.close):
            try:
                closer()
            except Exception as _exc:
                logger.debug('[_release_mysql_lock] 捕获异常后按降级路径继续: %s', _exc)


# ── SQLite 跨进程文件锁 ───────────────────────────────────────

def _sqlite_lock_path(database) -> str:
    """锁文件路径：数据库文件旁的隐藏子目录，不落在可被 API 列出的目录里。"""
    db_path = getattr(database, '_db_path', None) or os.path.join('data', 'zcbot.db')
    db_dir = os.path.dirname(os.path.abspath(os.fspath(db_path)))
    return os.path.join(db_dir, _SQLITE_LOCK_DIR, _SQLITE_LOCK_FILE)


def _try_file_lock(fd) -> bool:
    """按平台打非阻塞文件锁；锁随 fd 关闭 / 进程退出自动释放，不看 PID。"""
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock_file(fd) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    if os.name == 'nt':
        import msvcrt
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)


def _release_sqlite_lock(handle) -> None:
    if handle is None:
        return
    try:
        _unlock_file(handle)
    except Exception as _exc:
        logger.debug('[_release_sqlite_lock] 捕获异常后按降级路径继续: %s', _exc)
    finally:
        try:
            os.close(handle)
        except Exception as _exc:
            logger.debug('[_release_sqlite_lock] 捕获异常后按降级路径继续: %s', _exc)


def _sqlite_lock(database, timeout: float = 30):
    """占用 SQLite 迁移文件锁，返回 (handle, ok, note)。

    与 MySQL 版对齐：拿不到锁就轮询等待，超时按既有降级风格返回
    ``(None, True, note)`` —— 显式写日志并标明「无锁执行」，不静默继续。
    """
    try:
        lock_path = _sqlite_lock_path(database)
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    except Exception as e:
        note = f"迁移文件锁不可用，已退化为无锁执行: {e}"
        logger.warning('数据库迁移: %s', note)
        return None, True, note

    try:
        # Windows 的 msvcrt.locking 锁的是字节区间，先保证第 0 字节存在。
        if os.fstat(fd).st_size == 0:
            os.write(fd, b'\x00')
        deadline = time.monotonic() + max(0.0, float(timeout or 0))
        while True:
            if _try_file_lock(fd):
                return fd, True, ''
            remain = deadline - time.monotonic()
            if remain <= 0:
                note = f"等待迁移文件锁超时（{timeout}s），已退化为无锁执行"
                logger.warning('数据库迁移: %s', note)
                _release_sqlite_lock(fd)
                return None, True, note
            time.sleep(min(_SQLITE_LOCK_POLL_SECONDS, remain))
    except Exception as e:
        note = f"迁移文件锁不可用，已退化为无锁执行: {e}"
        logger.warning('数据库迁移: %s', note)
        _release_sqlite_lock(fd)
        return None, True, note


# ── 主流程 ────────────────────────────────────────────────────

def _empty_report(database, registry) -> dict:
    return {
        'ok': True,
        'db_type': getattr(database, 'db_type', 'unknown'),
        'ledger': False,
        'runs_ledger': False,
        'current': None,
        'latest': latest_version(registry),
        'applied': [],
        'skipped': 0,
        'pending': [],
        'failed': [],
        'blocked': [],
        'drift': [],
        'backup': '',
        'first_run': False,
        'elapsed_ms': 0,
    }


def _block_on_ledger_error(report: dict, started: float, exc: Exception) -> dict:
    """账本读不出来就失败关闭：不执行任何迁移，也不给首次接管授权。"""
    reason = f'账本读取失败，禁止按首次接管执行: {exc}'
    report['ok'] = False
    report['blocked'].append({
        'version': 0, 'name': '(ledger)', 'level': LEVEL_DESTRUCTIVE,
        'reason': reason})
    report['elapsed_ms'] = int((time.time() - started) * 1000)
    logger.error("数据库迁移被账本读取失败拦下: %s", exc)
    return report


def plan(database, registry: Sequence[Migration],
         context: MigrationContext | None = None) -> dict:
    """干跑（dry run）：列出「将要执行什么、是否需要授权、会不会备份」。

    不执行任何迁移体、不写账本，供上线前评审与 CI 使用。
    """
    ctx = context or MigrationContext(source='plan')
    reg = _sorted_registry(registry)
    ledger = False
    try:
        ledger = database.table_exists(LEDGER_TABLE)
    except Exception as _exc:
        logger.debug('[plan] 捕获异常后按降级路径继续: %s', _exc)
        ledger = False
    rows = _ledger_rows(database) if ledger else {}
    done = {v for v, r in rows.items() if r['success']}

    steps = []
    for m in reg:
        if m.version in done:
            continue
        gap = approval_gap(m, ctx)
        steps.append({
            'version': m.version,
            'name': m.name,
            'description': m.description,
            'level': m.level,
            'requires_approval': needs_approval(m),
            'blocked_reason': gap,
            'will_backup': bool(ctx.backup) and m.level != LEVEL_ADDITIVE,
        })
    return {
        'ok': all(not s['blocked_reason'] for s in steps),
        'db_type': getattr(database, 'db_type', 'unknown'),
        'ledger': ledger,
        'current': max(done) if done else None,
        'latest': latest_version(reg),
        'pending_count': len(steps),
        'steps': steps,
        'context': {'source': ctx.source, 'operator': ctx.operator,
                    'ticket': ctx.ticket,
                    'allow_destructive': ctx.allow_destructive,
                    'backup': ctx.backup},
    }


def run_pending(database, registry: Sequence[Migration],
                context: MigrationContext | None = None,
                lock_timeout: int = 30) -> dict:
    """把注册表里尚未成功应用、且已获授权的迁移按序执行，返回执行报告。

    不抛异常（除非注册表本身非法）：单条迁移失败记入 ``failed`` 并**停止**
    后续迁移（后面的版本可能依赖它）；未获授权的 destructive 迁移记入
    ``blocked`` 并停止，由调用方决定告警级别与退出码。
    """
    # 【踩坑保佑】v1.14.0 账本读取显式列清单
    # 坑：老库缺新列整表读失败，误判一版都没应用  →  run_pending
    #                    _ooOoo_
    #                   o8888888o
    #                   88" . "88
    #                   (| -_- |)
    #                    O\ = /O
    #                ____/`---'\____
    #              .   ' \\| |// `.
    #               / \\||| : |||// \
    #             / _||||| -:- |||||- \
    #               | | \\\ - /// | |
    #             | \_| ''\---/'' | |
    #              \ .-\__ `-` ___/-. /
    #           ___`. .' /--.--\ `. . __
    #        ."" '< `.___\_<|>_/___.' >'"".
    #       | | : `- \`.;`\ _ /`;.`/ - ` : | |
    #         \ \ `-. \_ __\ /__ _/ .-` / /
    # ======`-.____`-.___\_____/___.-`____.-'======
    #                    `=---='
    #
    # .............................................
    #          佛祖保佑             永无BUG

    ctx = context or MigrationContext(source='unknown')
    base_ctx = ctx
    reg = _sorted_registry(registry)
    report = _empty_report(database, reg)
    started = time.time()

    report['ledger'] = ensure_ledger(database)
    report['runs_ledger'] = ensure_runs(database) if report['ledger'] else False
    try:
        rows = _ledger_rows(database, strict=True) if report['ledger'] else {}
    except _LedgerReadError as exc:
        return _block_on_ledger_error(report, started, exc)
    done = {v for v, r in rows.items() if r['success']}

    # 首次接管：账本里一条记录都没有（新库，或升级上来的老库）。
    # 此时不存在「上一个已批准的版本」可以保护，历史迁移又是一贯幂等执行的，
    # 若把它们拦在授权闸门外，安装/升级会卡在半途（连 additive 都跑不完）。
    # 故首次接管允许一次性收敛，但明确告警并写入流水备注；此后的 destructive
    # 迁移一律走人工授权。等价于 Flyway 的 baselineOnMigrate。
    first_run = not rows
    ledger_wiped_with_data = False
    if first_run:
        # 账本为空也可能是「已初始化过的库把账本/标记弄丢了」，不是全新安装。
        # 区分两条线：
        #   - 标记缺失 + 核心表齐全 + 有数据证据：账本/标记被删，禁止首次接管放行
        #     destructive；
        #   - 标记是 auto_init 在「标记缺失但库已被用过」时补写的（payload 带
        #     evidence）：同样按账本缺失处理 —— 这条覆盖真实启动路径，启动前
        #     auto_init 会先把标记补齐，run_pending 看到的并非 None。
        # 从没建过账本的老库只有少数表，核心表不齐全，仍走首次接管收敛；
        # 全新安装写入的标记没有 evidence 字段，不受影响。显式 reset 让位。
        try:
            from .init_db import _REQUIRED_TABLES
            from .integrity import has_data_evidence, read_marker, reset_requested
            marker = read_marker(database)
            marker_backfilled = bool(marker and marker.get('evidence'))
            present = sum(1 for t in _REQUIRED_TABLES if database.table_exists(t))
            complete_core = present == len(_REQUIRED_TABLES)
            suspicious = ((marker is None and complete_core) or marker_backfilled)
            if (suspicious
                    and not reset_requested(database)
                    and has_data_evidence(database) is True):
                ledger_wiped_with_data = True
                first_run = False
        except Exception as e:
            logger.warning('数据库迁移: 首次接管数据证据检查失败，按首次接管继续: %s', e)
    if first_run:
        ctx = replace(ctx, allow_destructive=True, first_run=True,
                      reason=ctx.reason or '首次接管，历史迁移一次性收敛')
        report['first_run'] = True
        if any(m.level == LEVEL_DESTRUCTIVE for m in reg):
            logger.warning(
                "数据库迁移: 首次接管该库（无迁移账本），历史迁移将一次性执行收敛"
                "（含 destructive 级）：%s。此后新增的 destructive 迁移必须人工授权。",
                ', '.join('v%d %s' % (m.version, m.name) for m in reg
                          if m.level == LEVEL_DESTRUCTIVE))
    elif ledger_wiped_with_data:
        report['ledger_wiped_with_data'] = True
        logger.error(
            "数据库迁移: 账本为空但库内已有核心表和数据，按账本缺失处理："
            "有损/重写迁移必须人工 baseline/授权后才可执行")

    # 校验和漂移：已应用的迁移被改动 —— 报错、不重跑（不可变原则）
    reaccepted = []
    for m in reg:
        row = rows.get(m.version)
        if not row or not row['success'] or row['origin'] == ORIGIN_BASELINE:
            continue
        recorded, algo = row['checksum'], row.get('checksum_algo') or ''
        verdict, upgrade = resolve_recorded_checksum(recorded, m, algo)
        if upgrade:
            # 老账本按旧算法记的：换成新算法值，只转换一次
            _upgrade_checksum(database, m, upgrade,
                              reaccepted if verdict == 'reaccepted' else None)
        if verdict == 'drift':
            report['drift'].append({
                'version': m.version, 'name': m.name,
                'recorded': recorded[:12], 'actual': checksum_of(m)[:12],
            })
            logger.error(
                "数据库迁移: v%d %s 的内容与账本校验和不一致（已应用 %s / 当前 %s）。"
                "已应用的迁移必须不可变：若确需调整，请新增一版迁移，不要改旧版。",
                m.version, m.name, recorded[:12], checksum_of(m)[:12])

    if reaccepted:
        logger.warning(
            "数据库迁移: 校验和算法升级（函数源码文本 → AST 结构哈希），%d 条已应用迁移"
            "按当前源码重新认定：%s。旧算法把注释/空行也算进哈希，又无法反推当时源码，"
            "只能一次性重新基线；此后按新算法严格比对，改注释/排版不再误报 drift。",
            len(reaccepted), ', '.join(reaccepted))

    # 上次执行在 apply 中途被杀：账本停在 running（success=0），DDL 可能已
    # 部分生效。迁移体要求幂等，本轮重跑是安全的，但不能静默当「从未执行」。
    interrupted = []
    if report['ledger']:
        interrupted = [
            {'version': v, 'name': r.get('name', '')}
            for v, r in rows.items()
            if not r['success'] and str(r.get('note') or '').startswith('running')]
    report['interrupted'] = interrupted
    if interrupted:
        logger.error(
            "数据库迁移: 检测到 %s 上次执行在 apply 中断（DDL 可能已部分生效）；"
            "本轮按幂等语义重跑并覆盖账本",
            ', '.join('v%d %s' % (x['version'], x['name']) for x in interrupted))

    report['current'] = max(done) if done else None
    report['pending'] = [
        {'version': m.version, 'name': m.name, 'description': m.description,
         'level': m.level}
        for m in reg if m.version not in done]
    if not report['pending']:
        report['skipped'] = len(reg)
        report['elapsed_ms'] = int((time.time() - started) * 1000)
        return report

    # 闸门在拿锁之前先判一次：拒绝得快，也不白占锁。账本缺失场景要放行
    # additive（老库升级不能卡在半途），有损/重写留给循环里那道专用闸门。
    gate = (None if ledger_wiped_with_data else
            next((m for m in reg
                  if m.version not in done and approval_gap(m, ctx)), None))
    if gate is not None:
        reason = approval_gap(gate, ctx)
        report['ok'] = False
        report['blocked'].append({
            'version': gate.version, 'name': gate.name,
            'level': gate.level, 'reason': reason})
        _record_run(database, gate, ctx, _now(), 0, False,
                    error=f'blocked: {reason}')
        logger.error("数据库迁移被授权闸门拦下: v%d %s（%s）— %s",
                     gate.version, gate.name, gate.level, reason)
        report['elapsed_ms'] = int((time.time() - started) * 1000)
        return report

    lock_handle, lock_ok, lock_note = None, True, ''
    sqlite_lock_handle = None
    with _PROCESS_LOCK:
        if getattr(database, 'db_type', '') == 'mysql':
            lock_handle, lock_ok, lock_note = _mysql_lock(database, lock_timeout)
        elif getattr(database, 'db_type', '') == 'sqlite':
            sqlite_lock_handle, lock_ok, lock_note = _sqlite_lock(database, lock_timeout)
        try:
            if not lock_ok:
                # 另一个节点正在迁移：本节点不抢，但要明确告警（schema 可能仍是旧的）
                report['ok'] = False
                report['failed'].append({
                    'version': 0, 'name': '(lock)', 'error': lock_note})
                logger.error("数据库迁移: %s，本次跳过待应用迁移 %s",
                             lock_note, [p['version'] for p in report['pending']])
                return report
            if lock_note:
                logger.debug("数据库迁移: %s", lock_note)

            # 拿到锁后重读账本：可能别的进程刚跑完
            if report['ledger']:
                try:
                    rows = _ledger_rows(database, strict=True)
                except _LedgerReadError as exc:
                    return _block_on_ledger_error(report, started, exc)
                done = {v for v, r in rows.items() if r['success']}
                if report['first_run'] and rows:
                    # 锁等待期间别的节点已接管：撤销首次接管授权，重新过闸门
                    ctx = base_ctx
                    report['first_run'] = False
                    ledger_wiped_with_data = False
            report['pending'] = [
                {'version': m.version, 'name': m.name, 'description': m.description,
                 'level': m.level}
                for m in reg if m.version not in done]

            backed_up = False
            for m in reg:
                if m.version in done:
                    report['skipped'] += 1
                    continue
                if ledger_wiped_with_data and m.level in (LEVEL_DESTRUCTIVE, LEVEL_REWRITE):
                    gap = _LEDGER_WIPED_GAP
                    report['ok'] = False
                    report['blocked'].append({
                        'version': m.version, 'name': m.name,
                        'level': m.level, 'reason': gap})
                    _record_run(database, m, ctx, _now(), 0, False,
                                error=f'blocked: {gap}')
                    logger.error("数据库迁移被账本缺失闸门拦下: v%d %s — %s",
                                 m.version, m.name, gap)
                    break
                gap = approval_gap(m, ctx)
                if gap:
                    report['ok'] = False
                    report['blocked'].append({
                        'version': m.version, 'name': m.name,
                        'level': m.level, 'reason': gap})
                    _record_run(database, m, ctx, _now(), 0, False,
                                error=f'blocked: {gap}')
                    logger.error("数据库迁移被授权闸门拦下: v%d %s — %s",
                                 m.version, m.name, gap)
                    break

                # 有损/重写类变更先留退路（同一轮只备一次，够用且省磁盘）
                if ctx.backup and m.level != LEVEL_ADDITIVE and not backed_up:
                    snap = backup_snapshot(database, tag=f'v{m.version}',
                                           keep=ctx.keep_backups)
                    backed_up = True
                    report['backup'] = snap.get('path') or snap.get('position') or ''
                    if snap.get('ok'):
                        logger.info("数据库迁移: v%d 执行前备份完成 — %s",
                                    m.version, snap.get('note'))
                    else:
                        reason = ('执行前备份失败，已中止有损迁移: '
                                  f"{snap.get('note') or '无可用快照'}")
                        report['ok'] = False
                        report['blocked'].append({
                            'version': m.version, 'name': m.name,
                            'level': m.level, 'reason': reason})
                        _record_run(database, m, ctx, _now(), 0, False,
                                    error=f'blocked: {reason}')
                        logger.error("数据库迁移: v%d 执行前备份未完成 — %s",
                                     m.version, snap.get('note'))
                        break

                csum = checksum_of(m) if report['ledger'] else ''
                started_at = _now()
                t0 = time.time()
                backup_ref = report['backup'] if m.level != LEVEL_ADDITIVE else ''
                # 两阶段记账 ①：apply 之前先落 running。MySQL DDL 不是事务性的，
                # 进程若在 apply 中途被杀，旧实现账本里一片空白，运维无法判断
                # 该版本是否曾经执行过；现在至少留下可审计的痕迹（② 在成功
                # 路径覆盖为 success=1，失败路径覆盖为 success=0 + 错误）。
                if report['ledger']:
                    try:
                        _write_record(database, m, csum, 0, False,
                                      note='running', context=ctx)
                    except Exception as we:
                        logger.warning(
                            "数据库迁移: v%d %s 预写 running 失败（不阻塞执行）: %s",
                            m.version, m.name, we)
                try:
                    m.apply(database)
                except Exception as e:
                    cost = int((time.time() - t0) * 1000)
                    err = f"{type(e).__name__}: {e}"
                    report['ok'] = False
                    report['failed'].append(
                        {'version': m.version, 'name': m.name, 'error': err[:300]})
                    logger.error(
                        "数据库迁移失败: v%d %s（%dms）— %s；后续迁移已停止，"
                        "下次启动会自动重试（迁移必须幂等）",
                        m.version, m.name, cost, err)
                    if report['ledger']:
                        try:
                            _write_record(database, m, csum, cost, False, err,
                                          context=ctx)
                        except Exception as we:
                            logger.warning("数据库迁移: 失败记录写账本失败: %s", we)
                    _record_run(database, m, ctx, started_at, cost, False,
                                error=err, backup=backup_ref)
                    break
                cost = int((time.time() - t0) * 1000)
                report['applied'].append(
                    {'version': m.version, 'name': m.name,
                     'level': m.level, 'duration_ms': cost})
                if report['ledger']:
                    try:
                        _write_record(database, m, csum, cost, True, context=ctx)
                    except Exception as we:
                        # DDL 已生效但账本没记上：下次启动会把它当 pending 重跑，
                        # 非幂等迁移会二次执行并可能卡住后续所有版本。旧实现只
                        # 打 warning 还照常报「已应用」+ ok=True，运维完全无感。
                        logger.error(
                            "数据库迁移: v%d %s 已应用但账本写入失败，本轮中止：%s"
                            "（下次启动可能重复执行该迁移，请检查账本表后重试）",
                            m.version, m.name, we)
                        report['ok'] = False
                        report['failed'].append({
                            'version': m.version, 'name': m.name,
                            'error': f'ledger write failed: {we}'})
                        _record_run(database, m, ctx, started_at, cost, False,
                                    error=f'ledger write failed: {we}',
                                    backup=backup_ref)
                        break
                _record_run(database, m, ctx, started_at, cost, True,
                            backup=backup_ref)
                logger.info("数据库迁移: v%d %s 已应用（%dms，%s）",
                            m.version, m.name, cost, m.level)
        finally:
            _release_mysql_lock(lock_handle)
            _release_sqlite_lock(sqlite_lock_handle)
            if report['ledger']:
                rows = _ledger_rows(database)
                done = {v for v, r in rows.items() if r['success']}
                report['current'] = max(done) if done else None
            report['elapsed_ms'] = int((time.time() - started) * 1000)

    return report


def status(database, registry: Sequence[Migration],
           context: MigrationContext | None = None,
           run_limit: int = 20) -> dict:
    """只读状态：当前版本 / 待应用（含级别与授权要求）/ 漂移 / 历史 / 流水"""
    ctx = context or MigrationContext(source='status')
    reg = _sorted_registry(registry)
    latest = latest_version(reg)
    ledger = False
    try:
        ledger = database.table_exists(LEDGER_TABLE)
    except Exception as _exc:
        logger.debug('[status] 捕获异常后按降级路径继续: %s', _exc)
        ledger = False

    rows = _ledger_rows(database) if ledger else {}
    done = {v for v, r in rows.items() if r['success']}
    # 与 run_pending 保持一致：无账本记录的库属于「首次接管」，历史迁移会一次性收敛
    if not rows:
        ctx = replace(ctx, allow_destructive=True, first_run=True)
    drift = []
    for m in reg:
        row = rows.get(m.version)
        if not row or not row['success'] or row['origin'] == ORIGIN_BASELINE:
            continue
        recorded, algo = row['checksum'], row.get('checksum_algo') or ''
        verdict, _ = resolve_recorded_checksum(recorded, m, algo)
        if verdict == 'drift':
            drift.append({'version': m.version, 'name': m.name,
                          'recorded': recorded[:12], 'actual': checksum_of(m)[:12]})

    pending = []
    for m in reg:
        if m.version in done:
            continue
        gap = approval_gap(m, ctx)
        pending.append({
            'version': m.version, 'name': m.name,
            'description': m.description, 'level': m.level,
            'requires_approval': needs_approval(m),
            'blocked_reason': gap,
        })
    # 账本里 level 可能来自旧版本的默认值；展示时以注册表为准（不改历史行）
    level_by_version = {m.version: m.level for m in reg}
    history = [dict(rows[v], level=level_by_version.get(v, rows[v]['level']))
               for v in sorted(rows, reverse=True)]
    blocked = [p for p in pending if p['blocked_reason']]

    return {
        'ok': not drift and not blocked,
        'ledger': ledger,
        'db_type': getattr(database, 'db_type', 'unknown'),
        'current': max(done) if done else None,
        'latest': latest,
        'applied_count': len(done),
        'total': len(reg),
        'pending': pending,
        'blocked': blocked,
        'drift': drift,
        'history': history,
        'runs': runs(database, run_limit) if ledger else [],
    }


def verify(database, registry: Sequence[Migration],
           context: MigrationContext | None = None) -> dict:
    """变更后自检（post-implementation review）：结构是否真的到位。

    三查：账本版本 vs 代码版本、必需的框架表是否齐全、是否还有未授权迁移。
    返回 ``{'ok', 'problems': [...]}``，可直接进 CI 或启动自检。
    """
    ctx = context or MigrationContext(source='verify')
    st = status(database, registry, ctx, run_limit=0)
    problems = []
    if st['latest'] and (st['current'] or 0) < (st['latest'] or 0):
        problems.append(
            f"结构落后于代码：账本 v{st['current']} < 代码 v{st['latest']}")
    if st['drift']:
        problems.append(f"校验和漂移 {len(st['drift'])} 处")
    if st['blocked']:
        problems.append("未授权迁移 %d 条：%s" % (
            len(st['blocked']),
            ', '.join('v%d' % p['version'] for p in st['blocked'])))
    try:
        from framework.database.init_db import missing_required_tables
        missing = missing_required_tables(database, include_extension=True)
        if missing:
            problems.append(f"缺失表 {len(missing)} 张：{', '.join(missing[:5])}")
    except Exception as e:
        logger.warning('[verify] 捕获异常后按降级路径继续: %s', e)
        problems.append(f"结构自检失败：{type(e).__name__}: {e}")
    return {'ok': not problems, 'problems': problems,
            'current': st['current'], 'latest': st['latest']}


def stamp(database, registry: Sequence[Migration], version: int,
          context: MigrationContext | None = None) -> dict:
    """基线认定：把 1..version 记为已应用（不执行迁移体）

    用途只有一个 —— 接管一个「schema 早已是目标状态、但没有账本」的老库，
    避免首次启动把历史迁移重跑一遍。前提是运维确认该库结构确实等于该版本，
    否则会把缺陷永久记账掩盖掉。这条操作本身也进执行流水（origin=baseline）。
    """
    ctx = context or MigrationContext(source='baseline')
    reg = _sorted_registry(registry)
    if latest_version(reg) is not None and version > latest_version(reg):
        raise ValueError(f"基线版本 {version} 超过最新版本 {latest_version(reg)}")
    if not ensure_ledger(database):
        raise RuntimeError(f"账本表 {LEDGER_TABLE} 不可用，无法记录基线")
    ensure_runs(database)
    stamped = []
    for m in reg:
        if m.version > version:
            break
        _write_record(database, m, checksum_of(m), 0, True,
                      note=f'baseline to v{version}', origin=ORIGIN_BASELINE,
                      context=ctx)
        _record_run(database, m, ctx, _now(), 0, True,
                    error='', backup='')
        stamped.append(m.version)
    logger.info("数据库迁移: 已基线认定到 v%s（记录 %d 版，未执行迁移体）",
                version, len(stamped))
    return {'ok': True, 'baseline': version, 'stamped': stamped}
