"""版本拉取检查的离线测试：纯只读，不碰网络/不落地/不写 GitHub。"""
import asyncio
import os
import sys
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from framework.version_check import (
    VersionCheckService,
    fetch_latest,
    is_newer,
    local_version,
    parse_version_tuple,
)


class _Resp:
    def __init__(self, status, data):
        self.status_code = status
        self._data = data

    def json(self):
        return self._data


def _getter(releases, status=200):
    calls = []

    def g(url, headers=None, timeout=None):
        calls.append(url)
        return _Resp(status, releases)

    g.calls = calls
    return g


# ── 版本比较 ─────────────────────────────────────────────────
def test_parse_version_tuple_prerelease():
    assert parse_version_tuple('1.28.21') > parse_version_tuple('1.28.20')
    assert parse_version_tuple('1.28.21') > parse_version_tuple('1.28.21-alpha.1')
    assert parse_version_tuple('v1.2.0') == parse_version_tuple('1.2.0')


def test_is_newer_handles_missing():
    assert is_newer('1.28.22', '1.28.21') is True
    assert is_newer('1.28.20', '1.28.21') is False
    assert is_newer('', '1.28.21') is None
    assert is_newer('bad', '1.0') is None


def test_local_version_reads_version_file():
    v = local_version(ROOT)
    assert v and v[0].isdigit()


# ── fetch（mock session_get）────────────────────────────────────
def test_fetch_latest_picks_highest_version():
    # 远端版本刻意取一个远期号：写死当前版本会在每次打补丁后变成「无更新」而误红
    getter = _getter([
        {'tag_name': 'v1.28.20', 'name': 'old'},
        {'tag_name': 'v1.99.0', 'name': 'newest'},
        {'tag_name': 'v1.28.22', 'name': 'mid'},
    ])
    result = fetch_latest('owner/repo', session_get=getter)
    assert result['ok'] is True
    assert result['latest'] == '1.99.0'
    assert result['tag'] == 'v1.99.0'
    assert result['has_update'] is True
    assert getter.calls and 'api.github.com/repos/owner/repo/releases' in getter.calls[0]


def test_fetch_latest_release_failure_is_graceful():
    result = fetch_latest('owner/repo', session_get=_getter([], status=404))
    assert result['ok'] is False
    assert '404' in result['error']


def test_fetch_latest_no_parseable_release():
    getter = _getter([{'tag_name': 'nightly'}, {'tag_name': ''}])
    result = fetch_latest('owner/repo', session_get=getter)
    assert result['ok'] is False
    assert '无法解析' in result['error']


# ── 调度器 ────────────────────────────────────────────────────
def _svc(cfg, result):
    return VersionCheckService({'framework': {'version_check': cfg}},
                               fetcher=lambda repo: dict(result))


def test_poll_once_marks_star(capfd):
    svc = _svc({'star_on_update': True}, {
        'ok': True, 'local': '1.28.21', 'latest': '1.28.25',
        'tag': 'v1.28.25', 'has_update': True, 'name': '新版', 'error': None,
    })
    svc.poll_once()
    out = capfd.readouterr()
    assert '★' in out.out
    assert svc.update_notified is True
    assert svc.last_result['latest'] == '1.28.25'


def test_poll_once_no_star_when_disabled(capfd):
    svc = _svc({'star_on_update': False}, {
        'ok': True, 'local': '1.28.21', 'latest': '1.28.25',
        'tag': 'v1.28.25', 'has_update': True, 'name': '新版', 'error': None,
    })
    svc.poll_once()
    out = capfd.readouterr()
    assert '★' not in out.out
    assert '有新版本' in out.out


def test_announce_window_blocks_output(capfd):
    now = time.localtime()
    # 构造一个不包含当前小时的窗口
    h = now.tm_hour
    window = [(h + 2) % 24, (h + 3) % 24]
    svc = _svc({'announce_hours': window}, {
        'ok': True, 'local': '1.0', 'latest': '1.1', 'tag': 'v1.1',
        'has_update': True, 'name': 'x', 'error': None,
    })
    svc.poll_once()
    out = capfd.readouterr()
    assert out.out == ''  # 窗口外不打印，但状态仍更新
    assert svc.update_notified is True


def test_disabled_service_does_not_start():
    svc = _svc({'enabled': False}, {})
    svc.start()
    assert svc._task is None


def test_start_stop_calls_fetch(monkeypatch):
    calls = []

    def fake_fetch(repo):
        calls.append(repo)
        return {'ok': True, 'local': '1.0', 'latest': '1.0', 'tag': 'v1.0',
                'has_update': False, 'name': 'x', 'error': None}

    svc = VersionCheckService(
        {'framework': {'version_check': {'startup_delay': 0,
                                         'interval_hours': 0.5}}},
        fetcher=fake_fetch)

    async def _run():
        svc.start()
        await asyncio.sleep(0.15)
        await svc.stop()

    asyncio.run(_run())
    assert calls  # 开机即拉一次
    assert svc._task is None


def test_status_shape():
    svc = _svc({'enabled': True, 'interval_hours': 12}, {
        'ok': True, 'local': '1.0', 'latest': '1.1', 'has_update': True})
    svc.poll_once()
    st = svc.status()
    assert st['enabled'] is True
    assert st['interval_hours'] == 12
    assert st['last_check_at'] is not None
    assert st['update_notified'] is True


if __name__ == '__main__':
    raise SystemExit(pytest.main([__file__, '-q']))


def test_local_version_falls_back_to_installed_metadata(tmp_path):
    """wheel 安装态没有 root/VERSION：local_version 必须回退到已安装元数据。"""
    from framework.migration.version import current_version

    v = local_version(str(tmp_path))
    assert v == current_version().raw
    assert v and 'unknown' not in v


def test_do_run_ctrl_c_returns_130(tmp_path, monkeypatch, capsys):
    """zb run 前台模式 Ctrl-C 不该打 KeyboardInterrupt traceback。"""
    from types import SimpleNamespace

    from framework.cli.commands import run as run_mod

    (tmp_path / 'startup.py').write_text('# bot\n', encoding='utf-8')

    def fake_call(cmd, cwd=None):
        raise KeyboardInterrupt()

    monkeypatch.setattr(run_mod.subprocess, 'call', fake_call)
    args = SimpleNamespace(file=None, python_path=None, reload=False)
    rc = run_mod.do_run(args, str(tmp_path))
    assert rc == 130
    assert 'Traceback' not in capsys.readouterr().err
