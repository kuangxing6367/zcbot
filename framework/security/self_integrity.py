"""框架源码完整性：启动时按随包清单校验 ``framework/**/*.py`` 的 sha256。

为什么要有这层
--------------
插件与扩展点共享同一个进程，任何能写 ``site-packages/framework`` 的人都能让
框架加载被改过的一行代码。启动时按清单比对一遍，能把「装完之后源码被替换」
这种事后篡改明确报出来，而不是等到某个后门跑起来才发现。

边界与取舍
----------
- **只读**：校验过程不写安装目录、不落缓存，避免污染 pip 安装出来的结果。
  清单本身就是 wheel 里的一个普通文件（``framework/integrity.json``），
  由构建侧生成，运行侧只读。
- **开发工作区自动跳过**：仓库里有 ``.git`` 时源码天天在改，逐文件报不一致
  只会淹没真正的告警。需要时用 ``ZCBOT_INTEGRITY=strict`` 强制校验。
- **可关闭**：``ZCBOT_INTEGRITY=off``（或配置 ``framework.verify_integrity``）
  直接跳过，给「我就是改了框架」的场景留出口。
- 只校验 ``.py``：``.pyc`` 由解释器按解释器版本重写，纳入比对只会制造假告警。
- 不一致不阻断启动：篡改与否需要人判断，框架只负责把事实和影响面摆出来。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger('zcbot')

MANIFEST_NAME = 'integrity.json'
ENV_SWITCH = 'ZCBOT_INTEGRITY'
SCOPE = 'framework/**/*.py'

_SKIP_VALUES = frozenset({'0', 'off', 'false', 'no', 'skip'})
_STRICT_VALUES = frozenset({'1', 'strict', 'on', 'true', 'yes'})
_MAX_DETAIL = 20


@dataclass(frozen=True)
class IntegrityReport:
    """一次校验的结果；``ok`` 只在真的比对过且完全一致时为 True。"""

    checked: int = 0
    missing: tuple[str, ...] = ()
    modified: tuple[str, ...] = ()
    unknown: tuple[str, ...] = ()
    skipped: str = ''

    @property
    def ok(self) -> bool:
        """没有发现不一致即为 ok；跳过校验（skipped）不算失败。"""
        return not self.missing and not self.modified and not self.unknown

    @property
    def tampered(self) -> tuple[str, ...]:
        """确定被动的文件：缺失或内容不符。多出来的文件另计。"""
        return self.missing + self.modified


def framework_root() -> Path:
    return Path(__file__).resolve().parent.parent


def manifest_path(root: Path | None = None) -> Path:
    return (root or framework_root()) / MANIFEST_NAME


def _iter_sources(root: Path):
    for path in sorted(root.rglob('*.py')):
        if '__pycache__' in path.parts:
            continue
        yield path


def _digest(path: Path) -> str:
    """文件 sha256，CRLF 归一为 LF 后再算。

    git 在 Windows 上默认 core.autocrlf=true，checkout 会把源码转成 CRLF；
    若直接按字节哈希，所有文件都会被报「已修改」，自检在 Windows 部署上
    恒报不一致。清单按 LF 口径生成，校验时同样归一。
    """
    digest = hashlib.sha256()
    with path.open('rb') as fh:
        for chunk in iter(lambda: fh.read(131072), b''):
            digest.update(chunk.replace(b'\r\n', b'\n'))
    return digest.hexdigest()


def _key(path: Path, root: Path) -> str:
    return path.relative_to(root.parent).as_posix()


def build_manifest(root: Path | None = None) -> dict[str, str]:
    """按当前磁盘内容算一份清单（构建/生成脚本用，运行期不调用）。"""
    root = Path(root) if root else framework_root()
    return {_key(path, root): _digest(path) for path in _iter_sources(root)}


def write_manifest(path: Path | None = None, root: Path | None = None) -> int:
    """生成清单文件，返回收录的文件数。只在发版前由脚本调用。"""
    root = Path(root) if root else framework_root()
    files = build_manifest(root)
    target = Path(path) if path else manifest_path(root)
    payload = {
        'algo': 'sha256',
        'scope': SCOPE,
        'files': dict(sorted(files.items())),
    }
    target.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + '\n',
        encoding='utf-8',
    )
    return len(files)


def _load_manifest(root: Path) -> dict[str, str]:
    path = manifest_path(root)
    if not path.is_file():
        raise FileNotFoundError(path)
    data = json.loads(path.read_text(encoding='utf-8'))
    files = data.get('files') if isinstance(data, dict) else None
    if not isinstance(files, dict):
        raise ValueError('清单缺少 files 字段')
    return {str(k): str(v) for k, v in files.items()}


def verify(root: Path | None = None,
           manifest: dict[str, str] | None = None) -> IntegrityReport:
    """比对磁盘与清单。清单缺失/损坏时返回 ``skipped``，不误报篡改。"""
    root = Path(root) if root else framework_root()
    if manifest is None:
        try:
            manifest = _load_manifest(root)
        except FileNotFoundError:
            return IntegrityReport(skipped='随包清单不存在')
        except (OSError, ValueError) as exc:
            return IntegrityReport(skipped=f'随包清单不可读：{exc}')

    missing: list[str] = []
    modified: list[str] = []
    for key, expect in manifest.items():
        path = root.parent / key
        if not path.is_file():
            missing.append(key)
            continue
        try:
            actual = _digest(path)
        except OSError:
            missing.append(key)
            continue
        if actual != expect:
            modified.append(key)

    on_disk = {_key(path, root) for path in _iter_sources(root)}
    unknown = sorted(on_disk - set(manifest))

    return IntegrityReport(
        checked=len(manifest),
        missing=tuple(missing),
        modified=tuple(modified),
        unknown=tuple(unknown),
    )


def _is_dev_tree(root: Path) -> bool:
    """仓库工作区（有 .git）默认不吵：源码本来就在改。"""
    return (root.parent / '.git').exists()


def report() -> IntegrityReport:
    """启动入口调用的校验：处理开关与开发态，并把结果落到日志。"""
    mode = os.environ.get(ENV_SWITCH, '').strip().lower()
    if mode in _SKIP_VALUES:
        return IntegrityReport(skipped=f'{ENV_SWITCH}={mode}')

    root = framework_root()
    strict = mode in _STRICT_VALUES
    if not strict and _is_dev_tree(root):
        return IntegrityReport(
            skipped='开发工作区（存在 .git）；强制校验请设 ZCBOT_INTEGRITY=strict')

    result = verify(root)
    if result.skipped:
        logger.debug('[self-integrity] 跳过校验：%s', result.skipped)
        return result
    if result.ok:
        logger.debug('[self-integrity] %d 个框架文件校验一致', result.checked)
        return result

    logger.warning(
        '[self-integrity] 框架源码与随包清单不一致：修改 %d / 缺失 %d / 多出 %d（共校验 %d）',
        len(result.modified), len(result.missing), len(result.unknown), result.checked)
    for label, items in (('已被修改', result.modified),
                         ('已缺失', result.missing),
                         ('清单外新增', result.unknown)):
        for key in items[:_MAX_DETAIL]:
            logger.warning('[self-integrity] %s：%s', label, key)
        if len(items) > _MAX_DETAIL:
            logger.warning('[self-integrity] %s：另有 %d 个未逐条列出',
                           label, len(items) - _MAX_DETAIL)
    return result


def format_notice(result: IntegrityReport) -> str:
    """把校验结果排成启动横幅里的一小段；一致或跳过时返回空串。"""
    if result.ok or result.skipped:
        return ''
    lines = [
        '=' * 60,
        f'[完整性] 框架源码与随包 sha256 清单不一致（校验 {result.checked} 个文件）',
    ]
    for label, items in (('已被修改', result.modified),
                         ('已缺失', result.missing),
                         ('清单外新增', result.unknown)):
        if not items:
            continue
        shown = ', '.join(items[:5])
        more = f' 等 {len(items)} 个' if len(items) > 5 else ''
        lines.append(f'  {label}: {shown}{more}')
    lines.append('  若不是你主动修改，这份安装可能被替换过；')
    lines.append(f'  确认无误后可用 {ENV_SWITCH}=off 关闭校验。')
    lines.append('=' * 60)
    return '\n'.join(lines)


__all__ = [
    'ENV_SWITCH',
    'MANIFEST_NAME',
    'IntegrityReport',
    'build_manifest',
    'format_notice',
    'framework_root',
    'manifest_path',
    'report',
    'verify',
    'write_manifest',
]
