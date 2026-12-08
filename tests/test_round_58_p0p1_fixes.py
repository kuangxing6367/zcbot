"""round 58 P1 回归：依赖安装竞态 + 迁移 TOCTOU。

58 轮此前因 agent 生成的测试有 import 排序与多余 f-string 被 ruff 判红整轮回滚，
本文件是重做版本，覆盖同一组缺陷：
1. auto_install_dependencies 的检查-安装序列必须按插件串行
2. migrate 拿锁后必须重验布局/账本，不能按锁前快照继续搬文件
"""
import inspect
import threading
import time

import framework.deps as deps_mod
from framework.migration import migrator


def test_auto_install_serializes_same_plugin(monkeypatch):
    """同一插件的两次并发安装必须串行，第二次看到已装好就跳过。"""
    loader = deps_mod.PluginDepsMixin()
    calls = []

    def fake_check(plugin_name):
        # 每次都报缺失，用来确认锁确实让安装串行而非并发
        calls.append(('check', time.monotonic()))
        return {'ok': False, 'missing': ['demo-pkg'], 'installed': [],
                'conflicts': [], 'has_conflict': False}

    def fake_install(pip_exec, dep, timeout=120):
        calls.append(('install-start', time.monotonic()))
        time.sleep(0.05)
        calls.append(('install-end', time.monotonic()))
        return {'success': True, 'mirror': 'x', 'error': ''}

    monkeypatch.setattr(loader, 'check_dependencies', fake_check)
    monkeypatch.setattr(deps_mod, 'pip_install_with_mirror', fake_install)

    errors = []

    def run():
        try:
            loader.auto_install_dependencies('same-plugin')
        except Exception as exc:  # pragma: no cover - 线程异常需显式收集
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)

    assert not errors, errors
    starts = [i for i, c in enumerate(calls) if c[0] == 'install-start']
    assert len(starts) == 2, '两次安装都应发生（check 每次都报缺失）'
    # 第一次的 install-end 必须早于第二次的 install-start
    first_end = next(i for i, c in enumerate(calls) if c[0] == 'install-end')
    assert first_end < starts[1], '同一插件的安装没有被串行化'


def test_migrate_revalidates_after_lock(monkeypatch, tmp_path):
    """拿锁后若账本已变 applied，必须快速返回，不再按旧快照搬文件。"""
    home = tmp_path / 'home'
    home.mkdir()

    monkeypatch.setattr(migrator.paths, 'home_dir', lambda: str(home), raising=False)
    monkeypatch.setattr(migrator.policy, 'auto_migrate_enabled',
                        lambda config_path=None: _Decision(), raising=False)

    original_probe = migrator.detector.probe
    probe_calls = []

    def counting_probe(h=None):
        probe_calls.append(h)
        return original_probe(h)

    monkeypatch.setattr(migrator.detector, 'probe', counting_probe)

    # 锁前账本为空；锁后读到 applied —— 模拟另一进程在等待期间完成迁移
    real_read = migrator.read_ledger

    def staged_read(h):
        if len(probe_calls) >= 2:
            return {'status': 'applied', 'version': 'x'}, 'staged'
        return real_read(h)

    monkeypatch.setattr(migrator, 'read_ledger', staged_read)

    # 制造一个待迁移项，让流程走到拿锁之后
    (home / 'config.yaml').write_text('framework: {}\n', encoding='utf-8')

    result = migrator.migrate(home=str(home), dry_run=False)

    assert len(probe_calls) >= 2, '拿锁后没有重新探测布局'
    assert result['status'] in ('already-migrated', 'layout-changed'), result
    assert not (home / 'data' / 'config.yaml').exists(), '不该按旧快照搬文件'


class _Decision:
    enabled = True

    def as_dict(self):
        return {'enabled': True}
