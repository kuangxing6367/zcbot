"""启动品牌横幅：Zero Creat Bot（零点创造，简称 zcbot）。

只做纯文本组装与输出，不读配置、不改状态、不写日志，任何情况下都不阻断启动。
框架的中英文命名集中在本模块，作为唯一事实来源。
"""
from __future__ import annotations

import os

NAME_EN = 'Zero Creat Bot'
NAME_ZH = '零点创造'
SHORT_NAME = 'zcbot'

# 5 行 ASCII 大字字模（FIGlet Small 风格），仅用于拼出简称 ZCBOT。
_GLYPHS = {
    'Z': ('  ____ ', ' / ___|', ' \\___ \\', '  ___) |', ' |____/'),
    'C': ('  _____ ', ' / ____|', '| |    ', '| |___ ', ' \\_____|'),
    'B': (' ____  ', '|  _ \\ ', '| |_) |', '|  _ < ', '|____/ '),
    'O': ('  ___  ', ' / _ \\ ', '| | | |', '| |_| |', ' \\___/ '),
    'T': (' _____ ', '|_   _|', '  | |  ', '  | |  ', '  |_|  '),
}

_LINE = '=' * 60
_SILENCE_VALUES = frozenset({'0', 'false', 'no', 'off'})


def _read_version() -> str:
    try:
        from framework.paths import version_path

        with open(version_path(), encoding='utf-8') as f:
            return f.read().strip()
    except Exception:
        return ''


def _big_text(word: str) -> str:
    return '\n'.join(
        ''.join(_GLYPHS[ch][row] for ch in word)
        for row in range(5)
    )


def format_banner(version: str | None = None) -> str:
    """返回启动横幅文本；version 缺省时从 VERSION 读取，读不到就省略版本行。"""
    if version is None:
        version = _read_version()
    lines = [_LINE, _big_text('ZCBOT'), '']
    lines.append(f'  {NAME_EN} · {NAME_ZH}（简称 {SHORT_NAME}）')
    if version:
        lines.append(f'  v{version}')
    lines.append(_LINE)
    return '\n'.join(lines)


def print_banner(version: str | None = None) -> None:
    """打印横幅到 stdout；ZCBOT_BANNER=0 可静音（CI / 无人值守场景）。"""
    if os.environ.get('ZCBOT_BANNER', '1').strip().lower() in _SILENCE_VALUES:
        return
    print(format_banner(version), flush=True)
