"""矩阵测试的 DSN 构造与裸连接入口（独立成模块，避免测试之间互相 import conftest）。
"""
import os


def db_config(**over) -> dict:
    cfg = {
        'type': 'mysql',
        'host': os.environ.get('ZC_MYSQL_HOST', '127.0.0.1'),
        'port': int(os.environ.get('ZC_MYSQL_PORT', '3306')),
        'user': os.environ.get('ZC_MYSQL_USER', 'root'),
        'password': os.environ.get('ZC_MYSQL_PASSWORD', ''),
        'database': os.environ.get('ZC_MYSQL_DB', 'zc_dbmatrix'),
        'charset': os.environ.get('ZC_MYSQL_CHARSET', 'utf8mb4'),
        'pool_size': 4,
        'min_cached': 0,
        'max_cached': 4,
        'ping_interval': 5,
        'connect_timeout': 5,
        'read_timeout': 15,
        'write_timeout': 15,
    }
    cfg.update(over)
    return cfg


def pymysql_params(*, with_database: bool = True, **over) -> dict:
    """从 DSN 里挑出 pymysql.connect 认识的参数。

    不需要 database 的场合（建库、KILL 其它库的连接）用 with_database=False，
    这样即使目标库还不存在也能连上服务端。
    """
    cfg = db_config(**over)
    keys = ('host', 'port', 'user', 'password', 'database', 'charset',
            'connect_timeout', 'read_timeout', 'write_timeout')
    params = {k: cfg[k] for k in keys if k in cfg}
    if not with_database:
        params.pop('database', None)
    return params


def raw_connect(*, with_database: bool = True, **over):
    """建立一条不经过框架连接池的裸连接，用于制造死锁 / 杀连接 / 建库。"""
    import pymysql

    return pymysql.connect(
        autocommit=True, cursorclass=pymysql.cursors.DictCursor,
        **pymysql_params(with_database=with_database, **over))
