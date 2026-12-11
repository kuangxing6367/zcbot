"""框架源码完整性校验：检出改动/缺失/新增，且不误伤正常安装。"""
import pytest

from framework.security import self_integrity as si


def _make_tree(tmp_path):
    root = tmp_path / 'framework'
    (root / 'pkg').mkdir(parents=True)
    (root / '__init__.py').write_text('x = 1\n', encoding='utf-8')
    (root / 'pkg' / 'mod.py').write_text('y = 2\n', encoding='utf-8')
    return root


def test_build_and_verify_clean(tmp_path):
    root = _make_tree(tmp_path)
    manifest = si.build_manifest(root)
    assert set(manifest) == {'framework/__init__.py', 'framework/pkg/mod.py'}
    report = si.verify(root, manifest)
    assert report.ok and report.checked == 2


def test_detects_modified_missing_and_unknown(tmp_path):
    root = _make_tree(tmp_path)
    manifest = si.build_manifest(root)

    (root / '__init__.py').write_text('x = 666\n', encoding='utf-8')
    (root / 'pkg' / 'mod.py').unlink()
    (root / 'pkg' / 'backdoor.py').write_text('import os\n', encoding='utf-8')

    report = si.verify(root, manifest)
    assert not report.ok
    assert report.modified == ('framework/__init__.py',)
    assert report.missing == ('framework/pkg/mod.py',)
    assert report.unknown == ('framework/pkg/backdoor.py',)


def test_pycache_is_ignored(tmp_path):
    root = _make_tree(tmp_path)
    cache = root / '__pycache__'
    cache.mkdir()
    (cache / 'mod.cpython-312.pyc').write_bytes(b'\x00')
    manifest = si.build_manifest(root)
    assert all('__pycache__' not in key for key in manifest)
    assert si.verify(root, manifest).ok


def test_missing_manifest_is_skipped_not_failed(tmp_path):
    root = _make_tree(tmp_path)
    report = si.verify(root)
    assert report.skipped and report.ok


def test_corrupt_manifest_is_skipped(tmp_path):
    root = _make_tree(tmp_path)
    (root / si.MANIFEST_NAME).write_text('{not json', encoding='utf-8')
    report = si.verify(root)
    assert report.skipped and report.ok


def test_write_manifest_roundtrip(tmp_path):
    root = _make_tree(tmp_path)
    assert si.write_manifest(root=root) == 2
    assert si.manifest_path(root).is_file()
    assert si.verify(root).ok


def test_dev_tree_skips_by_default(monkeypatch):
    monkeypatch.delenv(si.ENV_SWITCH, raising=False)
    report = si.report()
    assert report.skipped


def test_env_off_skips(monkeypatch):
    monkeypatch.setenv(si.ENV_SWITCH, 'off')
    report = si.report()
    assert report.skipped and si.ENV_SWITCH in report.skipped


def test_repo_manifest_matches_sources():
    """仓库里提交的清单必须和当前源码一致；改代码后要重跑生成脚本。"""
    root = si.framework_root()
    if not si.manifest_path(root).is_file():
        pytest.skip('清单未生成')
    report = si.verify(root)
    assert report.ok, (
        f'integrity.json 已过期：修改 {len(report.modified)} / 缺失 {len(report.missing)} / '
        f'新增 {len(report.unknown)}；请运行 python tools/gen_self_integrity.py')


def test_notice_renders_only_when_mismatched():
    assert si.format_notice(si.IntegrityReport(checked=3)) == ''
    dirty = si.IntegrityReport(checked=3, modified=('framework/a.py',))
    text = si.format_notice(dirty)
    assert 'framework/a.py' in text
    assert si.ENV_SWITCH in text
