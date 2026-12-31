"""全仓统一的路径解析层（只用标准库，可在依赖自检之前安全 import）。

历史上仓库里有两套互相矛盾的口径：
  · 可写状态（config.yaml / core_plugins.yaml / plugins / data）走 ``get_home()``；
  · 官方插件代码目录走 ``__file__`` 上溯，甚至同一个模块里两种混用。
本模块把两者收敛为一组函数，并让「状态」优先落在 ``<home>/data/``：

    <home>/data/config.yaml           主配置（新布局；旧布局在 <home>/ 根）
    <home>/data/core_plugins.yaml     官方插件启停清单
    <home>/data/plugins/              用户插件代码
    <home>/data/plugins_dat/          插件用户数据（早已在此）
    <home>/data/logs/                 日志（早已在此）
    <code_root>/core_plugins/         内核自带插件（代码，随包只读）
    <code_root>/framework/core/plugins/  可选的内核内嵌插件位置

兼容规则（不破坏既有部署与回归测试）：
  1. 显式传入的路径 / ``ZCBOT_CONFIG_PATH`` 永远优先；
  2. ``data/`` 下的文件存在即优先采用，否则回退旧的根目录位置；
  3. ``ZCBOT_STATE_LAYOUT=data`` 可在文件尚未迁移时强制指向 data 布局；
  4. ``ZCBOT_HOME`` 决定「可写状态根目录」，其余全部由它推导。

``framework.config.get_home()`` 已委托到 ``home_dir()``，避免两处实现漂移。
迁移子系统在内核 ``framework/migration/``：启动期自动执行（默认开启，
``config.yaml`` 的 ``framework.auto_migrate: false`` 可关闭），命令行入口
``python -m framework.migration --inspect``。本模块只保留路径解析，不承载迁移逻辑。
"""
import logging
import os
import sysconfig

logger = logging.getLogger('zcbot')

__all__ = [
    'cleanup_empty_legacy_dirs',
    'code_root',
    'core_plugins_dir',
    'core_plugins_yaml_path',
    'home_dir',
    'migration_state_path',
    'plugins_dat_dir',
    'resolve_config_path',
    'resolve_user_plugins_dir',
    'state_dir',
    'user_plugins_dir',
    'version_path',
    'webui_web_dir',
]

CONFIG_NAME = 'config.yaml'
CORE_YAML_NAME = 'core_plugins.yaml'
# 迁移账本 / 并发锁（由 framework/migration/ 维护，常量放此处避免两处漂移）
MIGRATION_STATE_NAME = '.zcbot-state-migration.json'
MIGRATION_LOCK_NAME = '.zcbot-state-migration.lock'


def code_root() -> str:
    """代码根目录（framework/ 的父目录）：源码运行=仓库根，pip 安装=site-packages。"""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _in_site_packages(path: str) -> bool:
    """判断代码根是否落在 Python 依赖安装目录（pip 安装态）。

    不能只比 ``sysconfig`` 的 purelib/platlib 字符串前缀：Windows 盘符大小写、
    venv / 可编辑安装导致 sysconfig 与实际安装路径不一致时都会漏判，漏判的后果
    是把 ``home_dir()`` 回退到 site-packages 本身，把配置 / 数据库写进安装目录。
    这里做大小写归一 + 路径段边界匹配，并以 ``site`` 模块与路径段作兜底。
    """
    try:
        p = os.path.normcase(os.path.abspath(path))
        candidates = set()
        paths = sysconfig.get_paths()
        for key in ('purelib', 'platlib'):
            d = paths.get(key)
            if d:
                candidates.add(os.path.normcase(os.path.abspath(d)))
        try:
            import site
            for d in site.getsitepackages():
                candidates.add(os.path.normcase(os.path.abspath(d)))
            candidates.add(os.path.normcase(os.path.abspath(site.getusersitepackages())))
        except Exception:
            pass
        for d in candidates:
            if p == d or p.startswith(d.rstrip(os.sep) + os.sep):
                return True
        # 兜底：可编辑安装 / --target 安装等场景下 sysconfig 与 site 都可能不含实际
        # 安装路径，按路径段识别 site-packages / dist-packages。
        parts = os.path.normcase(path).replace('\\', '/').replace('//', '/').split('/')
        if 'site-packages' in parts or 'dist-packages' in parts:
            return True
    except Exception as _exc:
        logger.debug('[_in_site_packages] 捕获异常后按降级路径继续: %s', _exc)
    return False


def home_dir() -> str:
    """可写状态根目录：ZCBOT_HOME > ~/.zcbot（pip 安装态）> 代码根（源码运行）。"""
    env = os.environ.get('ZCBOT_HOME')
    if env:
        return os.path.abspath(env)
    root = code_root()
    if _in_site_packages(root):
        return os.path.join(os.path.expanduser('~'), '.zcbot')
    return root


def state_dir() -> str:
    """状态目录：所有配置 / 插件 / 日志 / 锁文件的统一落点。"""
    return os.path.join(home_dir(), 'data')


def _prefer_data(name: str, explicit: str = None) -> str:
    if explicit:
        return os.path.abspath(explicit)
    env = os.environ.get('ZCBOT_CONFIG_PATH') if name == CONFIG_NAME else None
    if env:
        return os.path.abspath(env)
    in_data = os.path.join(state_dir(), name)
    legacy = os.path.join(home_dir(), name)
    if os.path.isfile(in_data):
        return in_data
    if os.path.isfile(legacy):
        # 存量旧布局继续沿用，由内核迁移子系统（启动期，默认开启）收敛到 data/
        return legacy
    if os.environ.get('ZCBOT_STATE_LAYOUT', '').strip().lower() == 'data':
        return in_data
    # 全新安装直接落 data/ 布局。
    # 原实现这里返回 legacy，于是全新装在 home 根生成 config.yaml，下次启动
    # 内核迁移又把它搬进 data/ —— 一次安装要跨两次启动才收敛，期间
    # 「新旧两处并存」会触发 manual-required，用户看到的是自己没做错什么
    # 却被要求人工确认该信哪份配置。
    return in_data


def resolve_config_path(explicit: str = None) -> str:
    """解析主配置路径。显式相对路径按 cwd → data/ → home/ 依次探测。"""
    if explicit and not os.path.isabs(explicit):
        candidates = (os.path.abspath(explicit),
                      os.path.join(state_dir(), explicit),
                      os.path.join(home_dir(), explicit))
        for c in candidates:
            if os.path.isfile(c):
                return c
        return candidates[0]
    return _prefer_data(CONFIG_NAME, explicit)


def core_plugins_yaml_path() -> str:
    """官方插件启停清单（唯一权威）路径。"""
    env = os.environ.get('ZCBOT_CORE_PLUGINS_YAML')
    if env:
        return os.path.abspath(env)
    return _prefer_data(CORE_YAML_NAME)


def core_plugins_dir() -> str:
    """内核自带插件代码目录：优先 framework/core/plugins，回退根目录 core_plugins。

    对应「core 下插件放于内核下」的重构目标：把官方插件视为内核能力，允许
    未来直接内嵌到 framework/core/plugins/；未迁移时保持原位置，零破坏。
    """
    inner = os.path.join(code_root(), 'framework', 'core', 'plugins')
    if os.path.isdir(inner):
        return inner
    return os.path.join(code_root(), 'core_plugins')


def _dir_has_entries(path: str) -> bool:
    """目录存在且有内容

    空目录不算「旧布局还在用」：源码仓库自带一个空 ``plugins/``、或迁移刚搬完
    留下空壳，都会让旧布局回退永远命中，插件目录被钉在代码目录里。
    """
    try:
        return os.path.isdir(path) and bool(os.listdir(path))
    except OSError:
        return False


def user_plugins_dir() -> str:
    """用户插件代码目录：data/plugins 存在即用，旧的 <home>/plugins 仍兼容。

    旧位置只在**确有内容**时才接管——空目录是空壳，不是证据。
    """
    in_data = os.path.join(state_dir(), 'plugins')
    legacy = os.path.join(home_dir(), 'plugins')
    if os.path.isdir(in_data):
        return in_data
    if _dir_has_entries(legacy):
        return legacy
    # 两处都不存在（全新安装）时给新布局路径，与 _prefer_data 同一口径：
    # 避免脚手架在旧位置建目录、运行时却只看 data/ 的错位。
    return in_data


def plugins_dat_dir() -> str:
    """插件用户数据目录（始终在 data 下）。"""
    return os.path.join(state_dir(), 'plugins_dat')


# 迁到 data/ 后可能残留在状态根下的空壳旧目录名（空目录没有内容可搬，迁移只能跳过）
LEGACY_STATE_DIR_NAMES = ('plugins', 'logs', 'plugins_dat')


def cleanup_empty_legacy_dirs(home: str = None) -> list[str]:
    """删除状态根下残留的「空壳」旧目录（plugins / logs / plugins_dat）。

    新布局已把三类目录收进 ``<home>/data/``；旧部署迁移时如果旧位置原本是
    空目录，没有内容可搬只能跳过，空壳会一直留在运行目录根下，用户看到
    ``plugins/`` 容易误以为插件仍应放在那里。启动时把确实为空的旧目录删掉：
    只处理固定名单、只删严格空目录（``os.rmdir`` 本身也不会删非空目录）、
    不跟随符号链接，删不掉就跳过。返回实际被删除的路径列表。
    """
    base = os.path.abspath(home) if home else home_dir()
    removed: list[str] = []
    for name in LEGACY_STATE_DIR_NAMES:
        path = os.path.join(base, name)
        try:
            if os.path.islink(path) or not os.path.isdir(path):
                continue
            if os.listdir(path):
                continue
            os.rmdir(path)
            removed.append(path)
        except OSError as _exc:
            logger.debug('[cleanup_empty_legacy_dirs] 跳过 %s: %s', path, _exc)
    return removed


def resolve_user_plugins_dir(configured: str = '') -> str:
    """按 ``plugin.dir`` 解析用户插件代码目录（空值走默认解析）。

    相对路径**以状态目录为基准**：新布局下 ``plugins`` 就是 ``data/plugins``。
    旧实现直接拼 ``home_dir()``，于是模板里的 ``dir: plugins`` 把插件目录钉死在
    仓库根目录——像 llm_load 这种会往插件目录写文件的组件，每轮启动都往根目录
    释放一遍，启动迁移刚把 ``plugins/`` 搬进 ``data/``，下一轮又被重建出来，
    布局探测永久停在 root/mixed，自动迁移永远收不了尾。

    存量部署兼容：状态目录下没有、而旧根目录有同名目录时回退旧位置；
    启动迁移把它搬进 ``data/`` 之后，下一轮自动切到新位置（收敛，不来回跳）。
    """
    if not configured:
        return user_plugins_dir()
    if os.path.isabs(configured):
        return configured
    in_state = os.path.join(state_dir(), configured)
    legacy = os.path.join(home_dir(), configured)
    if os.path.isdir(in_state):
        return in_state
    if _dir_has_entries(legacy):
        return legacy
    return in_state


def webui_web_dir() -> str:
    """WebUI 构建产物目录（代码资产，随内核插件分发）。"""
    return os.path.join(core_plugins_dir(), 'webui', 'web')


def webui_flutter_dir() -> str:
    """Flutter WebUI 产物目录（挂在 /flutter/，与默认 Vue 面板并存）。

    探测顺序：
      1. 环境变量 ``ZCBOT_FLUTTER_WEB_DIR``（部署时把产物放到任意位置）
      2. ``<code_root>/webui_flutter/build/web``（仓库内直接构建）
      3. ``<core_plugins>/webui/web_flutter``（随插件分发，和 Vue 产物同目录）

    都不存在时返回第 3 项——静态路由据此 404，不影响默认面板。
    """
    env = os.environ.get('ZCBOT_FLUTTER_WEB_DIR')
    if env:
        return os.path.abspath(env)
    built = os.path.join(code_root(), 'webui_flutter', 'build', 'web')
    if os.path.isdir(built):
        return built
    return os.path.join(core_plugins_dir(), 'webui', 'web_flutter')


def version_path() -> str:
    return os.path.join(code_root(), 'VERSION')


def migration_state_path() -> str:
    """状态目录迁移账本路径（由 framework.migration 读写）。"""
    return os.path.join(state_dir(), MIGRATION_STATE_NAME)
