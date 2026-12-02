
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

"""
数据库操作模块
支持 SQLite（默认）和 MySQL（可选），自动适配。

设计原则：
- 默认使用 SQLite —— 零配置开箱即用，但仅适合小环境与开发环境（单写多读）；
  多群、高并发、多进程等大环境请配置 database.type: mysql（见 docs/进阶/数据库.md）
- 自动处理 %s → ? 占位符转换（插件无需修改 SQL 方言）
- 自动处理 DDL 语法差异（ENGINE=、COMMENT、AUTO_INCREMENT 等）
- 自动处理 NOW() → datetime 参数转换

模块拆分（史山剥离）：
- dialect.py  SQL 方言翻译（纯函数）
- schema.py   自动建表 + 运行时迁移
- db.py       连接管理（Database）+ 查询/执行/事务 + 全局单例
"""
import hashlib
import logging
import os
import re
import threading
import time
import weakref
from datetime import datetime
from contextlib import contextmanager
from threading import local

from framework.paths import home_dir

from .dialect import (
    _replace_now,
    _translate_sql_for_mysql,
    _translate_sql_for_postgres,
    _translate_sql_for_sqlite,
    escape_mysql_literal_percent,
)
from .schema import _auto_create_tables

logger = logging.getLogger('zcbot')

# MySQL 连接断开类错误码（触发自动重连）——定义在 db_conn，此处 re-export 兼容旧导入
from framework.database.db_conn import (
    _MYSQL_RECONNECT_ERRORS,
    _MYSQL_RECONNECT_KEYWORDS,
)

# ── 数据库引擎 ──────────────────────────────────────────────────────
from .db_conn import DatabaseConnMixin, _close_conns_at_collect
from .storage import create_storage


def _is_readonly_error(err) -> bool:
    """判定是否为 SQLITE_READONLY 类错误（只读挂载 / 文件只读属性 / 写入被拒）。

    SQLite 与 MySQL 的措辞不同，统一按关键字判定：
      - SQLite: "attempt to write a readonly database"
      - MySQL : "The MySQL server is running with the --read-only option"
    这类错误与"SQL 写错、唯一约束冲突"有本质区别——它意味着**本次运行的写入
    不会落盘**，必须让运维看见，而不是让它混在普通异常里。
    """
    # 精确错误码优先（审计 D-3-1）：原来的 'readonly' in str(err) 会把
    # "Unknown column 'readonly'" 这类普通 SQL 错误误升级为全局只读降级。
    sqlite_name = getattr(err, 'sqlite_errorname', None)
    if sqlite_name == 'SQLITE_READONLY':
        return True
    args = getattr(err, 'args', None)
    if args and isinstance(args[0], int):
        # MySQL 1290=--read-only, 1036=table is read only
        if args[0] in (1290, 1036):
            return True
    s = str(err).lower()
    # 文本兜底只认完整固定短语，不匹配用户回显值里的子串
    return ('attempt to write a readonly database' in s
            or 'is running with the --read-only option' in s
            or 'table is read only' in s)


def _emergency_recover(err, db_path, source='db'):
    """明确的损坏异常走备份 + 官方恢复 + 故意崩溃退出；其余交回调用方。

    不能在查询/写入失败后悄悄换成降级库：那会让运维以为写入仍落在主库上。
    恢复后写一份崩溃日志（计入原生崩溃守卫）再退出；守护脚本拉起时若计数
    到了上限，框架直接进安全模式假启动——进程活着但不加载插件、不写库，
    直到人工核对数据并清掉崩溃计数。
    """
    try:
        from . import recovery
        if not recovery.is_corruption(err):
            return False
    except Exception as import_err:
        logger.error('应急恢复模块不可用（%s: %s）',
                     type(import_err).__name__, import_err)
        return False

    path = str(db_path or '')
    if path and not os.path.isabs(path):
        path = os.path.join(home_dir(), path)
    logger.error('检测到数据库损坏（%s: %s，来源 %s），进入应急恢复流程',
                 type(err).__name__, err, source)

    report = None
    try:
        report = recovery.run_recovery(path)
    except Exception as rec_exc:
        logger.error('应急恢复流程自身失败（%s: %s）',
                     type(rec_exc).__name__, rec_exc)
        report = {'status': 'recovery-error', 'ok': False,
                  'db_path': path, 'note': '%s: %s'
                  % (type(rec_exc).__name__, rec_exc)}
    try:
        recovery.perform_exit(report)
    except Exception as exit_exc:
        # 正常情况下 perform_exit 用 os._exit 不会返回；到这里说明是测试替身
        # 或退出被拦截。不能吞掉后返回 True——那会诱导调用方以为已处理（审计 D-3-2）。
        logger.error('退出动作失败（%s: %s）', type(exit_exc).__name__, exit_exc)
        raise RuntimeError(
            f'应急恢复的退出动作失败: {type(exit_exc).__name__}: {exit_exc}'
        ) from exit_exc
    return True


class Database(DatabaseConnMixin):
    """
    数据库连接管理器
    支持 SQLite（默认，小环境/开发环境）和 MySQL（可选，大环境）
    """

    def __init__(self, config: dict):
        self.config = config
        self.db_type = config.get('type', 'sqlite').lower()
        if self.db_type == 'pgsql':
            self.db_type = 'postgres'
        self._local = local()
        # SQLite 连接登记表：线程本地连接在 Database 被回收 / 进程退出时统一关闭，
        # 否则 sqlite3 在 dealloc 时抛 ResourceWarning: unclosed database，
        # Windows 上文件句柄还会挂着导致库文件删不掉。
        self._sqlite_conns = []
        self._conns_lock = threading.Lock()
        self._finalizer = weakref.finalize(
            self, _close_conns_at_collect, self._sqlite_conns, self._conns_lock)
        # MySQL 连接保活/重连配置
        self._ping_interval = float(config.get('ping_interval', 5.0))   # 空闲多久 ping 一次检测连接是否存活
        self._connect_timeout = float(config.get('connect_timeout', 10))  # 建立连接超时（秒）
        self._read_timeout = float(config.get('read_timeout', 30))     # 读超时（秒），避免断连后无限卡住
        self._write_timeout = float(config.get('write_timeout', 30))   # 写超时（秒）
        self._max_reconnect = int(config.get('max_reconnect', 3))      # 单次操作最大自动重连次数
        # MySQL 连接池参数（DBUtils PooledDB，替代每线程一连接方案）
        self._pool_max = int(config.get('pool_size', 10) or 10)           # 最大连接数
        self._pool_min_cached = int(config.get('min_cached', 0) or 0)     # 最小空闲连接
        self._pool_max_cached = int(config.get('max_cached', 0) or 0)     # 最大空闲连接
        self._pool_wait_timeout = float(config.get('pool_wait_timeout', 30) or 30)  # 池满等待超时（秒）
        if self._pool_max_cached <= 0:
            # 未配置时默认与最大连接数一致（避免默认 0 导致空闲连接被全部回收、频繁新建）
            self._pool_max_cached = self._pool_max
        self._pool = None
        # 持久化降级标记：卷变只读时置位，恢复可写后清除（详见 persist_degraded）
        self._persist_degraded = False
        # 运行期核心表缺失清单：由 init_db 在「已初始化但表丢失」时写入，
        # 供 /readyz 与 WebUI 直接展示，不依赖翻日志。
        self.schema_incomplete = []
        # 启动期元数据快照：把「逐表 table_exists / 逐列 table_has_column」
        # 合并成一次批量探测。命中快照时零 DB 往返；DDL 由 _note_ddl 增量
        # 维护或整体失效，避免快照与真实结构分叉。None = 未加载（惰性）。
        self._schema_meta = None
        self._schema_meta_lock = threading.RLock()

        if self.db_type == 'mysql':
            self._init_mysql()
        elif self.db_type == 'postgres':
            self._init_postgres()
        else:
            # 启动警告：SQLite 模式下配置了 MySQL 字段，字段将被忽略
            mysql_only = ['host', 'port', 'user', 'password']
            configured = [k for k in mysql_only if config.get(k) not in (None, '')]
            if configured:
                logger.warning(
                    f"检测到 database.type = sqlite，但配置了 MySQL 字段（{', '.join(configured)}），"
                    f"这些字段将被忽略。如果要用 MySQL，请将 type 改为 mysql。"
                )
            self._init_sqlite()
            logger.info(
                "SQLite 模式：单文件零配置，仅适合小环境/开发环境（单写多读）；"
                "多群、高并发、多进程等大环境请切换 database.type: mysql"
                "（见 docs/进阶/数据库.md）"
            )

    # ── 方言翻译统一入口（消解散落的 if db_type 分支）────────────

    def _translate_sql(self, sql: str) -> str:
        """按当前方言翻译 SQL（查询类语句）"""
        if self.db_type == 'sqlite':
            return _translate_sql_for_sqlite(sql)
        if self.db_type == 'postgres':
            return _translate_sql_for_postgres(sql)
        return _translate_sql_for_mysql(sql)

    def _translate_write_sql(self, sql: str, params=None):
        """写语句预处理：SQLite 下先展开 NOW()（保持 %s 与参数交错顺序），再做方言翻译"""
        if self.db_type == 'sqlite' and 'NOW()' in sql.upper():
            sql, params = _replace_now(sql, params)
        return self._translate_sql(sql), params

    def _translate_write_many(self, sql: str, params_list: list):
        """批量写语句预处理：SQLite 下逐行展开 NOW()，再做方言翻译"""
        if self.db_type == 'sqlite' and 'NOW()' in sql.upper():
            new_sql, _ = _replace_now(sql, params_list[0] if params_list else None)
            params_list = [_replace_now(sql, p)[1] for p in params_list]
            sql = new_sql
        return self._translate_sql(sql), params_list

    def _exec(self, cursor, sql: str, params=None):
        """执行 sql，自动处理 params 为 None 的情况"""
        if params is not None:
            if self.db_type == 'mysql' and not isinstance(params, dict):
                sql = escape_mysql_literal_percent(sql)
            cursor.execute(sql, params)
        else:
            cursor.execute(sql)

    # ── 公开 API ──────────────────────────────────────────────────

    def query(self, sql: str, params: tuple = None) -> list:
        """查询多条记录，返回 list[dict]"""
        def _do(sql, params):
            conn = self._get_conn()
            cursor = conn.cursor()
            try:
                self._exec(cursor, self._translate_sql(sql), params)
                rows = cursor.fetchall()
                if self.db_type == 'sqlite':
                    return [dict(r) for r in rows]
                # pymysql 的空结果集是 ()，非空是 list；公开契约是 list[dict]，
                # 不能让调用方对空结果拿到 tuple（判定方式随是否有行而变）。
                return list(rows)
            finally:
                cursor.close()
                if self.db_type in ('mysql', 'postgres') and not getattr(
                        self._local, 'in_txn', False):
                    # 归还连接池（而非真关闭）；事务内连接被 pin，归还要等 transaction() 统一做
                    self._return_conn(conn)
        try:
            return self._run_with_reconnect(_do, sql, params)
        except Exception as e:
            _emergency_recover(e, getattr(self, '_db_path', None), source='query')
            raise

    def query_one(self, sql: str, params: tuple = None) -> dict:
        """查询单条记录，返回 dict 或 None"""
        def _do(sql, params):
            conn = self._get_conn()
            cursor = conn.cursor()
            try:
                self._exec(cursor, self._translate_sql(sql), params)
                row = cursor.fetchone()
                if row is None:
                    return None
                if self.db_type == 'sqlite':
                    return dict(row)
                return row
            finally:
                cursor.close()
                if self.db_type in ('mysql', 'postgres') and not getattr(
                        self._local, 'in_txn', False):
                    # 归还连接池（而非真关闭）；事务内连接被 pin，归还要等 transaction() 统一做
                    self._return_conn(conn)
        try:
            return self._run_with_reconnect(_do, sql, params)
        except Exception as e:
            _emergency_recover(e, getattr(self, '_db_path', None), source='query_one')
            raise

    def _write(self, sql: str, params=None, *, many: bool = False,
               return_id: bool = False):
        """
        写操作公共管线：方言预处理 → 执行 → 条件提交 → 异常回滚 → 游标/池连接释放。
        execute / execute_many / insert 共用，消除三段复制粘贴。
        :param many:      True 走 executemany（params 为 list[tuple]）
        :param return_id: True 返回 lastrowid（insert），否则返回 rowcount
        """
        def _do(sql, params):
            conn = self._get_conn()
            cursor = conn.cursor()
            try:
                if many:
                    sql, params = self._translate_write_many(sql, params)
                    if self.db_type == 'mysql':
                        sql = escape_mysql_literal_percent(sql)
                    cursor.executemany(sql, params)
                else:
                    sql, params = self._translate_write_sql(sql, params)
                    self._exec(cursor, sql, params)
                if self._should_commit():
                    conn.commit()
                if return_id and self.db_type == 'postgres':
                    row = cursor.fetchone()
                    if isinstance(row, dict):
                        return row.get('id')
                    return row[0] if row else None
                return cursor.lastrowid if return_id else cursor.rowcount
            except Exception:
                if not getattr(self._local, 'in_txn', False):
                    try:
                        conn.rollback()
                    except Exception as _exc:
                        logger.debug('[_do] 捕获异常后按降级路径继续: %s', _exc)
                raise
            finally:
                cursor.close()
                if self.db_type in ('mysql', 'postgres') and not getattr(
                        self._local, 'in_txn', False):
                    # 归还连接池（而非真关闭）；事务内连接被 pin，归还要等 transaction() 统一做
                    self._return_conn(conn)

        try:
            result = self._run_with_reconnect(_do, sql, params)
        except Exception as e:
            _emergency_recover(e, getattr(self, '_db_path', None), source='write')
            self._note_write_failure(e)
            raise
        self._note_write_ok()
        # DDL 会改变表/列集合，增量维护元数据快照（避免下次探测读到旧结构）
        self._note_ddl(sql)
        return result

    @property
    def persist_degraded(self) -> bool:
        """持久化是否处于降级状态（典型：运行中卷变只读）。

        为 True 时写入不会落盘、读仍可用。健康检查/管理接口应据此告警，
        而不是等插件逐个写失败才发现。
        """
        return self._persist_degraded

    def _note_write_failure(self, err):
        """写失败时判定是否进入只读降级，并只在**首次**打一条醒目 error。

        只告警一次的原因：只读期间所有写入都会失败，逐条打会淹没日志。
        状态本身通过 persist_degraded 暴露，不依赖日志条数。
        """
        if not _is_readonly_error(err) or self._persist_degraded:
            return
        self._persist_degraded = True
        logger.error(
            f"数据库进入只读状态（{err}）：本次运行的所有写入都不会落盘，读操作仍可用。"
            f"请检查磁盘是否只读挂载、文件权限或剩余空间；恢复可写后会自动继续写入。"
        )

    def _note_write_ok(self):
        """写成功后确认可写；若此前降级，说明卷已恢复。"""
        if self._persist_degraded:
            self._persist_degraded = False
            logger.info("数据库已恢复可写，写操作恢复正常")

    def execute(self, sql: str, params: tuple = None) -> int:
        """执行插入/更新/删除，返回受影响行数"""
        return self._write(sql, params)

    def execute_many(self, sql: str, params_list: list) -> int:
        """批量执行，返回受影响行数"""
        return self._write(sql, params_list, many=True)

    def insert(self, sql: str, params: tuple = None) -> int:
        """插入并返回自增 ID"""
        if self.db_type == 'postgres' and 'returning' not in sql.lower():
            sql = sql.rstrip().rstrip(';') + ' RETURNING id'
        return self._write(sql, params, return_id=True)

    # ── 原生二进制图片存储（不做 base64） ─────────────────────────

    _IMAGE_TABLE = 'framework_images'

    def _ensure_image_store(self):
        if getattr(self, '_image_store_ready', False):
            return
        ddl = (
            "CREATE TABLE IF NOT EXISTS framework_images ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "image_key VARCHAR(128) NOT NULL UNIQUE, "
            "mime VARCHAR(64) NOT NULL DEFAULT '', "
            "filename VARCHAR(255) NOT NULL DEFAULT '', "
            "size INTEGER NOT NULL DEFAULT 0, "
            "data BLOB, "
            "created_at VARCHAR(32) NOT NULL DEFAULT '')")
        if self.db_type == 'mysql':
            ddl = ddl.replace('BLOB', 'LONGBLOB')
        elif self.db_type == 'postgres':
            ddl = ddl.replace('BLOB', 'BYTEA')
        self.execute(ddl)
        self._image_store_ready = True

    def save_image(self, data: bytes, *, image_key: str = None,
                   mime: str = '', filename: str = '') -> str:
        """把图片二进制直接存入 DB，返回图片键（默认内容 sha256）。"""
        if isinstance(data, str):
            raise TypeError('save_image 需要 bytes，不要传 base64 字符串')
        data = bytes(data)
        key = image_key or hashlib.sha256(data).hexdigest()
        self._ensure_image_store()
        now = datetime.now().isoformat(timespec='seconds')
        with self.transaction():
            exists = self.query_one(
                'SELECT id FROM framework_images WHERE image_key = %s', (key,))
            if exists:
                self.execute(
                    'UPDATE framework_images SET mime=%s, filename=%s, size=%s, '
                    'data=%s, created_at=%s WHERE image_key=%s',
                    (mime or '', filename or '', len(data), data, now, key))
            else:
                self.execute(
                    'INSERT INTO framework_images '
                    '(image_key, mime, filename, size, data, created_at) '
                    'VALUES (%s, %s, %s, %s, %s, %s)',
                    (key, mime or '', filename or '', len(data), data, now))
        return key

    def load_image(self, image_key: str):
        """按 key 读取图片，返回 dict（data 为 bytes），不存在返回 None。"""
        self._ensure_image_store()
        row = self.query_one(
            'SELECT image_key, mime, filename, size, data, created_at '
            'FROM framework_images WHERE image_key = %s', (image_key,))
        if not row:
            return None
        return dict(row)

    def delete_image(self, image_key: str) -> bool:
        self._ensure_image_store()
        return self.execute(
            'DELETE FROM framework_images WHERE image_key = %s',
            (image_key,)) > 0

    def get_connection(self):
        """获取原始连接（高级用法）"""
        return self._get_conn()

    def scalar(self, sql: str, params: tuple = None):
        """
        取单行单列的值。
        SELECT COUNT(*) / MAX(id) 等聚合、单值查询的快捷方式。
        无结果返回 None。
        """
        row = self.query_one(sql, params)
        if not row:
            return None
        if isinstance(row, dict):
            # 取第一个值（无论列名是什么）
            return next(iter(row.values()), None)
        return row[0]

    def exists(self, sql: str, params: tuple = None) -> bool:
        """判断查询是否有结果（EXISTS 快捷方式）"""
        return self.query_one(sql, params) is not None

    def count(self, sql: str, params: tuple = None) -> int:
        """执行 COUNT 查询并返回整数结果（无结果返回 0）"""
        v = self.scalar(sql, params)
        return int(v) if v is not None else 0
    @contextmanager
    def transaction(self, conn=None):
        """
        事务上下文管理器：
            with db.transaction():
                db.execute(...)
                db.insert(...)
        块内 db.execute / db.insert / db.execute_many 会固定在同一连接上执行，
        正常退出统一提交，块内抛异常自动回滚，保证原子性。
        嵌套调用只复用外层连接，提交/回滚统一由最外层决定。
        入参 conn 可选：传入原始连接时，在该连接上手动控制事务（配合 get_connection 使用）。
        """
        if getattr(self._local, 'txn_depth', 0):
            outer_conn = self._local.txn_conn
            if conn is not None and conn is not outer_conn:
                raise RuntimeError("嵌套 transaction() 不能使用与外层不同的连接")
            # 内层不 BEGIN / COMMIT / ROLLBACK，也不清线程本地事务状态：
            # 否则外层后续写入会走新连接并逐条自动提交，原子性失效。
            yield outer_conn
            return
        if conn is None:
            conn = self._get_conn()
            borrowed = self.db_type in ('mysql', 'postgres')  # 池借出的连接需归还
        else:
            borrowed = False
        if self.db_type in ('mysql', 'postgres'):
            # 事务连接会被 pin 到事务结束；死连接一旦 pin 住，整段事务全失败，
            # 所以这里**强制**做一次存活检测（不像普通借出那样按空闲时长跳过）。
            # 旧实现用 conn.ping(reconnect=True)，该参数在 pymysql / DBUtils 都已弃用。
            if not self._ping_if_idle(conn, force=True):
                try:
                    self._return_conn(conn)  # 归还即丢弃失效连接
                except Exception as _exc:
                    logger.debug('[transaction] 捕获异常后按降级路径继续: %s', _exc)
                conn = self._get_conn()
                self._ping_if_idle(conn, force=True)
        # 固定事务连接：事务内所有 db.* 调用走同一连接
        self._local.txn_conn = conn
        self._local.in_txn = True
        self._local.txn_depth = 1
        try:
            if self.db_type == 'mysql':
                _set_autocommit(conn, False)
            elif self.db_type == 'postgres':
                conn.autocommit = False
            else:
                conn.execute('BEGIN')
            yield conn
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception as _exc:
                logger.debug('[transaction] 捕获异常后按降级路径继续: %s', _exc)
            if self.db_type == 'sqlite':
                # SQLite 的 DDL 参与事务：回滚会撤掉建表/加列，
                # 但 _note_ddl 已改过元数据快照，必须让它下次重拉真实结构。
                self.invalidate_schema_snapshot()
            raise
        finally:
            self._local.in_txn = False
            self._local.txn_conn = None
            self._local.txn_depth = 0
            if self.db_type in ('mysql', 'postgres'):
                try:
                    if self.db_type == 'mysql':
                        _set_autocommit(conn, True)
                    else:
                        conn.autocommit = True
                except Exception as _exc:
                    logger.debug('[transaction] 捕获异常后按降级路径继续: %s', _exc)
                if borrowed:
                    try:
                        self._return_conn(conn)  # 归还连接池
                    except Exception as _exc:
                        logger.debug('[transaction] 捕获异常后按降级路径继续: %s', _exc)
            # SQLite 线程本地连接不关闭，交给后续复用

    # ── 启动期元数据快照（批量探测，消除逐表/逐列串行往返）──────────

    _DDL_CREATE = re.compile(
        r'^\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`"\[]?([A-Za-z0-9_]+)',
        re.IGNORECASE)
    _DDL_ALTER_ADD = re.compile(
        r'^\s*ALTER\s+TABLE\s+[`"\[]?([A-Za-z0-9_]+)[`"\]]?\s+'
        r'ADD\s+(?:COLUMN\s+)?[`"\[]?([A-Za-z0-9_]+)',
        re.IGNORECASE)
    _DDL_DROP = re.compile(
        r'^\s*DROP\s+TABLE\s+(?:IF\s+EXISTS\s+)?[`"\[]?([A-Za-z0-9_]+)',
        re.IGNORECASE)

    def _load_schema_meta(self) -> dict:
        """一次性拉回全部表名 + 列名（1 次往返；老 SQLite 回退逐表 PRAGMA）。

        表名统一小写存放：框架内表名均为小写，调用方传小写即可精确命中，
        也规避 sqlite_master / information_schema 的大小写差异。返回的
        ``columns`` 里某表值为 None 表示「列未加载」，由 table_has_column
        按需补拉一次，避免新表被误判成「没有任何列」而重复 ADD COLUMN。
        """
        # 【踩坑保佑】v1.20.1 启动期 DB 初始化往返
        # 坑：61次元数据往返合并LEFT JOIN降到11次  →  _load_schema_meta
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

        tables, columns = set(), {}
        if self.db_type in ('mysql', 'postgres'):
            try:
                schema_expr = 'DATABASE()' if self.db_type == 'mysql' else 'current_schema()'
                rows = self.query(
                    f"SELECT table_name AS tbl, column_name AS col "
                    f"FROM information_schema.columns WHERE table_schema = {schema_expr}")
                for r in rows:
                    t = r.get('tbl') or r.get('table_name')
                    if t is None:
                        continue
                    t = str(t).lower()
                    tables.add(t)
                    c = r.get('col') or r.get('column_name')
                    if c:
                        columns.setdefault(t, set()).add(str(c).lower())
            except Exception as e:
                logger.debug("批量读取表结构元数据失败（回退逐表探测）: %s", e)
        else:
            try:
                # LEFT JOIN 保证空表（无列）也产生一行，表名单次即可取全。
                rows = self.query(
                    "SELECT m.name AS tbl, p.name AS col FROM sqlite_master m "
                    "LEFT JOIN pragma_table_info(m.name) p WHERE m.type='table'")
                for r in rows:
                    t = r.get('tbl')
                    if t is None:
                        continue
                    t = str(t).lower()
                    tables.add(t)
                    c = r.get('col')
                    if c:
                        columns.setdefault(t, set()).add(str(c).lower())
            except Exception:
                # SQLite < 3.16 无 pragma_table_info 表值函数：逐表 PRAGMA，
                # 仍只在本次加载内各拉一次并缓存，不退化成「每列一次」。
                try:
                    for r in self.query(
                            "SELECT name FROM sqlite_master WHERE type='table'"):
                        t = str(r.get('name')).lower()
                        tables.add(t)
                        columns[t] = {
                            str(c.get('name')).lower()
                            for c in self.query(f"PRAGMA table_info({t})")}
                except Exception as e:
                    logger.debug("回退逐表读取表结构失败: %s", e)
        return {'tables': tables, 'columns': columns, 'info': {}}

    def schema_snapshot(self) -> dict:
        with self._schema_meta_lock:
            if self._schema_meta is None:
                self._schema_meta = self._load_schema_meta()
            return self._schema_meta

    def refresh_schema_snapshot(self) -> dict:
        """显式重拉（外部 DDL / 建表流程结束后调用）。"""
        with self._schema_meta_lock:
            self._schema_meta = self._load_schema_meta()
            return self._schema_meta

    def invalidate_schema_snapshot(self):
        with self._schema_meta_lock:
            self._schema_meta = None

    def all_table_names(self) -> set:
        """批量取全部表名（供启动期自检，一次往返替代逐表 table_exists）。"""
        return set(self.schema_snapshot()['tables'])

    def _note_ddl(self, sql):
        """DDL 后增量维护快照；无法增量解析的保守整体失效。

        只处理 CREATE TABLE / ALTER TABLE ADD COLUMN / DROP TABLE 三类高频
        DDL；其余（RENAME / MODIFY COLUMN）整体失效，下次探测重拉全量。
        CREATE INDEX / DML 不改变表或列集合，不做处理。
        """
        if not isinstance(sql, str):
            return
        s = sql.lstrip()
        head = s[:16].upper()
        if not (head.startswith('CREATE') or head.startswith('ALTER')
                or head.startswith('DROP')):
            return
        m = self._DDL_CREATE.match(s)
        if m:
            with self._schema_meta_lock:
                if self._schema_meta is not None:
                    t = m.group(1).lower()
                    # CREATE TABLE IF NOT EXISTS 对已存在且列已知的表无副作用：
                    # 不动快照，避免把已缓存的列信息清成「未知」而平白重拉。
                    already = (t in self._schema_meta['tables']
                               and isinstance(
                                   self._schema_meta['columns'].get(t), set))
                    self._schema_meta['tables'].add(t)
                    if not already:
                        # 新表：列未知，下次 table_has_column 按需拉一次真实
                        # 结构，避免把 DDL 里已声明的列误判成缺列而重复 ALTER。
                        self._schema_meta['columns'][t] = None
                        self._schema_meta['info'].pop(t, None)
            return
        m = self._DDL_ALTER_ADD.match(s)
        if m:
            with self._schema_meta_lock:
                if self._schema_meta is not None:
                    t, c = m.group(1).lower(), m.group(2).lower()
                    cols = self._schema_meta['columns'].get(t)
                    if isinstance(cols, set):
                        cols.add(c)
                    self._schema_meta['info'].pop(t, None)
            return
        m = self._DDL_DROP.match(s)
        if m:
            with self._schema_meta_lock:
                if self._schema_meta is not None:
                    t = m.group(1).lower()
                    self._schema_meta['tables'].discard(t)
                    self._schema_meta['columns'].pop(t, None)
                    self._schema_meta['info'].pop(t, None)
            return
        if head.startswith('ALTER'):
            # RENAME / MODIFY 等：结构可能整体变化，重拉最稳妥
            self.invalidate_schema_snapshot()

    def _table_info_uncached(self, table_name: str) -> list:
        if self.db_type == 'sqlite':
            return self.query(f"PRAGMA table_info({table_name})")
        if self.db_type == 'postgres':
            return self.query(
                "SELECT column_name AS name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = %s",
                (table_name,))
        return self.query(f"SHOW COLUMNS FROM {table_name}")

    def table_exists(self, table_name: str) -> bool:
        """检查表是否存在（命中元数据快照时零 DB 往返）"""
        snap = self.schema_snapshot()
        with self._schema_meta_lock:
            return str(table_name).lower() in snap['tables']

    def table_info(self, table_name: str) -> list:
        """获取表结构信息（同一表一次启动内只查一次并缓存）"""
        t = str(table_name).lower()
        snap = self.schema_snapshot()
        with self._schema_meta_lock:
            if t in snap['info']:
                return snap['info'][t]
        info = self._table_info_uncached(t)
        with self._schema_meta_lock:
            snap['info'][t] = info
            snap['columns'][t] = {
                str(r.get('name') or r.get('Field')).lower() for r in info}
        return info

    def table_has_column(self, table_name: str, column_name: str) -> bool:
        """检查表是否有指定列（命中元数据快照时零 DB 往返）"""
        t = str(table_name).lower()
        snap = self.schema_snapshot()
        with self._schema_meta_lock:
            cols = snap['columns'].get(t)
            if isinstance(cols, set):
                return str(column_name).lower() in cols
        # 新表 / 快照未收录该表列：按需拉一次该表结构并补进快照
        info = self._table_info_uncached(t)
        with self._schema_meta_lock:
            cols = {str(r.get('name') or r.get('Field')).lower()
                    for r in info}
            snap['columns'][t] = cols
            snap['info'][t] = info
        return str(column_name).lower() in cols


def _set_autocommit(conn, on=True):
    """
    MySQL 连接设置 autocommit。

    DBUtils >= 3.x 的 Pooled/SteadyDB 包装层不再把 autocommit 透传给底层
    DB-API 连接（只有 commit/rollback/cursor 等显式方法），直接调
    conn.autocommit(...) 会报 'SteadyDBConnection' object has no attribute
    'autocommit'。沿 _con 链（PooledDedicatedDBConnection → SteadyDBConnection
    → pymysql）找到真正持有该方法的连接再设置；裸连接首次调用即成功。
    """
    c = conn
    for _ in range(4):
        try:
            c.autocommit(on)
            return
        except AttributeError:
            c = getattr(c, '_con', None)
            if c is None:
                raise


def _parse_sqlite_type(config: dict) -> dict:
    """
    解析 SQLite 数据库配置
    支持简写：database: path 或 database: {type: sqlite, path: xxx}
    """
    if isinstance(config, str):
        return {'type': 'sqlite', 'path': config}
    if isinstance(config, dict):
        cfg = dict(config)
        cfg.setdefault('type', 'sqlite')
        if cfg['type'] == 'sqlite':
            cfg.setdefault('path', 'data/zcbot.db')
        return cfg
    return {'type': 'sqlite', 'path': 'data/zcbot.db'}


def init_db(config: dict):
    """
    初始化数据库（全局单例）。

    存储抽象层：framework/database/storage.py 按 database.type 选择后端。
    - sqlite / mysql → Database（真实数据库，含自动建表与迁移）
    - debug          → SqlSimEngine（调试模式 / 低性能模式：本地模拟 SQL）

    硬依赖解除：真实数据库初始化失败（缺驱动、连接失败、迁移失败等）时，
    不阻塞框架启动 —— 自动降级为本地 SQL 模拟引擎（SqlSimEngine，同 debug
    模式实现，data/db/ 下 JSON 行集落盘），框架以最低限度功能继续启动。
    """
    global db

    # 解析配置
    db_config = _parse_sqlite_type(config)
    dtype = db_config.get('type', 'sqlite').lower()

    # 已移除的存储类型：database.type: file 无实际 SQL 能力，显式报错而非静默降级
    if dtype == 'file':
        raise ValueError(
            "database.type 'file' 已移除：该降级文件存储无实际 SQL 能力。"
            "请改用 sqlite / mysql（常规/生产）或 debug（无数据库的开发联调）。"
        )

    # 非真实数据库后端（debug 调试模拟）直接经抽象层创建
    if dtype == 'debug':
        db = create_storage(db_config)
        # 原生 init.sql 建核心表：记录 UNIQUE KEY，令 ODKU 在调试模式真正去重
        try:
            from framework.database.init_db import _init_debug
            _init_debug(db)
        except Exception as e:
            logger.debug(f"调试模式自动建表跳过: {e}")
        logger.info(f"存储后端启动：{type(db).__name__}（database.type={dtype}）")
        return db

    try:
        db = create_storage(db_config)
        # 自动检测并初始化数据库表（MySQL 5.5~8.0 / SQLite 全兼容）
        from framework.database.init_db import auto_init_database
        auto_init_database(db)

        # 创建框架扩展表 + 迁移（兼容旧版升级）
        _auto_create_tables(db)
    except Exception as e:
        # 明确的「库损坏」不走降级：降级会把新数据写到另一份 JSON 行集里，
        # 运维还以为在正常写库，故障被掩盖。先备份 + 尝试官方恢复手段，
        # 然后按口径退出，让外部脚本停下来而不是无脑拉起继续跑。
        if dtype == 'sqlite':
            _emergency_recover(e, db_config.get('path'), source='init_db')

        # 兜底降级仍保留（不让框架完全起不起来），但必须把"数据写到哪、会不会丢"
        # 讲清楚：SqlSimEngine 落盘到 <db 目录>/db/sql/*.json，数据与真实库分叉，
        # 切回真实库时不会自动迁移。历史上这条只写"降级为本地 SQL 模拟引擎"，
        # 运维很容易把它当成普通告警忽略，直到发现数据对不上。
        fallback_dir = db_config.get('fallback_dir') or os.path.join(
            os.path.dirname(db_config.get('path', 'data/zcbot.db')) or '.', 'db')
        if db_config.get('fallback_to_sim', True) is False:
            logger.error(
                f"数据库不可用（{type(e).__name__}: {e}），且已配置 "
                f"database.fallback_to_sim=false，按生产要求终止启动。"
                f"请修复数据库后重启。"
            )
            raise
        logger.error(
            f"数据库不可用（{type(e).__name__}: {e}）。【持久化已失效】已降级为本地 SQL "
            f"模拟引擎：本次运行的数据写入 {os.path.join(fallback_dir, 'sql')}"
            f" 下的 JSON 行集，**不会进入原数据库**，切回真实数据库后也不会自动迁移。"
            f"修复方式：排除数据库故障（损坏文件请配合备份恢复）后重启；"
            f"如需强制生产环境不降级，配置 database.fallback_to_sim: false。"
        )
        from .sql_sim import SqlSimEngine
        db = SqlSimEngine(db_config)
        # 类属性 degraded=False 只表示「用户显式选了 debug 模拟模式」；
        # 这里是故障降级，必须给实例打标记，否则 Framework.db_degraded 恒为
        # False，降级 WARNING 是死代码，/readyz、Prometheus、WebUI 面板
        # 会一路显示「数据库正常、服务就绪」，运维按 ready 上线才发现数据分叉。
        db.degraded = True
    return db



# ── 建表与迁移：唯一真源在 schema.py（由顶部 import 提供，勿在此重定义）─────
