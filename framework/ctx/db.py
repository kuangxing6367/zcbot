"""PluginContext 同步/异步数据库操作与连接池（自 ctx.py 剥离的 mixin）"""
import asyncio
import logging
from contextlib import contextmanager

logger = logging.getLogger('zcbot')

from framework.security.sql_guard import GuardedConnection, check_plugin_sql


class PluginDatabaseMixin:

    def _guard_sql(self, sql: str) -> str:
        """插件 SQL 边界校验：核心表禁止破坏性写操作。"""
        return check_plugin_sql(sql, getattr(self, '_plugin_name', '?'))

    """同步/异步数据库操作与连接池"""

    def _journal(self, kind: str, detail: str):
        """记录一次 ctx 注册动作（加载期流水，供黑匣子 plugin_loaded 摘要）。"""
        try:
            self._register_journal.append({'kind': kind, 'detail': detail})
        except Exception as _exc:
            logger.debug('[_journal] 捕获异常后按降级路径继续: %s', _exc)

    # 以下方法依赖 PluginContext.__init__ 建立的实例字段

    # ---- 数据库操作（连接池） ----

    def db_query(self, sql: str, params: tuple = None) -> list:
        """查询数据库，返回 list[dict]"""
        return self._db.query(sql, params)

    def db_query_one(self, sql: str, params: tuple = None) -> dict:
        """查询单条，返回 dict 或 None"""
        return self._db.query_one(sql, params)

    def db_execute(self, sql: str, params: tuple = None) -> int:
        """执行插入/更新/删除，返回受影响行数"""
        self._guard_sql(sql)
        self._journal('db_execute', (sql or '')[:60])
        return self._db.execute(sql, params)

    def db_execute_many(self, sql: str, params_list: list) -> int:
        """批量执行，返回受影响行数"""
        self._guard_sql(sql)
        self._journal('db_execute_many', (sql or '')[:60])
        return self._db.execute_many(sql, params_list)

    def db_insert(self, sql: str, params: tuple = None) -> int:
        """插入并返回自增 ID"""
        self._guard_sql(sql)
        self._journal('db_insert', (sql or '')[:60])
        return self._db.insert(sql, params)

    def create_table(self, ddl: str):
        """
        插件建表统一入口（自动适配方言，无需判断数据库类型）
        - SQLite：自动翻译 MySQL 方言 DDL（ENUM→TEXT、AUTO_INCREMENT→AUTOINCREMENT、INDEX 移除等）
        - MySQL：自动将长列（TEXT / VARCHAR>191）索引改写为前缀索引 `col`(191)，避免错误 1170/1064
        """
        self._guard_sql(ddl)
        self._journal('create_table', (ddl or '')[:60])
        try:
            self._db.execute(ddl)
        except Exception as e:
            logger.error(f"[{self._plugin_name}] 建表失败: {e}")
            raise

    def db_connection(self):
        """
        获取一个数据库连接（高级用法，单进程专用）
        池模式下调用方 close() 会自动归还连接到池中
        适用于事务或多条连续操作：

            conn = ctx.db_connection()
            try:
                cursor = conn.cursor()
                cursor.execute("INSERT ...")
                cursor.execute("UPDATE ...")
                conn.commit()
            except:
                conn.rollback()
            finally:
                cursor.close()
                conn.close()  # 归还到池

        注意：双进程（dual_process）模式下 RemoteDatabase 不支持真实连接，
        本方法会抛 NotImplementedError；跨进程一致的写法请用 ``ctx.db_transaction()``。
        """
        return GuardedConnection(
            self._db.get_connection(), getattr(self, '_plugin_name', '?'))

    @contextmanager
    def db_transaction(self, conn=None):
        """插件事务入口，单进程与双进程都可用。

            with ctx.db_transaction():
                ctx.db_execute(...)
                ctx.db_insert(...)

        正常退出提交，块内抛异常自动回滚；底层委托 ``db.transaction()``，
        双进程模式会把块内调用固定到核心进程同一事务连接上。
        """
        self._journal('db_transaction', 'enter')
        try:
            with self._db.transaction(conn=conn) as tx_conn:
                # 事务块内若插件直接用 tx_conn.execute()，同样要走 SQL 边界
                yield GuardedConnection(tx_conn, getattr(self, '_plugin_name', '?'))
        finally:
            self._journal('db_transaction', 'exit')

    # ---- 异步数据库操作（不阻塞事件循环，async handler 推荐使用）----

    async def _db_thread(self, func, *args):
        """在数据库专用线程池执行（与默认线程池隔离；DB 繁忙时不影响消息处理）"""
        ex = getattr(self._framework, '_db_executor', None)
        if ex is not None:
            return await asyncio.get_running_loop().run_in_executor(ex, func, *args)
        return await asyncio.to_thread(func, *args)

    async def db_query_async(self, sql: str, params: tuple = None) -> list:
        """异步查询数据库，返回 list[dict]"""
        return await self._db_thread(self._db.query, sql, params)

    async def db_query_one_async(self, sql: str, params: tuple = None) -> dict:
        """异步查询单条，返回 dict 或 None"""
        return await self._db_thread(self._db.query_one, sql, params)

    async def db_execute_async(self, sql: str, params: tuple = None) -> int:
        """异步执行插入/更新/删除，返回受影响行数"""
        self._guard_sql(sql)
        return await self._db_thread(self._db.execute, sql, params)

    async def db_execute_many_async(self, sql: str, params_list: list) -> int:
        """异步批量执行，返回受影响行数"""
        self._guard_sql(sql)
        return await self._db_thread(self._db.execute_many, sql, params_list)

    async def db_insert_async(self, sql: str, params: tuple = None) -> int:
        """异步插入并返回自增 ID"""
        self._guard_sql(sql)
        return await self._db_thread(self._db.insert, sql, params)
    @property
    def db_pool_status(self) -> dict:
        """获取连接池状态信息"""
        return self._db.pool_status


class _PluginDbProxy:
    """插件侧只读能力代理。

    只暴露查询 / 写入 / 事务 / 建表 / 状态能力，不暴露 ``close`` / ``shutdown`` /
    ``get_connection`` / ``_db`` 等生命周期与原始连接接口，避免插件误关共享连接池。
    """

    __slots__ = ('_PluginDbProxy__owner',)

    def __init__(self, owner):
        self.__owner = owner

    def query(self, sql: str, params: tuple = None) -> list:
        return self.__owner.db_query(sql, params)

    def query_one(self, sql: str, params: tuple = None) -> dict:
        return self.__owner.db_query_one(sql, params)

    def execute(self, sql: str, params: tuple = None) -> int:
        return self.__owner.db_execute(sql, params)

    def execute_many(self, sql: str, params_list: list) -> int:
        return self.__owner.db_execute_many(sql, params_list)

    def insert(self, sql: str, params: tuple = None) -> int:
        return self.__owner.db_insert(sql, params)

    def scalar(self, sql: str, params: tuple = None):
        return self.__owner._db.scalar(sql, params)

    def exists(self, sql: str, params: tuple = None) -> bool:
        return self.__owner._db.exists(sql, params)

    def count(self, sql: str, params: tuple = None) -> int:
        return self.__owner._db.count(sql, params)

    def table_has_column(self, table_name: str, column_name: str) -> bool:
        return self.__owner._db.table_has_column(table_name, column_name)

    def create_table(self, ddl: str):
        return self.__owner.create_table(ddl)

    def save_image(self, data: bytes, *, image_key: str = None,
                   mime: str = '', filename: str = '') -> str:
        return self.__owner._db.save_image(
            data, image_key=image_key, mime=mime, filename=filename)

    def load_image(self, image_key: str):
        return self.__owner._db.load_image(image_key)

    def delete_image(self, image_key: str) -> bool:
        return self.__owner._db.delete_image(image_key)

    def transaction(self, conn=None):
        return self.__owner.db_transaction(conn=conn)

    @property
    def pool_status(self) -> dict:
        return self.__owner.db_pool_status

    async def query_async(self, sql: str, params: tuple = None) -> list:
        return await self.__owner.db_query_async(sql, params)

    async def query_one_async(self, sql: str, params: tuple = None) -> dict:
        return await self.__owner.db_query_one_async(sql, params)

    async def execute_async(self, sql: str, params: tuple = None) -> int:
        return await self.__owner.db_execute_async(sql, params)

    async def execute_many_async(self, sql: str, params_list: list) -> int:
        return await self.__owner.db_execute_many_async(sql, params_list)

    async def insert_async(self, sql: str, params: tuple = None) -> int:
        return await self.__owner.db_insert_async(sql, params)
