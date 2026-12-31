"""框架版本「拉取检查」调度器（只读，绝不落地）。

设计边界（非常重要）：
  · 只从 GitHub **读取**最新 Release 信息并对比本地 VERSION；
  · 只打印到日志 + stdout（WorkBuddy 可见），有新版本打 ★ 标记；
  · **不下载、不覆盖、不重启、不写 GitHub**——真正的更新仍走
    POST /api/framework/update 由超管手动触发。

配置段 framework.version_check：
  enabled       总开关（默认 true）
  repo          仓库（默认 kuangxing6367/zcbot）
  interval_hours 拉取周期小时（默认 12）
  startup_delay 开机延迟秒数，避免拖慢启动（默认 5；0 表示立即）
  star_on_update 有新版本时打 ★ 标记（默认 true）
  announce_hours 允许打印提醒的小时窗 [起, 止]，如 [8, 23]；null 表示全天

启动流程：_finalize_startup 调 service.start()（后台任务，不阻塞就绪）；
stop() 调 service.stop()。
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time

import requests

from framework import net as _net

logger = logging.getLogger('zcbot')

DEFAULT_REPO = 'kuangxing6367/zcbot'
_PRE_RELEASE_PRIORITY = {
    'alpha': 0, 'a': 0, 'beta': 1, 'b': 1, 'rc': 2, 'dev': 0,
}


def parse_version_tuple(v: str):
    """版本字符串 → 可比较元组（与 app_helpers._parse_version_tuple 同语义）"""
    if not v:
        return None
    if '-' in v:
        base, _, pre = v.partition('-')
    else:
        base, pre = v, ''
    nums = re.findall(r'\d+', base)
    if not nums:
        return None
    base_tuple = tuple(int(n) for n in nums)
    priority = 3
    if pre:
        m = re.match(r'^([a-zA-Z]+)', pre)
        if m:
            priority = _PRE_RELEASE_PRIORITY.get(m.group(1).lower(), 3)
    pre_nums = tuple(int(n) for n in re.findall(r'\d+', pre)) if pre else ()
    return (*base_tuple, priority, *pre_nums)


def is_newer(remote: str, local: str) -> bool | None:
    """remote 是否比 local 新；无法比较返回 None（版本号缺失/非法）。"""
    r, local_t = parse_version_tuple(remote), parse_version_tuple(local)
    if r is None or local_t is None:
        return None
    n = max(len(r), len(local_t))
    return (r + (0,) * (n - len(r))) > (local_t + (0,) * (n - len(local_t)))


def local_version(root: str = '') -> str:
    """读本地版本：源码 checkout 读 VERSION 文件，wheel 安装态回退包元数据。

    原实现只认 ``root/VERSION``，pip 安装的 wheel 不在 site-packages 根放
    VERSION，于是启动日志永远打 ``本地 未知`` 且「有新版本」永远判不出来。
    """
    if root:
        try:
            with open(os.path.join(root, 'VERSION'), encoding='utf-8') as f:
                v = f.read().strip()
                if v:
                    return v
        except Exception as _exc:
            logger.debug('[version_check] 读 VERSION 失败: %s', _exc)
    try:
        from framework.migration.version import current_version

        v = current_version().raw
        if v and 'unknown' not in v:
            return v
    except Exception as _exc:
        logger.debug('[version_check] 读已安装版本元数据失败: %s', _exc)
    return ''


def fetch_latest(repo: str = DEFAULT_REPO, timeout: float = 12,
                 session_get=None) -> dict:
    """从 GitHub 拉取最新 Release（含 pre-release）并与本地对比。只读。

    返回 {ok, local, latest, tag, has_update, published_at, name, error}。
    session_get 可注入以便离线测试；缺省用 requests.get。
    """
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    cur = local_version(root)
    getter = session_get or requests.get
    try:
        resp = getter(
            f'https://api.github.com/repos/{repo}/releases?per_page=30',
            headers=_net.default_headers({'Accept': 'application/vnd.github+json'}),
            timeout=timeout,
        )
        if getattr(resp, 'status_code', None) != 200:
            return {'ok': False, 'local': cur, 'error': f'HTTP {resp.status_code}'}
        data = resp.json()
        if not isinstance(data, list) or not data:
            return {'ok': False, 'local': cur, 'error': '仓库无 Release'}
        # 取版本号最高者（而非发布时间最新，避免低版本覆盖）
        best, best_t = None, None
        for rel in data:
            tag = str(rel.get('tag_name') or '')
            tv = parse_version_tuple(tag.removeprefix('v'))
            if tv is None:
                continue
            if best_t is None or tv > best_t:
                best, best_t = rel, tv
        if best is None:
            return {'ok': False, 'local': cur, 'error': 'Release 版本号均无法解析'}
        tag = str(best.get('tag_name') or '')
        latest = tag.removeprefix('v')
        return {
            'ok': True,
            'local': cur,
            'latest': latest,
            'tag': tag,
            'has_update': is_newer(latest, cur),
            'published_at': best.get('published_at', ''),
            'name': best.get('name') or tag,
            'error': None,
        }
    except Exception as e:
        return {'ok': False, 'local': cur, 'error': f'{type(e).__name__}: {e}'}


class VersionCheckService:
    """后台版本拉取调度器。start() 非阻塞，周期任务在事件循环内运行。"""

    def __init__(self, config: dict = None, fetcher=None):
        cfg = (config or {}).get('framework', {}).get('version_check', {}) \
            if config is not None else {}
        if not isinstance(cfg, dict):
            cfg = {}
        self.enabled = bool(cfg.get('enabled', True))
        self.repo = str(cfg.get('repo') or DEFAULT_REPO)
        self.interval = max(1, float(cfg.get('interval_hours', 12) or 12)) * 3600
        self.startup_delay = max(0.0, float(cfg.get('startup_delay', 5) or 0))
        self.star_on_update = bool(cfg.get('star_on_update', True))
        self.announce_hours = cfg.get('announce_hours')
        self._fetcher = fetcher or fetch_latest
        self._task: asyncio.Task | None = None
        self._stop = False
        self.last_result: dict = {}
        self.last_check_at: float = 0.0
        self.update_notified: bool = False

    def _announce_allowed(self, when: float = None) -> bool:
        """时间窗过滤：announce_hours=[起,止] 时只在窗内打印。"""
        window = self.announce_hours
        if not isinstance(window, (list, tuple)) or len(window) != 2:
            return True
        try:
            hour = time.localtime(when or time.time()).tm_hour
            lo, hi = int(window[0]), int(window[1])
        except Exception:
            return True
        if lo <= hi:
            return lo <= hour <= hi
        return hour >= lo or hour <= hi  # 跨午夜窗（如 [22, 6]）

    def poll_once(self) -> dict:
        """执行一次拉取：写状态 + 日志 + stdout（有新版本打 ★）。"""
        result = self._fetcher(self.repo)
        self.last_result = dict(result)
        self.last_check_at = time.time()
        has = result.get('has_update')
        if not result.get('ok'):
            err = str(result.get('error') or '')
            logger.warning('[版本检查] 拉取失败: %s（不影响运行，稍后重试）', err)
            if 'CERTIFICATE_VERIFY_FAILED' in err or 'certificate verify failed' in err:
                logger.warning(
                    '[版本检查] 证书链校验未通过：本机可能装了 TLS 中间人（杀软/企业代理），'
                    '或系统根证书缺失。可设 REQUESTS_CA_BUNDLE 指向可用的 CA 包'
                    '（如 certifi 的 cacert.pem）；版本检查只用于提示更新，不传任何数据。')
            return result
        line = (f"[版本检查] 本地 {result.get('local') or '未知'} / "
                f"最新 {result.get('latest') or '未知'}（{result.get('tag')}）")
        if has and self.star_on_update:
            line += f"  ★ 有新版本：{result.get('name') or result.get('tag')}"
            self.update_notified = True
        elif has:
            line += '  有新版本（未开启星标标记）'
            self.update_notified = True
        else:
            line += '  已是最新'
        logger.info('%s', line)
        if self._announce_allowed(self.last_check_at):
            try:
                print(line, flush=True)  # WorkBuddy / 控制台可见
            except Exception:
                pass
        return result

    async def _loop(self):
        try:
            if self.startup_delay:
                await asyncio.sleep(self.startup_delay)
            while not self._stop:
                await asyncio.to_thread(self.poll_once)
                await asyncio.sleep(self.interval)
        except asyncio.CancelledError:
            return
        except Exception as e:
            logger.warning('[版本检查] 调度异常: %s', e)

    def start(self):
        if not self.enabled or self._task is not None:
            return
        self._stop = False
        self._task = asyncio.create_task(self._loop(), name='version-check')
        logger.info('[版本检查] 已启动：开机拉取 + 每 %g 小时一次（只读，不更新代码）',
                    self.interval / 3600)

    async def stop(self):
        self._stop = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    def status(self) -> dict:
        """供 WebUI /api/version-check 展示。"""
        return {
            'enabled': self.enabled,
            'repo': self.repo,
            'interval_hours': round(self.interval / 3600, 2),
            'last_check_at': self.last_check_at or None,
            'star_on_update': self.star_on_update,
            'update_notified': self.update_notified,
            'last': dict(self.last_result) if self.last_result else None,
        }


_service: VersionCheckService | None = None


def current() -> VersionCheckService | None:
    return _service


def start(config: dict = None):
    """框架启动入口：按配置创建并启动服务（配置缺失也按默认开启）。"""
    global _service
    _service = VersionCheckService(config)
    _service.start()
    return _service


async def stop():
    global _service
    if _service is not None:
        await _service.stop()
        _service = None
