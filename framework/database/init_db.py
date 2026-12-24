"""
数据库自动初始化模块
支持 MySQL 5.5~8.0（含 MariaDB 10.x）和 SQLite 全自动建表

兼容策略：
- MySQL <5.5.3  : charset=utf8,       collation=utf8_general_ci,        DATETIME→TIMESTAMP
- MySQL 5.5.3~5.6: charset=utf8mb4,   collation=utf8mb4_general_ci,     DATETIME→TIMESTAMP
- MySQL 5.7+    : charset=utf8mb4,   collation=utf8mb4_unicode_ci
- MySQL 8.0+    : charset=utf8mb4,   collation=utf8mb4_unicode_ci（保持兼容，不用 0900_ai_ci）
- MariaDB 10.x  : 按 5.7 对待
- SQLite        : 复用 db.py 的 SQL 翻译逻辑

调用方式：
- db.py 的 init_db() 启动时自动调用 auto_init_database(database)
- 也可独立运行: python -m framework.database.init_db
"""
import logging
import os
import re
import secrets

logger = logging.getLogger('zcbot')

# init.sql / init_mysql55.sql 中的默认管理员种子哈希（对应公开弱口令 admin123）。
# 首次初始化不会把这个哈希写进库，而是就地替换为随机强密码；此常量仅用于识别
# 并替换种子语句，以及兼容历史部署里仍在使用该哈希的账号。
_LEGACY_ADMIN_HASH = '$2b$12$YsniVDvsFqQU0ENEUQNVhuVqpbr/e03SBWLSEcaUFkmeQzOaMujpq'


def _generate_initial_admin_password():
    """生成首次初始化的随机强密码（96 bit 熵，不含 SQL 引号/反斜杠）。"""
    while True:
        password = secrets.token_urlsafe(12)
        if password != 'admin123':
            return password


_USERNAME_RE = re.compile(r'^[A-Za-z0-9_.-]{1,32}$')


def _valid_admin_username(name):
    """管理员用户名白名单：字母/数字/下划线/点/连字符，1~32 字符。"""
    return bool(name and _USERNAME_RE.fullmatch(name))


def _interactive_admin_credentials():
    """交互终端下的首次管理员账号密码引导。

    仅在 stdin/stdout 均为 TTY 且未显式禁用时启用；用户放弃、弱口令反复失败或
    EOF/Ctrl+C 时返回 None，由调用方回退到随机生成。返回 (username, password)。
    """
    import getpass
    import sys

    if os.environ.get('ZCBOT_NO_INTERACTIVE_SETUP') == '1':
        return None
    stdin, stdout = sys.stdin, sys.stdout
    if not (stdin and stdout and getattr(stdin, 'isatty', None)
            and stdin.isatty() and getattr(stdout, 'isatty', None) and stdout.isatty()):
        return None

    print('')
    print('================ 首次启动引导 ================')
    print('Zero Creat Bot（零点创造，简称 zcbot）需要设置 Web 管理后台的管理员账号。')
    print('密码将加密入库，重启后保持不变；非交互终端会自动生成随机密码并打印到日志。')
    print('============================================')
    try:
        raw_user = input('管理员用户名 [admin]: ').strip()
        username = raw_user or 'admin'
        if not _valid_admin_username(username):
            print('用户名仅允许字母/数字/下划线/点/连字符（1~32 位），已回退为 admin。')
            username = 'admin'
        for _ in range(3):
            password = getpass.getpass('设置管理员密码（至少 8 位，勿用 admin123）: ')
            if len(password) < 8 or password == 'admin123':
                print('密码需至少 8 位且不能为 admin123，请重试。')
                continue
            confirm = getpass.getpass('再次确认密码: ')
            if password != confirm:
                print('两次输入不一致，请重试。')
                continue
            print('管理员账号已设置：%s（密码已加密入库，请妥善保管）' % username)
            return username, password
        print('多次输入无效，改用自动生成随机密码。')
    except (EOFError, KeyboardInterrupt):
        print('\n已取消交互设置，改用自动生成随机密码。')
    return None


def _initial_admin_credentials():
    """返回 (首次初始化用户名, 密码, 来源)，来源 ∈ {'env', 'interactive', 'random'}。

    决策顺序：
      1. 环境变量 ZCBOT_INITIAL_ADMIN_PASSWORD（配 ZCBOT_INITIAL_ADMIN_USERNAME）
         —— 容器编排/自动化预设，最高优先级；
      2. 交互终端引导 —— 用户自己设定账号密码，重启不会丢；
      3. 随机强密码 —— 非交互且无预设时的兜底，明文打印到启动日志。

    公开弱口令 admin123 与过短口令一律忽略。
    """
    env_pw = os.environ.get('ZCBOT_INITIAL_ADMIN_PASSWORD')
    if env_pw and len(env_pw) >= 8 and env_pw != 'admin123':
        env_user = (os.environ.get('ZCBOT_INITIAL_ADMIN_USERNAME') or 'admin').strip()
        if not _valid_admin_username(env_user):
            env_user = 'admin'
        return env_user, env_pw, 'env'
    interactive = _interactive_admin_credentials()
    if interactive is not None:
        return interactive[0], interactive[1], 'interactive'
    return 'admin', _generate_initial_admin_password(), 'random'


def _initial_admin_password():
    """兼容包装：返回 (首次初始化密码, 是否来自环境变量)。"""
    _, password, source = _initial_admin_credentials()
    return password, source == 'env'


def _replace_admin_seed(stmt, password, username='admin'):
    """把 init.sql 中 admin 种子的固定哈希（及可选用户名）替换为指定凭据的 bcrypt 哈希。

    返回 (新 SQL, 明文密码)；无法识别种子结构时返回 (None, None)，调用方应
    跳过该种子而不是把已知弱口令写回库。
    """
    import bcrypt

    if _LEGACY_ADMIN_HASH not in stmt:
        return None, None
    hashed = bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt(12)).decode('utf-8')
    new_stmt = stmt.replace(_LEGACY_ADMIN_HASH, hashed, 1)
    if username != 'admin':
        new_stmt = new_stmt.replace("'admin'", "'" + username + "'", 1)
    return new_stmt, password

# 框架核心表清单（严格等于 sql/init.sql 会建出的表）。
#
# 边界必须与 init.sql 对齐：这张清单是"缺表自愈"的检测范围，若混入
# init.sql 不负责建的表（如 group_plugin_settings 由 schema.py 建），
# 初始化会每次都检测到"缺表"、建不出来、复验仍缺，永远报"未完成"。
_REQUIRED_TABLES = [
    'users', 'groups_info', 'group_members', 'plugins', 'commands',
    'dynamic_commands', 'tasks', 'admin_users', 'audit_logs',
    'plugin_configs', 'system_config', 'ip_blacklist', 'core_config',
    'perm_groups', 'perm_group_nodes', 'perm_user_nodes', 'perm_tracks',
    'perm_audit', 'api_tokens',
]

# 由 schema.py（_auto_create_tables）负责建的扩展表：不在 init.sql 内，
# 因此不参与 init 阶段的缺失检测，但启动后整体自检要一并核对。
_EXTENSION_TABLES = ['group_plugin_settings', 'drive', 'workflows', 'workflow_bindings',
                     'webchat_messages', 'media_messages']


def _all_table_names(database, targets) -> set:
    """一次性取回当前库全部表名（批量），兼容只有逐表接口的存储后端。

    ``Database.all_table_names()`` 用一次 SELECT 拿全表名，把启动期「缺表
    自检」的 N 次串行往返压缩成 1 次；SqlSimEngine（debug 模式）/ 测试桩等
    没有批量接口时回退为逐表 ``table_exists``，语义不变（仅往返数不同）。
    """
    batch = getattr(database, 'all_table_names', None)
    if callable(batch):
        return {str(t).lower() for t in batch()}
    return {t for t in targets if database.table_exists(t)}


def missing_required_tables(database, include_extension: bool = False) -> list:
    """返回核心表中当前缺失的表名（按 _REQUIRED_TABLES 顺序）。

    必须有这个自检：历史实现只用 admin_users + plugins 两张表当"是否已初始化"的探针，
    一旦运行中出现部分表丢失（手工 DROP、磁盘回滚、迁移中断），探针仍是"已初始化"
    → 整个初始化被跳过，缺失的表永远不会重建，直到相关功能写库时报错才暴露。

    include_extension=True 时把 schema.py 负责的扩展表也纳入核对（用于启动后
    整体自检；init 阶段的建表只能覆盖 init.sql 内的表，故默认不纳入）。

    检查本身失败（DB 不可达/权限异常）不视作"表缺失"，向上抛出交由调用方按
    "无法确认表结构完整性"处理——否则连接故障会被误判成需要建表。

    表存在性改为一次批量探测 + 内存过滤：检测结论与逐表 table_exists 完全一致，
    但把 18 张表的 18 次串行往返降到 1 次。
    """
    # 【踩坑保佑】v1.8.9 _REQUIRED_TABLES 从未被使用
    # 坑：探针只看两张表，运行中丢表永不重建  →  missing_required_tables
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

    targets = list(_REQUIRED_TABLES)
    if include_extension:
        targets += [t for t in _EXTENSION_TABLES if t not in targets]
    try:
        existing = _all_table_names(database, targets)
    except Exception as e:
        raise RuntimeError(f"批量检查表结构完整性时失败: {e}") from e
    return [t for t in targets if t not in existing]


def _ddl_table_name(stmt: str):
    """从 CREATE TABLE 语句提取表名（小写）；非建表语句返回 None。"""
    m = re.match(
        r'\s*CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`"\[]?([A-Za-z0-9_]+)',
        stmt, re.IGNORECASE)
    return m.group(1).lower() if m else None


def _dml_target_table(stmt: str):
    """从 INSERT/REPLACE 语句提取目标表名（小写）；其它语句返回 None。"""
    m = re.match(
        r'\s*(?:INSERT|REPLACE)\s+(?:IGNORE\s+)?(?:OR\s+\w+\s+)?INTO\s+[`"\[]?([A-Za-z0-9_]+)',
        stmt, re.IGNORECASE)
    return m.group(1).lower() if m else None


def _apply_init_sql(database, transform=None, label="建表", exec_fn=None,
                    sql_filename="init.sql", seed_credentials=True) -> dict:
    """按「只补缺失表」的方式应用初始化 SQL，返回统计而不是靠异常抛出。

    为什么不能无脑全量重跑：init.sql 除 18 条 CREATE TABLE 外还有 3 条种子 INSERT
    （默认权限组 / 默认管理员 / 默认系统配置）。其中 admin_users、system_config 的
    INSERT 没有去重语义，全量重跑会插出重复行。

    规则：
      - 表已存在 → 整条 CREATE 跳过（不执行任何副作用）；
      - 表缺失   → 执行 CREATE，并把它记入本次新建集合；
      - 种子 INSERT → 仅当目标表是本次新建时才执行（表刚建出来必定为空，插一次即正确）。

    ``seed_credentials=False`` 时跳过默认管理员种子：运行期补表属于恢复动作，
    不能把已知默认口令重新种回库（那等于给了任何能删表的人一个后门账号）。

    失败不再吞成 debug：收集 (表名, 错误摘要) 返回，由调用方按"是否影响可用性"告警。

    exec_fn：实际执行器（MySQL 分支需用已 USE 到目标库的专用 cursor）。
    """
    # 【踩坑保佑】v1.8.9 建表假成功
    # 坑：逐表except压成debug，建0张表也报完成  →  _apply_init_sql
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

    run = exec_fn or database.execute
    sql_file = _find_sql_file(sql_filename)
    if not sql_file:
        return {"created": [], "skipped": 0,
                "failed": [("*", f"未找到 sql/{sql_filename}")],
                "no_file": True}

    with open(sql_file, encoding='utf-8') as f:
        sql_content = f.read()

    created, skipped, failed = [], 0, []
    # 一次性取回现有表名：逐条 CREATE 前的 table_exists 改为内存判断，建表
    # 成功后增量补入，避免「check → CREATE → check」交替触发 N 次串行往返。
    # 无批量接口的后端（debug 模拟 / 测试桩）仍走原来的逐表检查。
    batch = getattr(database, 'all_table_names', None)
    existing = ({str(t).lower() for t in batch()}
                if callable(batch) else None)
    for raw in _split_sql_statements(sql_content):
        stmt = _strip_leading_comments(raw)
        if not stmt:
            continue
        upper = stmt.upper()
        if upper.startswith(('CREATE DATABASE', 'USE ')):
            continue

        table = _ddl_table_name(stmt)
        if table is not None:
            if existing is not None:
                if table in existing:
                    skipped += 1
                    continue
            else:
                try:
                    if database.table_exists(table):
                        skipped += 1
                        continue
                except Exception as e:
                    logger.debug('[_apply_init_sql] 捕获异常后按降级路径继续: %s', e)
                    failed.append((table, f"存在性检查失败: {e}"))
                    continue
            sql = transform(stmt) if transform else stmt
            try:
                run(sql)
                created.append(table)
                if existing is not None:
                    existing.add(table)
            except Exception as e:
                logger.debug('[_apply_init_sql] 捕获异常后按降级路径继续: %s', e)
                failed.append((table, str(e)[:160]))
            continue

        # 种子数据：仅补「本次新建的表」，避免重复插入历史数据
        target = _dml_target_table(stmt)
        if target is not None and target not in created:
            continue
        if target == 'admin_users':
            if not seed_credentials:
                logger.warning(
                    "跳过默认管理员种子：本次属于运行期补表，不能把已知默认口令"
                    "重新写回库。请通过 CLI 或 WebUI 重置管理员密码后再登录。")
                continue
            # 首次初始化也不落已知弱口令：就地换成交互设置/环境变量预设/随机强密码，
            # 保证「新装能登录」与「禁用公开默认口令」同时成立。
            username, password, source = _initial_admin_credentials()
            replaced, password = _replace_admin_seed(stmt, password, username=username)
            if replaced is None:
                logger.error("未识别默认管理员种子结构，跳过播种以避免写入已知默认口令")
                failed.append(('admin_users', '未识别默认管理员种子结构'))
                continue
            stmt = replaced
            try:
                database.initial_admin_password = password
                database.initial_admin_username = username
                database.initial_admin_password_source = source
            except Exception:
                pass
            if source == 'env':
                logger.info("首次初始化已按 ZCBOT_INITIAL_ADMIN_PASSWORD 设置管理员账号：%s", username)
            elif source == 'interactive':
                logger.info("首次初始化已按交互引导设置管理员账号：%s（密码已加密入库）", username)
            else:
                logger.warning(
                    "首次初始化已生成随机管理员密码：admin / %s "
                    "（仅显示一次，请登录后立即修改；忘记密码可执行 "
                    "python -m framework.api.emergency_admin --reset 重置）。", password)
        sql = transform(stmt) if transform else stmt
        try:
            run(sql)
        except Exception as e:
            logger.debug('[_apply_init_sql] 捕获异常后按降级路径继续: %s', e)
            failed.append((target or "seed", str(e)[:160]))

    # 结果化日志：0 张表建出来必须一眼可见，而不是埋在 info 的"完成"里
    if failed:
        logger.warning(
            "%s：新建 %d 张、跳过 %d 张、失败 %d 条（首条失败：%s → %s）",
            label, len(created), skipped, len(failed), failed[0][0], failed[0][1])
    elif created:
        logger.info("%s：新建 %d 张表（跳过已存在 %d 张）", label, len(created), skipped)
    else:
        logger.debug("%s：无需新建（%d 张表均已存在）", label, skipped)
    return {"created": created, "skipped": skipped, "failed": failed, "no_file": False}


def _warn_if_no_admin(database) -> None:
    """初始化/补表后若 admin_users 为空，明确提示还有文件应急管理员可用。"""
    try:
        row = database.query_one("SELECT COUNT(*) AS n FROM admin_users")
        count = int(next(iter(row.values()))) if row else 0
    except Exception:
        return
    if count:
        return
    logger.warning(
        "数据库 admin_users 表为空：当前没有任何数据库管理员，WebUI 无法用库内账号登录。"
        "如已生成文件应急管理员，请用 data/admin_emergency.yaml 中的账号登录；"
        "也可执行 python -m framework.api.emergency_admin --reset 重新生成凭据，"
        "或在数据库恢复后通过 CLI/WebUI 重新创建管理员。")


def _ensure_marker(database, tables=None) -> None:
    """标记缺失但已判定「已初始化」时补写，并带上证据说明。

    ``is_initialized()`` 本身是纯查询（它也被直接建表/迁移的路径调用，
    不该有落盘副作用），标记的补写统一在这里完成。
    """
    from . import integrity

    if integrity.read_marker(database) is not None:
        return
    integrity.mark_initialized(
        database, tables, evidence='库内已有业务数据（标记文件缺失）')
    logger.warning(
        "初始化标记缺失，但库内已存在业务数据：按「已初始化」处理，"
        "不重建缺失表、不写入默认管理员口令。已补写标记 %s。",
        integrity.marker_path(database))


def auto_init_database(database, allow_repair: bool | None = None) -> bool:
    """自动检测并初始化数据库。

    返回 True 表示执行了初始化动作，False 表示核心表本就齐全（无需动作）。

    关键规则：**首次安装才建表，运行期丢表只告警不补建。**

    区分依据是落库文件之外的初始化标记（``integrity.py``）：表被 DROP 不会连带
    删掉标记，所以「标记存在 + 核心表缺失」可以明确判定为运行期丢表。此时默认
    只打 error 告警并置 ``schema_incomplete``，不执行任何 CREATE、不播种默认
    管理员账号 —— 否则谁删了表，谁就能拿回一个已知默认口令的管理员。

    显式 ``allow_repair=True``（或配置 ``database.repair_missing_tables: true``）
    才补建，且补建时**跳过默认管理员种子**。
    """
    from . import integrity

    try:
        missing = missing_required_tables(database)
    except Exception as e:
        # 自检本身跑不起来（schema 损坏 malformed、连接断开、权限异常）说明
        # 数据库已无法安全使用。此时**必须向上抛**，让 init_db 走明确的降级分支：
        # 若在这里只打一条 error 然后 return False，后续 18 条建表语句会各自失败
        # 一次，把真正的根因埋进几十行 WARN 里（实测就是这种表现）。
        raise RuntimeError(f"数据库结构自检失败: {e}") from e

    if not missing:
        logger.debug("核心表齐全（%d 张），跳过自动初始化", len(_REQUIRED_TABLES))
        # 表齐不等于索引齐：早期版本在 SQLite 上把内联 INDEX 整行删掉了，
        # 存量库至今没有任何二级索引。这里幂等补建（已有则空操作）。
        if getattr(database, 'db_type', '') == 'sqlite':
            try:
                _ensure_sqlite_indexes(database)
            except Exception as e:
                logger.debug("SQLite 索引补建异常（不影响启动）: %s", e)
        # 存量库/升级上来的库：表齐全即视为已初始化，补写标记，供下次丢表时判定。
        if integrity.read_marker(database) is None:
            try:
                from .migrations import ensure_ledger

                ensure_ledger(database)
            except Exception as e:
                logger.debug("迁移账本预建失败（不影响启动）: %s", e)
            _ensure_marker(database, list(_REQUIRED_TABLES))
        _warn_if_no_admin(database)
        return False

    already_initialized = integrity.is_initialized(database)
    if already_initialized:
        # 证据判成已初始化但标记不在（换机恢复 / 标记未随库走）：补写，
        # 让后续 may_create 的「是否曾存在」判定稳定下来。
        _ensure_marker(database)
    if allow_repair is None:
        cfg = getattr(database, 'config', None) or {}
        allow_repair = bool(cfg.get('repair_missing_tables', False))

    if already_initialized and not allow_repair:
        # 运行期丢表：告警，不补。
        detail = ", ".join(missing)
        logger.error(
            "检测到数据库核心表缺失（%d 张：%s），但该库此前已完成初始化。"
            "按策略不自动补建：重建会产生空表，默认管理员等种子数据还可能被"
            "重新写入。请从 data/backups/ 恢复最近备份，或确认后显式开启 "
            "database.repair_missing_tables（补建不会恢复默认管理员口令），"
            "再重启。",
            len(missing), detail)
        try:
            database.schema_incomplete = list(missing)
        except Exception:
            pass
        return False

    if already_initialized:
        logger.warning(
            "运行期补表已显式授权：将补建 %d 张缺失表 %s，并跳过默认管理员种子。",
            len(missing), ", ".join(missing))
    else:
        logger.info("首次初始化：检测到 %d 张核心表缺失（%s），开始建表...",
                    len(missing), ", ".join(missing))

    try:
        if database.db_type == 'mysql':
            stats = _init_mysql(database, seed_credentials=not already_initialized)
        elif database.db_type == 'postgres':
            stats = _init_postgres(database, seed_credentials=not already_initialized)
        elif database.db_type == 'debug':
            stats = _init_debug(database, seed_credentials=not already_initialized)
        else:
            stats = _init_sqlite(database, seed_credentials=not already_initialized)
    except Exception as e:
        logger.error("数据库自动初始化异常中断: %s —— 下方仍会复验缺失表", e)
        stats = {"created": [], "skipped": 0, "failed": [("*", str(e)[:160])]}

    # MySQL 分支用原生 cursor 建表（不走 Database.execute），DDL 不会触发
    # 元数据快照的增量维护；且 _apply_init_sql 用本地表名集合判断，也需要把
    # 新建表同步回快照。这里统一重拉一次（一次批量往返），保证后续迁移与
    # 复验看到的是最新结构，而不是建表前的旧快照。
    refresh = getattr(database, 'refresh_schema_snapshot', None)
    if callable(refresh):
        try:
            refresh()
        except Exception as e:
            logger.debug("刷新表结构元数据快照失败（不影响初始化结果）: %s", e)

    # 复验：初始化"跑过"不等于"建成了"
    try:
        still_missing = missing_required_tables(database)
    except Exception as e:
        logger.error("数据库初始化后复验失败（%s）：无法确认表是否补齐", e)
        return True

    if still_missing:
        logger.error(
            "数据库初始化未完成：仍缺失 %d 张表 %s（本次新建 %d 张，失败 %d 条）。"
            "相关功能写库会失败，请检查数据库用户建表权限、磁盘空间与 DDL 方言兼容性。",
            len(still_missing), ", ".join(still_missing),
            len(stats.get("created", [])), len(stats.get("failed", [])))
        try:
            database.schema_incomplete = list(still_missing)
        except Exception:
            pass
        return True

    from . import integrity

    # 标记「已初始化」之前先把迁移账本落下来。顺序反了会出现：标记已 ready，
    # 但账本还不存在，下一次启动的防重放保护就会把正常迁移当成「账本被删」拦住。
    try:
        from .migrations import ensure_ledger

        ensure_ledger(database)
    except Exception as e:
        logger.debug("迁移账本预建失败（不影响建表结果）: %s", e)

    integrity.mark_initialized(database, list(_REQUIRED_TABLES))
    logger.info(
        "数据库自动初始化完成：本次新建 %d 张表（%s），核心表 %d 张已全部就绪",
        len(stats.get("created", [])),
        ", ".join(stats.get("created", [])) or "无",
        len(_REQUIRED_TABLES))
    _warn_if_no_admin(database)
    return True


# ── MySQL 初始化 ──────────────────────────────────────────────

def _get_mysql_version(conn) -> dict:
    """获取 MySQL 版本信息"""
    cursor = conn.cursor()
    cursor.execute("SELECT VERSION()")
    version_str = cursor.fetchone()[0]
    cursor.close()

    m = re.match(r'(\d+)\.(\d+)\.(\d+)', str(version_str))
    if not m:
        return {'major': 5, 'minor': 7, 'patch': 0, 'is_mariadb': False, 'str': version_str}

    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    is_mariadb = 'mariadb' in version_str.lower()

    # MariaDB 10.x 对应 MySQL 5.7 级别的功能
    if is_mariadb and major >= 10:
        major, minor = 5, 7

    return {
        'major': major, 'minor': minor, 'patch': patch,
        'is_mariadb': is_mariadb, 'str': version_str,
    }


def _get_charset_collation(ver: dict) -> tuple:
    """根据 MySQL 版本返回 (charset, collation)"""
    major, minor = ver['major'], ver['minor']
    if major < 5 or (major == 5 and minor < 5):
        # <5.5: 只能用 utf8
        return ('utf8', 'utf8_general_ci')
    if major == 5 and minor == 5:
        # 5.5.x: 支持 utf8mb4 但 collation 只有 general_ci
        return ('utf8mb4', 'utf8mb4_general_ci')
    if major == 5 and minor == 6:
        # 5.6.x: utf8mb4_unicode_ci 可能有问题，用 general_ci 更稳
        return ('utf8mb4', 'utf8mb4_general_ci')
    # 5.7+ / 8.0+: 完整支持 unicode_ci
    return ('utf8mb4', 'utf8mb4_unicode_ci')


def _adapt_ddl_for_mysql(ddl: str, ver: dict) -> str:
    """根据 MySQL 版本适配 DDL 语句"""
    major, minor = ver['major'], ver['minor']

    # 5.5/5.6: DATETIME 不支持 DEFAULT CURRENT_TIMESTAMP 和 ON UPDATE CURRENT_TIMESTAMP
    # 改为 TIMESTAMP（5.5 的 TIMESTAMP 支持这两个特性）
    if major == 5 and minor <= 6:
        ddl = ddl.replace(
            'DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP',
            'TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP'
        )
        ddl = ddl.replace(
            'DATETIME DEFAULT CURRENT_TIMESTAMP',
            'TIMESTAMP DEFAULT CURRENT_TIMESTAMP'
        )

    return ddl


def _init_mysql(database, seed_credentials=True) -> dict:
    """MySQL 模式自动建表：只补缺失表，返回 {created, skipped, failed}。

    连接分两步：先不指定库连上去 CREATE DATABASE，再 USE 目标库做表级初始化。
    表级语句交给 _apply_init_sql 统一按「缺失才建 + 种子只随新建表插入」处理。
    """
    config = database.config
    db_name = config.get('database', 'zcbot')

    # 与连接池 db_conn.py 用同一套超时：直连若不等超时，握手后服务端
    # 停止响应会把整个启动流程无限挂住（连接池反而有界）。
    def _timeout(attr: str, key: str, default: float) -> float:
        return float(getattr(database, attr, config.get(key, default)))

    # 直连 MySQL 服务器（不指定 database），用于创建数据库
    conn = database._pymysql.connect(
        host=config.get('host', '127.0.0.1'),
        port=int(config.get('port', 3306)),
        user=config.get('user', 'root'),
        password=config.get('password', ''),
        charset='utf8mb4',
        autocommit=True,
        connect_timeout=_timeout('_connect_timeout', 'connect_timeout', 10),
        read_timeout=_timeout('_read_timeout', 'read_timeout', 30),
        write_timeout=_timeout('_write_timeout', 'write_timeout', 30),
    )

    try:
        ver = _get_mysql_version(conn)
        charset, collation = _get_charset_collation(ver)
        logger.info(
            f"MySQL 版本: {ver['str']} (MariaDB={ver['is_mariadb']}), "
            f"使用 charset={charset}, collation={collation}"
        )

        cursor = conn.cursor()
        try:
            # 创建数据库
            cursor.execute(
                f"CREATE DATABASE IF NOT EXISTS `{db_name}` "
                f"DEFAULT CHARACTER SET {charset} COLLATE {collation}"
            )
            cursor.execute(f"USE `{db_name}`")
            # MySQL 5.5/5.6 一张表只允许一个 TIMESTAMP 自动初始化列；init.sql
            # 每表最多 3 个 DATETIME DEFAULT CURRENT_TIMESTAMP，经过
            # _adapt_ddl_for_mysql 改写后必然报 Incorrect table definition。
            # 专为 5.5 写的 init_mysql55.sql 用 DATETIME DEFAULT NULL 回避了该限制，
            # 但此前从未被加载过（死文件）。这里真正接入它，且不再做 DDL 改写。
            old_mysql = ver['major'] == 5 and ver['minor'] <= 6
            init_file = 'init_mysql55.sql' if old_mysql else 'init.sql'
            if old_mysql:
                logger.info(
                    "MySQL 5.5/5.6 检测到，改用 sql/init_mysql55.sql 建表"
                    "（避免多 TIMESTAMP 自动列导致的建表失败）")

            from framework.database.dialect import (
                MYSQL_KEY_LIMIT_MODERN,
                MYSQL_KEY_LIMIT_OLD,
                _mysql_prefix_indexes,
            )
            key_limit = MYSQL_KEY_LIMIT_OLD if old_mysql else MYSQL_KEY_LIMIT_MODERN

            def _transform_ddl(stmt):
                """建表前的 DDL 改写。

                两件事必须分开看：
                  1. DATETIME → TIMESTAMP 只对 5.5/5.6 **之前**的 init.sql 有意义；
                     init_mysql55.sql 已用 DATETIME DEFAULT NULL 自行规避，不能再改。
                  2. 索引前缀改写**两个分支都要做**，5.5/5.6 的 767 字节上限更严。
                历史 bug：这里只传了 _adapt_ddl_for_mysql，而 _apply_init_sql 用
                exec_fn=cursor.execute 裸执行、不经过 Database.execute 的方言翻译，
                于是 _mysql_prefix_indexes 在建表路径上从未生效 ——
                init.sql / init_mysql55.sql 里的 dynamic_commands、audit_logs、
                api_tokens 在 5.5/5.6 上直接报 1071 建不出来。
                """
                if not old_mysql:
                    stmt = _adapt_ddl_for_mysql(stmt, ver)
                return _mysql_prefix_indexes(stmt, max_key_bytes=key_limit)

            return _apply_init_sql(
                database,
                transform=_transform_ddl,
                label="MySQL 建表",
                exec_fn=cursor.execute,
                sql_filename=init_file,
                seed_credentials=seed_credentials,
            )
        finally:
            cursor.close()
    finally:
        conn.close()


# ── SQLite 初始化 ─────────────────────────────────────────────

def _ensure_sqlite_indexes(database, sql_filename="init.sql") -> dict:
    """为 SQLite 补建 init.sql 里声明的**普通索引**（幂等，可反复执行）。

    背景：SQLite 的 CREATE TABLE 不支持内联 `INDEX idx (col)`，方言层只能把这些
    声明删掉。历史上删完就没了，导致 SQLite 部署**一个二级索引都不存在**，
    所有按非唯一列过滤的查询都是全表扫描。

    这条路必须独立于「只补缺失表」：`_apply_init_sql` 在表已存在时会直接跳过，
    存量部署永远走不到补建逻辑。所以这里用 CREATE INDEX IF NOT EXISTS 无条件跑，
    已有的索引是空操作，缺的补上；大表首次补建会有一次性耗时，属必要成本。
    """
    from framework.database.dialect import build_sqlite_index_ddl, extract_plain_indexes

    sql_file = _find_sql_file(sql_filename)
    if not sql_file:
        return {"created": 0, "failed": []}

    with open(sql_file, encoding='utf-8') as f:
        sql_content = f.read()

    indexes = extract_plain_indexes(sql_content)
    if not indexes:
        return {"created": 0, "failed": []}

    try:
        existing_tables = {str(t).lower() for t in database.all_table_names()}
    except Exception as _exc:
        logger.debug('[_ensure_sqlite_indexes] 捕获异常后按降级路径继续: %s', _exc)
        existing_tables = set()

    created, failed = 0, []
    for ddl in build_sqlite_index_ddl(indexes):
        # 表不存在就别建（CREATE INDEX 会报 no such table）
        m = re.search(r'ON\s+"([^"]+)"', ddl)
        if m and m.group(1).lower() not in existing_tables:
            continue
        try:
            database.execute(ddl)
            created += 1
        except Exception as e:
            logger.debug('[_ensure_sqlite_indexes] 捕获异常后按降级路径继续: %s', e)
            failed.append((ddl[:60], str(e)[:100]))

    if failed:
        logger.warning("SQLite 索引补建：失败 %d 个（首个：%s → %s）",
                       len(failed), failed[0][0], failed[0][1])
    else:
        logger.debug("SQLite 索引补建：%d 个索引已就绪", created)
    return {"created": created, "failed": failed}


def _ensure_postgres_indexes(database, sql_filename="init.sql") -> dict:
    """补建 init.sql 里的普通索引（PG 建表翻译会移除内联 INDEX 声明）。"""
    from framework.database.dialect import build_sqlite_index_ddl, extract_plain_indexes

    sql_file = _find_sql_file(sql_filename)
    if not sql_file:
        return {"created": 0, "failed": []}
    with open(sql_file, encoding='utf-8') as f:
        indexes = extract_plain_indexes(f.read())
    if not indexes:
        return {"created": 0, "failed": []}
    created, failed = 0, []
    for ddl in build_sqlite_index_ddl(indexes):
        try:
            database.execute(ddl)
            created += 1
        except Exception as e:
            failed.append((ddl[:60], str(e)[:100]))
    if failed:
        logger.warning("PostgreSQL 索引补建：失败 %d 个（首个：%s → %s）",
                       len(failed), failed[0][0], failed[0][1])
    return {"created": created, "failed": failed}


def _init_postgres(database, seed_credentials=True) -> dict:
    """PostgreSQL 模式自动建表：走框架统一翻译层，只补缺失表。"""
    from framework.database.dialect import _translate_sql_for_postgres

    stats = _apply_init_sql(
        database, transform=_translate_sql_for_postgres, label="PostgreSQL 建表",
        seed_credentials=seed_credentials)
    try:
        stats = dict(stats)
        stats['indexes'] = _ensure_postgres_indexes(database)['created']
    except Exception as e:
        logger.debug("PostgreSQL 索引补建异常（不影响建表结果）: %s", e)
    return stats


def _init_sqlite(database, seed_credentials=True) -> dict:
    """SQLite 模式自动建表（复用 db.py 的 SQL 翻译）：只补缺失表。"""
    from framework.database.db import _translate_sql_for_sqlite

    stats = _apply_init_sql(
        database, transform=_translate_sql_for_sqlite, label="SQLite 建表",
        seed_credentials=seed_credentials)
    # 建表后补建普通索引（见 _ensure_sqlite_indexes 的说明）
    try:
        idx = _ensure_sqlite_indexes(database)
        stats = dict(stats)
        stats['indexes'] = idx.get('created', 0)
    except Exception as e:
        logger.debug("SQLite 索引补建异常（不影响建表结果）: %s", e)
    return stats


def _init_debug(database, seed_credentials=True) -> dict:
    """调试模式（SqlSimEngine）建表：执行原生 init.sql 的 DDL（MySQL 方言）。

    SqlSimEngine 本就是 MySQL 方言模拟器，无需 SQLite 翻译，喂原生 CREATE 即可，
    并据其中的 UNIQUE KEY 记录冲突键，使 INSERT..ON DUPLICATE KEY UPDATE 真正去重
    （否则表由 INSERT 惰性建出、无唯一键，重复同步会累积脏行）。

    种子数据同样只在「对应表本次新建」时插入，避免每次启动重复写管理员/系统配置。
    """
    return _apply_init_sql(database, label="调试模式建表",
                           seed_credentials=seed_credentials)


# ── 工具函数 ──────────────────────────────────────────────────

def _strip_leading_comments(stmt: str) -> str:
    """剥离语句前导的注释行与空行，返回第一条有效 SQL 行起的内容"""
    lines = stmt.splitlines()
    start = 0
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped or stripped.startswith('--'):
            start = i + 1
        else:
            break
    return '\n'.join(lines[start:]).strip()


def _find_sql_file(filename: str) -> str:
    """查找 SQL 文件（项目根 ./sql/<file> 优先，并向上回溯若干级以防 framework 被 vendored 到不同层级）。

    framework 本体与下游项目（framework/ 作为子目录）的 sql/ 均在项目根目录，
    故需从 framework/database 上溯到 framework 的父目录（即项目根）。
    """
    # 【踩坑保佑】v1.5.0 init_db SQL 路径查找
    # 坑：_find_sql_file只上溯到framework，全链路缺表  →  _find_sql_file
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

    here = os.path.dirname(os.path.abspath(__file__))
    search_dirs = [here]
    cur = here
    for _ in range(4):
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
        search_dirs.append(cur)
    for d in search_dirs:
        for cand in (os.path.join(d, 'sql', filename), os.path.join(d, filename)):
            if os.path.isfile(cand):
                return cand
    return None


def _split_sql_statements(sql: str) -> list:
    """
    按分号分割 SQL 语句
    智能跳过字符串内的分号和注释行
    """
    statements = []
    current = []
    in_string = False
    quote_char = None
    in_comment = False

    i = 0
    while i < len(sql):
        char = sql[i]

        # 处理单行注释
        if not in_string and char == '-' and i + 1 < len(sql) and sql[i + 1] == '-':
            # 跳过到行尾
            while i < len(sql) and sql[i] != '\n':
                current.append(sql[i])
                i += 1
            continue

        # 处理字符串
        if char in ("'", '"') and not in_comment:
            if not in_string:
                in_string = True
                quote_char = char
            elif quote_char == char:
                in_string = False
                quote_char = None

        current.append(char)

        # 语句结束
        if char == ';' and not in_string:
            statements.append(''.join(current))
            current = []

        i += 1

    if current:
        stmt = ''.join(current).strip()
        if stmt:
            statements.append(stmt)

    return statements


# ── 独立运行入口 ──────────────────────────────────────────────

def _main():
    """独立运行: python -m framework.database.init_db [config.yaml]"""
    import sys

    from framework.config import load_config
    from framework.database.db import _parse_sqlite_type, init_db

    config_path = sys.argv[1] if len(sys.argv) > 1 else None
    config = load_config(config_path)

    print(f"数据库配置: {config.get('database', {})}")
    db_config = _parse_sqlite_type(config.get('database', {}))

    print(f"正在初始化 {db_config.get('type', 'sqlite')} 数据库...")
    db = init_db(config.get('database', {}))

    # 强制重新检查并初始化
    result = auto_init_database(db)
    missing = missing_required_tables(db)
    if missing:
        print(f"数据库初始化未完成，仍缺失 {len(missing)} 张表: {', '.join(missing)}")
        db.shutdown()
        # 独立运行时把失败变成非零退出码，便于部署脚本/CI 直接判定
        sys.exit(1)
    if result:
        print("数据库初始化成功")
    else:
        print("数据库表已存在，无需初始化")

    db.shutdown()


if __name__ == '__main__':
    _main()
