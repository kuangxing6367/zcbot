"""Database 连接管理 mixin（自 database/db.py 剥离）

初始化 / 连接获取 / 断线重连 / 线程连接关闭 / 池状态。
依赖 Database.__init__ 建立的配置与线程本地存储。
"""
import logging
import os
import sqlite3
import threading
import time
from contextlib import suppress

from .sqlite_compat import ensure_registered

# MySQL 连接断开类错误码（触发自动重连）——定义在此避免 db↔db_conn 循环
_MYSQL_RECONNECT_ERRORS = {2006, 2013, 2055, 1927, 1040}
# 连接断开类错误关键字（用于兜底判断）
_MYSQL_RECONNECT_KEYWORDS = (
    'server has gone away',
    'lost connection',
    'connection is closed',
    'broken pipe',
    'connection reset by peer',
)


def _is_local_db_host(host: str) -> bool:
    """本机地址不需要 TLS 也能避免跨网段明文传输。"""
    h = (host or '').strip().lower()
    return h in ('localhost', '127.0.0.1', '::1', '0.0.0.0') or h.startswith('127.')


# 旧名字保留，兼容已有测试/调用方
_is_local_mysql_host = _is_local_db_host


def _is_disconnect_error(exc) -> bool:
    """只有连接断开类错误才值得让 DBUtils 重连重试。

    DBUtils 的 SteadyDBConnection 把 OperationalError 一律当成可 failover 的错误：
    死锁（1213）、锁等待超时（1205）会先被它在内部重试一次，重试成功后**吞掉原异常**，
    上层以为写入成功。这里作为 isfatal 回调交给池，只有真正的断连才放行 failover。
    """
    if exc is None:
        return False
    code = None
    if isinstance(getattr(exc, 'args', None), (tuple, list)) and exc.args:
        code = exc.args[0]
    if isinstance(code, int) and code in _MYSQL_RECONNECT_ERRORS:
        return True
    module = type(exc).__module__ or ''
    if module.startswith('psycopg') and type(exc).__name__ in (
            'OperationalError', 'InterfaceError'):
        return True
    msg = str(exc).lower()
    return any(kw in msg for kw in _MYSQL_RECONNECT_KEYWORDS)


logger = logging.getLogger('zcbot')


def _record_db_tls(kind: str, host: str, user: str, cipher: str):
    """把数据库传输加密状态写入内存黑匣子，供 debug 查看器回溯。"""
    try:
        from framework.blackbox import record as _bb_record
        state = 'tls' if cipher else 'plaintext'
        msg = f'{state} host={host} user={user}'
        if cipher:
            msg += f' cipher={cipher}'
        _bb_record('db_tls', plugin='framework', fn=kind, msg=msg)
    except Exception:
        pass


def _safe_close_conn(conn) -> None:
    """尽力关闭 SQLite 连接。GC / 解释器退出阶段没有可上报的调用方，只记 debug。"""
    try:
        conn.close()
    except Exception as _exc:  # 已关闭或连接已损坏
        # finalizer 可能在解释器退出时跑，此时 logging 已拆掉，不能再往外抛
        with suppress(Exception):
            logger.debug('[db] 关闭 SQLite 连接失败: %s', _exc)


def _close_conns_at_collect(conns, lock) -> None:
    """weakref.finalize 回调：Database 被回收时关掉它名下所有 SQLite 连接。"""
    with lock:
        pending = list(conns)
        conns.clear()
    for _owner, conn in pending:
        _safe_close_conn(conn)


class DatabaseConnMixin:
    """连接池 / 断线重连 / 生命周期"""


    def _init_sqlite(self):
        """初始化 SQLite"""
        db_path = self.config.get('path') or 'data/zcbot.db'
        # 显式 null / list / dict 不能靠 dict.get 默认值兜住（审计 D-2-1）：
        # 原样交给 os.path.isabs 会裸崩，且栈只指向这里而非配置文件。
        if not isinstance(db_path, (str, os.PathLike)) or not str(db_path).strip():
            raise ValueError(
                f"database.path 应为非空路径字符串，实际是 "
                f"{type(db_path).__name__}: {db_path!r}")
        db_path = os.fspath(db_path)
        # 相对路径必须解析到可写状态目录，不能依赖进程 cwd。
        # 日志路径早就 join 了项目根，唯独库路径漏了：systemd / cron 不设
        # WorkingDirectory 时，root 会把库建到 /data/zcbot.db（与 get_home()
        # 的数据树分叉），非 root 则 makedirs('/data') 失败后静默降级 JSON 模拟引擎。
        if not os.path.isabs(db_path):
            try:
                from framework.config import get_home
                db_path = os.path.normpath(os.path.join(get_home(), db_path))
            except Exception as _exc:
                # 极端情况（配置模块不可导入）退回代码根，仍优于 cwd
                logger.debug('[_init_sqlite] 捕获异常后按降级路径继续: %s', _exc)
                db_path = os.path.normpath(os.path.join(
                    os.path.dirname(os.path.dirname(os.path.dirname(
                        os.path.abspath(__file__)))), db_path))
        # 确保目录存在
        db_dir = os.path.dirname(db_path)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir, exist_ok=True)
        self._db_path = db_path
        logger.info(f"SQLite 数据库已初始化: {db_path}")

    def _normalize_mysql_params(self) -> dict:
        """校验并规范化 MySQL 连接参数。

        pymysql 对 dict/list 类型的参数不会报「哪个键写错了」，而是在内部
        拼接 SQL 时抛 ``unsupported operand type(s) for +: 'dict' and 'bytes'``，
        完全指不到配置项。典型成因是把参数多嵌套了一层：

            database:
              type: mysql
              mysql:            # ← 多出来的这一层
                host: 127.0.0.1

        这里在建池前把类型问题变成一句能直接照着改的错误。
        """
        cfg = self.config
        expected = {
            'host': '127.0.0.1',
            'port': 3306,
            'user': 'root',
            'password': '',
            'database': 'zcbot',
            'charset': 'utf8mb4',
        }
        bad = []
        for key in expected:
            val = cfg.get(key, expected[key])
            if isinstance(val, (dict, list, tuple, set)):
                bad.append(
                    f"database.{key} 应为字符串/数字，实际是 {type(val).__name__}"
                    f"（{val!r}）"
                )
        ssl_cfg = cfg.get('ssl')
        if ssl_cfg is not None and not isinstance(ssl_cfg, (dict, bool)):
            bad.append(
                f"database.ssl 应为 dict/bool/None，实际是 {type(ssl_cfg).__name__}"
            )
        if bad:
            msg = (
                "MySQL 连接参数类型错误，请检查 config.yaml 的 database 段："
                + "；".join(bad)
                + "。常见原因是把 mysql 参数又嵌套了一层（如 database.mysql.host），"
                  "或 database.database 被写成了对象——所有键应与 database.type 平级。"
            )
            logger.error(msg)
            raise ValueError(msg)

        def _s(key):
            val = cfg.get(key, expected[key])
            return '' if val is None else str(val)

        try:
            port = int(cfg.get('port', 3306) or 3306)
        except (TypeError, ValueError):
            msg = (f"database.port 必须是整数，实际是 "
                   f"{cfg.get('port')!r}，请检查 config.yaml")
            logger.error(msg)
            raise ValueError(msg) from None

        return {
            'host': _s('host') or '127.0.0.1',
            'port': port,
            'user': _s('user') or 'root',
            # 密码允许写成数字（如 password: 123456），pymysql 只接受字符串
            'password': _s('password'),
            'database': _s('database') or 'zcbot',
            'charset': _s('charset') or 'utf8mb4',
            'ssl': ssl_cfg or None,
        }

    def _normalize_postgres_params(self) -> dict:
        """校验并规范化 PostgreSQL 连接参数（psycopg3 conninfo）。"""
        cfg = self.config
        def _s(key, default=''):
            val = cfg.get(key, default)
            return default if val is None else str(val)
        try:
            port = int(cfg.get('port', 5432) or 5432)
        except (TypeError, ValueError):
            msg = f"database.port 必须是整数，实际是 {cfg.get('port')!r}"
            logger.error(msg)
            raise ValueError(msg) from None
        sslmode = _s('sslmode', 'prefer') or 'prefer'
        valid_modes = {'disable', 'allow', 'prefer', 'require',
                       'verify-ca', 'verify-full'}
        if sslmode not in valid_modes:
            raise ValueError(
                f"database.sslmode 非法: {sslmode!r}，可选: {sorted(valid_modes)}")
        return {
            'host': _s('host', '127.0.0.1') or '127.0.0.1',
            'port': port,
            'user': _s('user', 'postgres') or 'postgres',
            'password': _s('password'),
            'database': _s('database', 'zcbot') or 'zcbot',
            'sslmode': sslmode,
        }

    def _init_postgres(self):
        """初始化 PostgreSQL 连接池（psycopg3 + psycopg_pool）。"""
        try:
            import psycopg
            from psycopg.conninfo import make_conninfo
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool
        except ImportError as e:
            logger.error("缺少 PostgreSQL 驱动，请执行: pip install 'psycopg[binary,pool]'")
            raise ImportError(
                "PostgreSQL 驱动缺失，请执行: pip install 'psycopg[binary,pool]'"
            ) from e
        p = self._normalize_postgres_params()
        self._pg_conn_params = p
        conninfo = make_conninfo(
            host=p['host'], port=p['port'], user=p['user'],
            password=p['password'], dbname=p['database'],
            connect_timeout=self._connect_timeout, sslmode=p['sslmode'])
        self._pool = ConnectionPool(
            conninfo, min_size=self._pool_min_cached,
            max_size=self._pool_max,
            kwargs={'row_factory': dict_row, 'autocommit': True}, open=True)
        logger.info(
            "PostgreSQL 连接池已初始化: host=%s port=%s max=%s sslmode=%s",
            p['host'], p['port'], self._pool_max, p['sslmode'])
        if p['sslmode'] == 'disable':
            logger.warning(
                "PostgreSQL 已显式禁用 TLS（sslmode=disable），跨 IP 时密码与数据明文传输")
        elif not _is_local_db_host(p['host']) and p['sslmode'] in ('allow', 'prefer'):
            logger.info(
                "PostgreSQL 跨 IP 连接 sslmode=%s，首次连接后将实测并记录协商结果",
                p['sslmode'])

    def _log_postgres_tls_status_once(self, conn):
        """首次拿到 PostgreSQL 连接后记录实际是否启用 TLS。"""
        if getattr(self, '_pg_tls_logged', False):
            return
        p = getattr(self, '_pg_conn_params', {}) or {}
        ssl = False
        cipher = ''
        try:
            cur = conn.cursor()
            try:
                cur.execute(
                    "SELECT ssl, cipher FROM pg_stat_ssl WHERE pid = pg_backend_pid()")
                row = cur.fetchone()
                if isinstance(row, dict):
                    ssl = bool(row.get('ssl'))
                    cipher = row.get('cipher') or ''
                elif row:
                    ssl = bool(row[0])
                    cipher = row[1] or ''
            finally:
                cur.close()
        except Exception as e:
            logger.debug('读取 PostgreSQL TLS 状态失败: %s', e)
        if ssl and cipher:
            logger.info("PostgreSQL 传输已加密: host=%s user=%s cipher=%s",
                        p.get('host'), p.get('user'), cipher)
        else:
            logger.warning("PostgreSQL 传输未加密（明文）: host=%s user=%s",
                           p.get('host'), p.get('user'))
        _record_db_tls('pgsql', p.get('host', ''), p.get('user', ''), cipher)
        self._pg_tls_logged = True

    def _get_conn_postgres(self):
        if self._pool is None:
            logger.warning('PostgreSQL 连接池未初始化，正在惰性重建')
            self._init_postgres()
        conn = self._pool.getconn(timeout=self._pool_wait_timeout)
        self._log_postgres_tls_status_once(conn)
        return conn

    def _return_conn(self, conn):
        """把连接归还池；SQLite 线程连接仍走 close()。"""
        if conn is None:
            return
        if self.db_type == 'postgres':
            with suppress(Exception):
                self._pool.putconn(conn)
        else:
            with suppress(Exception):
                conn.close()

    def _init_mysql(self):
        """初始化 MySQL 连接池（驱动由启动前自检补装，这里不再跑 pip）。

        旧实现在 ImportError 时 `subprocess.run([python, -m pip, install ...],
        timeout=120)`，而本方法位于 `asyncio.run(amain()) → Framework()` 的调用栈
        内 —— 缺驱动时会同步阻塞整条事件循环最长 120 秒。依赖补装已前移到
        `framework/bootstrap/deps_check.ensure_optional_driver()`（main() 的同步
        阶段），这里只做导入并给出可执行的错误信息。
        """
        try:
            import pymysql
            from pymysql.cursors import DictCursor
            self._pymysql = pymysql
            self._DictCursor = DictCursor
            logger.info("MySQL 模式已启用（适合大环境：多群/高并发/多进程部署）")
        except ImportError as e:
            logger.error("缺少 pymysql，请手动执行: pip install pymysql DBUtils")
            raise ImportError(
                "MySQL 驱动缺失，请在启动前执行: pip install pymysql DBUtils"
            ) from e

        # 创建 DBUtils 连接池（真正限制连接数：空闲回收、坏连接自动重建、池满阻塞）
        try:
            from dbutils.pooled_db import PooledDB
        except ImportError as e:
            logger.error("缺少 DBUtils，请手动执行: pip install DBUtils")
            raise ImportError("缺少 DBUtils，请手动执行: pip install DBUtils") from e
        # 建池前校验参数类型：pymysql 对 dict/list 这类参数不会给出可读报错，
        # 只会在内部拼接时抛 "unsupported operand type(s) for +: 'dict' and 'bytes'"
        # 这种完全指不到配置项的错误。这里提前拦下并指出具体是哪个键写错了。
        p = self._normalize_mysql_params()
        self._mysql_conn_params = p
        if not p['ssl'] and not _is_local_mysql_host(p['host']):
            logger.info(
                "MySQL 跨 IP 连接未显式配置 TLS：host=%s user=%s；"
                "首次连接后将实测并记录协商结果",
                p['host'], p['user'])
        else:
            logger.info(
                "MySQL TLS 配置：%s（host=%s）",
                '已配置 database.ssl' if p['ssl'] else '本机连接', p['host'])
        self._pool = PooledDB(
            creator=self._pymysql,
            maxconnections=self._pool_max,          # 最大连接数（pool_size）
            mincached=self._pool_min_cached,        # 启动即建的最小空闲连接（min_cached）
            maxcached=self._pool_max_cached,        # 最大空闲连接，超过自动关闭释放（max_cached）
            maxshared=0,
            blocking=False,                         # 池满不无限等待，由 _get_conn_mysql 有界重试
            setsession=[],
            # 死锁 / 锁等待超时不是断连，不能让 DBUtils 内部重试把错误吞掉。
            isfatal=_is_disconnect_error,
            reset=True,                             # 借出时回滚残留事务
            # 不在借出时无脑 ping：交给 _ping_if_idle 按 ping_interval 判空闲。
            # 实测（aarch64 板 / MySQL 8.0 本机）单次点查：
            #   裸驱动复用连接 426.6 ops/s（p50 2.30ms）
            #   + 每次借出 ping+rollback 226.7 ops/s（p50 4.37ms）
            # 即「每次 ping」把查询开销翻了近一倍，占框架总开销的 78%。
            # 配置里 ping_interval 的语义是「空闲超过该秒数才检测」，由我们自己实现。
            ping=0,
            host=p['host'],
            port=p['port'],
            user=p['user'],
            password=p['password'],
            database=p['database'],
            charset=p['charset'],
            ssl=p['ssl'],
            cursorclass=self._DictCursor,
            autocommit=True,
            connect_timeout=self._connect_timeout,
            read_timeout=self._read_timeout,
            write_timeout=self._write_timeout,
        )
        logger.info(
            f"MySQL 连接池已初始化: max={self._pool_max}, "
            f"min_cached={self._pool_min_cached}, max_cached={self._pool_max_cached}"
        )

    def _get_conn_sqlite(self):
        """获取 SQLite 连接（线程本地）"""
        conn = getattr(self._local, 'conn', None)
        if conn is None:
            # 显式日期适配器：跨 Python 3.11/3.12/3.13 行为一致，不吃弃用默认项
            ensure_registered()
            conn = sqlite3.connect(
                self._db_path,
                check_same_thread=False,
                detect_types=sqlite3.PARSE_DECLTYPES
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            # WAL 下 synchronous=NORMAL 即安全：仅断电极端场景可能丢失最后一个事务，
            # 但完全免去每次写都 fsync 的开销，写入吞吐显著提升（事件缓冲 / 高频统计写受益最大）。
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA wal_autocheckpoint=2000")  # 调大 checkpoint 间隔，降低写放大
            conn.execute("PRAGMA journal_size_limit=67108864")  # 64MiB，限制 WAL 无界增长
            self._local.conn = conn
            self._track_sqlite_conn(conn)
        return conn

    # ── SQLite 连接生命周期 ────────────────────────────────────
    # 线程本地连接由创建它的线程持有，线程结束时没人负责关。进程退出或
    # Database 被回收时若不显式 close，sqlite3 会在 dealloc 时抛
    # ResourceWarning: unclosed database；Windows 上更实际——句柄还挂着，
    # 临时库删不掉（测试与一次性 Database 实例是重灾区）。

    def _track_sqlite_conn(self, conn):
        """登记新建的 SQLite 连接（附创建线程对象），交给 finalizer 兜底关闭。"""
        entries = getattr(self, '_sqlite_conns', None)
        lock = getattr(self, '_conns_lock', None)
        if entries is None or lock is None:
            # 兼容未走 Database.__init__ 的子类/测试替身：不登记，行为退回原样
            return
        # 运行期顺带回收：短命线程每查一次库就新建一条连接，若只在 shutdown()
        # 统一清理，登记表会随线程数无限增长（fd 泄漏，Windows 上库文件删不掉）。
        # 只在「登记新连接」这个低频点清扫，且 dead_only 保证不碰活线程手里的连接。
        # 必须在加锁前调用——_close_tracked_conns 内部会拿同一把锁。
        self._close_tracked_conns(dead_only=True)
        with lock:
            entries.append((threading.current_thread(), conn))

    def _untrack_sqlite_conn(self, conn):
        """连接已主动关闭时从登记表摘掉，避免 finalizer 二次 close。"""
        entries = getattr(self, '_sqlite_conns', None)
        lock = getattr(self, '_conns_lock', None)
        if entries is None or lock is None:
            return
        with lock:
            for i, (_owner, tracked) in enumerate(entries):
                if tracked is conn:
                    del entries[i]
                    return

    @staticmethod
    def _is_pool_waitable(exc: Exception) -> bool:
        """是否为「池暂时满/池未开」这类可等待重试的异常。

        只有这些才值得在 pool_wait_timeout 内反复重试。其余异常
        （参数类型错、认证失败、建连被拒）重试再多次结果也一样，
        继续重试只会把一次失败放大成整段超时（且会让池内计数失真，
        最终报成"连接全被占用"这种误导性结论）。
        """
        name = type(exc).__name__
        return any(k in name for k in (
            'TooManyRequests', 'TooManyConnections',
            'PoolNotOpen', 'PoolClosed', 'Unavailable'))

    @staticmethod
    def _raw_conn(conn):
        """穿透 PooledDB / SteadyDB 两层包装，拿到最底层 DB-API 连接。

        ping 时间戳必须记在这一层：包装对象每次借出都是新的，只有底层连接在池里复用。
        """
        obj = conn
        for _ in range(4):
            nxt = getattr(obj, '_con', None)
            if nxt is None:
                break
            obj = nxt
        return obj

    def _ping_if_idle(self, conn, force: bool = False) -> bool:
        """连接空闲超过 ping_interval 才做一次存活检测。

        用 `SELECT 1` 而不是驱动的 ping()：DBUtils 的 SteadyDBConnection.ping()
        对 reconnect 参数已弃用，pymysql 的 ping(reconnect=True) 同样已弃用
        （connections.py 里直接 warn）。一条最轻量的查询语义最明确——
        成功就是活着，抛错就是死了。

        :param force: True 时忽略空闲上下限，立即检测（事务开始前必须确认连接活着，
                      否则死连接会被 pin 到事务结束，整段事务都失败）。
        :return: True 表示连接可用（含「未到检测时间，直接可用」）；
                 False 表示检测失败，调用方应丢弃该连接并重新借。
        """
        interval = self._ping_interval
        if not force:
            if interval <= 0:
                return True
        raw = self._raw_conn(conn)
        now = time.time()
        last = getattr(raw, '_zc_last_ping', 0.0)
        if not force and last and (now - last) < interval:
            return True
        try:
            cur = raw.cursor()
            try:
                cur.execute('SELECT 1')
                cur.fetchall()
            finally:
                cur.close()
        except Exception as e:
            logger.debug("MySQL 连接存活检测失败，丢弃后重借: %s", e)
            return False
        try:
            raw._zc_last_ping = now
        except Exception as _exc:
            logger.debug('[_ping_if_idle] 捕获异常后按降级路径继续: %s', _exc)
            # 挂不上时间戳就退化为每次都检测，只影响性能不影响正确性
        return True

    def _log_mysql_tls_status_once(self, conn):
        """首次拿到 MySQL 连接后，记录实际协商出的加密套件（而不是只看配置）。"""
        if getattr(self, '_mysql_tls_logged', False):
            return
        p = getattr(self, '_mysql_conn_params', {}) or {}
        cipher = ''
        try:
            cur = conn.cursor()
            try:
                cur.execute("SHOW STATUS LIKE 'Ssl_cipher'")
                row = cur.fetchone()
                if isinstance(row, dict):
                    cipher = row.get('Value') or ''
                elif row:
                    cipher = row[-1] or ''
            finally:
                cur.close()
        except Exception as e:
            logger.debug('读取 MySQL TLS 状态失败: %s', e)
        cipher = str(cipher or '').strip()
        if cipher and cipher.upper() != 'NONE':
            logger.info("MySQL 传输已加密: host=%s user=%s cipher=%s",
                        p.get('host'), p.get('user'), cipher)
        else:
            logger.warning("MySQL 传输未加密（明文）: host=%s user=%s",
                           p.get('host'), p.get('user'))
        _record_db_tls('mysql', p.get('host', ''), p.get('user', ''), cipher)
        self._mysql_tls_logged = True

    def _get_conn_mysql(self):
        """
        从连接池借出连接（PooledDB 自动处理：坏连接丢弃重建、
        空闲连接按 maxcached 回收、连接数不超过 pool_size）。
        池满时**有界等待**（pool_wait_timeout 秒），超时抛清晰错误而非无限阻塞——
        避免个别连接未归还（如插件 get_connection 泄漏）把整个框架 DB 操作堵死。
        归还方式：调用方在 finally 中 conn.close()（对池而言是"归还"而非真关闭）。
        """
        if self._pool is None:
            # 惰性重建：插件误调 shutdown() 后池会被关掉，若无条件抛错，
            # 后续所有查询都失败且只能重启进程（与 close() 那个坑同源）。
            # 停机路径进程即将退出，不会再走到这里；运行期这里能自愈。
            logger.warning('MySQL 连接池未初始化，正在惰性重建（此前可能被误关）')
            self._init_mysql()
            if self._pool is None:
                raise RuntimeError("MySQL 连接池重建失败")
        deadline = time.time() + self._pool_wait_timeout
        last_err = None
        while True:
            try:
                conn = self._pool.connection()
            except Exception as e:
                last_err = e
                # 非「池满」类异常立即上抛：重试无意义，且会把启动拖成假死
                if not self._is_pool_waitable(e):
                    logger.error(
                        f"MySQL 借连接失败（不可重试，参数或配置有误）: "
                        f"{type(e).__name__}: {e}"
                    )
                    raise
                if time.time() >= deadline:
                    logger.error(
                        f"MySQL 连接池繁忙: {self._pool_max} 个连接全被占用超 "
                        f"{self._pool_wait_timeout}s（{last_err}）。"
                        f"请检查是否存在连接未归还（如 ctx.get_connection() 未 close）"
                    )
                    raise RuntimeError(
                        f"MySQL 连接池繁忙（{self._pool_max} 个连接全被占用超 "
                        f"{self._pool_wait_timeout}s），请检查连接泄漏"
                    ) from None
                time.sleep(0.05)
                continue

            # 借到连接后按空闲时长决定是否检测存活；ping 失败则丢弃重借
            if self._ping_if_idle(conn):
                self._log_mysql_tls_status_once(conn)
                return conn
            try:
                conn.close()        # 归还即丢弃（DBUtils 会剔除失效连接）
            except Exception as _exc:
                logger.debug('[_get_conn_mysql] 捕获异常后按降级路径继续: %s', _exc)
            if time.time() >= deadline:
                raise RuntimeError(
                    "MySQL 连接池里没有可用连接（连续 ping 失败），请检查网络或"
                    "服务端 wait_timeout 设置")
            time.sleep(0.05)

    def _close_thread_conn(self):
        """关闭当前线程的 SQLite 连接并释放线程本地状态。
        MySQL 连接池接管后无需手动关闭连接（坏连接由 PooledDB 借出时 ping 检测并重建）。"""
        if self.db_type not in ('mysql', 'postgres'):
            if getattr(self._local, 'in_txn', False):
                # 事务连接已 pinned：close() 关掉它会让块内后续操作全部失败，
                # SQLite 还会回滚未提交写入。此时保留连接，由 transaction() 收尾。
                return
            conn = getattr(self._local, 'conn', None)
            if conn is not None:
                try:
                    conn.close()
                except Exception as e:
                    logger.warning(f"关闭 SQLite 线程连接失败: {e}")
                self._untrack_sqlite_conn(conn)
                try:
                    del self._local.conn
                except Exception as _exc:
                    logger.debug('[_close_thread_conn] 捕获异常后按降级路径继续: %s', _exc)

    def _close_tracked_conns(self, dead_only: bool = True):
        """关闭登记表里的 SQLite 连接。

        :param dead_only: True（默认）只关已结束线程遗留的连接——仍在跑的线程
                          手里那条不能被别的线程 close，否则它下一次查询直接
                          ProgrammingError。shutdown/GC 时才允许全关。
        """
        entries = getattr(self, '_sqlite_conns', None)
        lock = getattr(self, '_conns_lock', None)
        if entries is None or lock is None:
            return
        with lock:
            pending = []
            remaining = []
            for owner, conn in entries:
                # 线程 ident 在退出后会被新线程复用，按 ident 判活会把旧连接
                # 永远留在登记表里；直接问登记时记下的线程对象是否已结束。
                alive = (not dead_only
                         or bool(callable(getattr(owner, 'is_alive', None))
                                 and owner.is_alive()))
                (remaining if alive else pending).append((owner, conn))
            entries[:] = remaining
        for _owner, conn in pending:
            _safe_close_conn(conn)

    def _mark_conn_used(self):
        """记录连接最近使用时间（避免频繁 ping）"""
        self._local.last_use = time.time()
    @staticmethod
    def _is_reconnect_error(exc: Exception) -> bool:
        """判断异常是否为 MySQL 连接断开类错误（需要自动重连）"""
        return _is_disconnect_error(exc)

    def _get_conn(self):
        """获取连接。处于事务中时返回被固定（pin）的事务连接，确保事务内所有操作走同一连接，原子生效。"""
        txn_conn = getattr(self._local, 'txn_conn', None)
        if txn_conn is not None:
            return txn_conn
        if self.db_type == 'mysql':
            return self._get_conn_mysql()
        if self.db_type == 'postgres':
            return self._get_conn_postgres()
        return self._get_conn_sqlite()

    def _should_commit(self) -> bool:
        """事务内不自动提交（交由外层 transaction() 统一提交/回滚），避免破坏原子性"""
        return not getattr(self._local, 'in_txn', False)

    def _get_cursor(self):
        """获取游标"""
        return self._get_conn().cursor()

    def _run_with_reconnect(self, func, *args, **kwargs):
        """
        执行数据库操作，MySQL 连接断开时自动重连并重试（最多 _max_reconnect 次）。
        重连前丢弃坏连接，避免每次操作都复用已失效的连接导致持续失败。
        """
        if self.db_type not in ('mysql', 'postgres'):
            return func(*args, **kwargs)
        for attempt in range(self._max_reconnect + 1):
            try:
                result = func(*args, **kwargs)
                self._mark_conn_used()
                return result
            except Exception as e:
                if not self._is_reconnect_error(e):
                    raise
                if getattr(self._local, 'in_txn', False):
                    # 事务 pin 连接已死，回滚已不可能；事务内重试没有意义，
                    # 直接抛给调用方（下一次 transaction 会借到 ping 过的新连接）
                    raise
                if attempt >= self._max_reconnect:
                    logger.error(f"MySQL 连接断开且重连 {self._max_reconnect} 次后仍失败: {e}")
                    raise
                logger.warning(f"MySQL 连接断开（{e}），正在进行第 {attempt + 1} 次自动重连...")
                self._close_thread_conn()
                time.sleep(min(0.5 * (attempt + 1), 3))  # 递增退避，最多 3 秒
    @property
    def pool_status(self) -> dict:
        """获取连接池状态"""
        if self.db_type == 'mysql' and self._pool is not None:
            try:
                # DBUtils 3.x 用 _connections（int）记已借出数，没有 _usage；
                # 旧写法恒为 0，池泄漏/耗尽在状态里完全看不见。
                checked_out = int(getattr(self._pool, '_connections', 0) or 0)
                idle = len(getattr(self._pool, '_idle_cache', []) or [])
                return {
                    'type': self.db_type,
                    'max': self._pool_max,
                    'min_cached': self._pool_min_cached,
                    'max_cached': self._pool_max_cached,
                    'checked_out': checked_out,
                    'idle': idle,
                    'total': checked_out + idle,
                }
            except Exception as _exc:
                logger.debug('[pool_status] 捕获异常后按降级路径继续: %s', _exc)
        if self.db_type == 'postgres' and self._pool is not None:
            try:
                stats = self._pool.get_stats()
                checked_out = int(getattr(stats, 'checked_out', 0) or 0)
                idle = int(getattr(stats, 'idle', 0) or 0)
                return {
                    'type': self.db_type,
                    'max': self._pool_max,
                    'min_cached': self._pool_min_cached,
                    'max_cached': self._pool_max_cached,
                    'checked_out': checked_out,
                    'idle': idle,
                    'total': checked_out + idle,
                }
            except Exception as _exc:
                logger.debug('[pool_status] PostgreSQL 状态读取失败: %s', _exc)
        return {
            'type': self.db_type,
            'path': getattr(self, '_db_path', None),
        }

    def close(self):
        """安全关闭：只释放**当前线程**的连接，绝不动共享连接池。

        这个方法是「谁都能调」的公开接口——插件里写数据库操作后顺手一句
        `ctx._db.close()` / `db.close()` 是极常见的写法。而 `Database` 实例全进程
        只有一份（`framework.db`），MySQL 连接池一旦被关就不会自动重建，后面
        所有查询只会连番失败，只能重启进程。

        所以这里刻意**不**关池：
        - MySQL：什么都不做（池由 :meth:`shutdown` 在停机时关闭）；
        - SQLite：关掉本线程那条连接并清掉线程本地状态，下次查询自动重连。

        真正需要关整池的场合（框架退出、独立 CLI 收尾、测试拆解）调
        :meth:`shutdown`。
        """
        if self.db_type in ('mysql', 'postgres'):
            logger.debug('忽略 Database.close()：共享连接池不在运行期关闭，停机请用 shutdown()')
            return
        self._close_thread_conn()
        # 顺带回收已结束线程遗留的连接：dead_only 保证不碰活线程手里的那条，
        # 所以即使插件频繁调 close() 也不会误伤别的线程。
        self._close_tracked_conns(dead_only=True)

    def shutdown(self):
        """真正停机：关闭 MySQL 连接池 / 关闭所有已登记的 SQLite 连接。

        只应由框架退出路径、独立 CLI 脚本收尾、测试拆解调用。
        """
        if self.db_type in ('mysql', 'postgres'):
            if self._pool is not None:
                try:
                    self._pool.close()
                except Exception as e:
                    logger.warning(f"关闭 {self.db_type} 连接池失败: {e}")
                finally:
                    # 置空后连接获取能察觉误关并惰性重建；停机路径
                    # 进程即将退出，不会再有查询走到那里。
                    self._pool = None
        else:
            self._close_thread_conn()
            self._close_tracked_conns()
