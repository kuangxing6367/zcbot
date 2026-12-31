"""运行目录残留空壳旧目录（plugins / logs / plugins_dat）清理回归。"""
import os

from framework.paths import LEGACY_STATE_DIR_NAMES, cleanup_empty_legacy_dirs


def test_removes_empty_legacy_dirs(tmp_path):
    for name in LEGACY_STATE_DIR_NAMES:
        (tmp_path / name).mkdir()
    removed = cleanup_empty_legacy_dirs(str(tmp_path))
    assert {os.path.basename(p) for p in removed} == set(LEGACY_STATE_DIR_NAMES)
    for name in LEGACY_STATE_DIR_NAMES:
        assert not (tmp_path / name).exists()


def test_keeps_non_empty_and_unrelated_dirs(tmp_path):
    (tmp_path / 'plugins').mkdir()
    (tmp_path / 'plugins' / 'main.py').write_text('x', encoding='ascii')
    (tmp_path / 'logs').mkdir()
    (tmp_path / 'logs' / 'a.log').write_text('x', encoding='ascii')
    (tmp_path / 'custom').mkdir()
    (tmp_path / 'data' / 'plugins').mkdir(parents=True)
    (tmp_path / 'data' / 'logs').mkdir(parents=True)

    removed = cleanup_empty_legacy_dirs(str(tmp_path))

    assert removed == []
    assert (tmp_path / 'plugins' / 'main.py').is_file()
    assert (tmp_path / 'logs' / 'a.log').is_file()
    assert (tmp_path / 'custom').is_dir()
    assert (tmp_path / 'data' / 'plugins').is_dir()
    assert (tmp_path / 'data' / 'logs').is_dir()


def test_does_not_follow_symlinks(tmp_path):
    target = tmp_path / 'elsewhere'
    target.mkdir()
    link = tmp_path / 'plugins'
    try:
        os.symlink(target, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        import pytest
        pytest.skip('platform does not support directory symlinks')

    removed = cleanup_empty_legacy_dirs(str(tmp_path))

    assert removed == []
    assert link.exists() and target.exists()


def test_core_legacy_data_migration_cleans_empty_shells(tmp_path, monkeypatch):
    monkeypatch.setenv('ZCBOT_HOME', str(tmp_path))
    (tmp_path / 'logs').mkdir()
    (tmp_path / 'plugins_dat').mkdir()
    (tmp_path / 'plugins').mkdir()
    (tmp_path / 'data' / 'logs').mkdir(parents=True)
    (tmp_path / 'data' / 'plugins_dat').mkdir(parents=True)

    from framework.core.base import Framework
    app = object.__new__(Framework)
    app._migrate_legacy_data_dirs()

    assert not (tmp_path / 'logs').exists()
    assert not (tmp_path / 'plugins_dat').exists()
    assert not (tmp_path / 'plugins').exists()
    assert (tmp_path / 'data' / 'logs').is_dir()
    assert (tmp_path / 'data' / 'plugins_dat').is_dir()
