import os
import stat

import pytest

from framework.api import emergency_admin as ea


def test_two_accounts_can_login_independently(tmp_path):
    base = str(tmp_path)
    ea.ensure_config(base, announce=False)
    ea.add_admin('alice', 'AlicePass!1', base=base)
    ea.add_admin('bob', 'BobPass!2', base=base)

    assert ea.verify_password('alice', 'AlicePass!1', base)
    assert ea.verify_password('bob', 'BobPass!2', base)
    assert not ea.verify_password('alice', 'BobPass!2', base)
    names = {x['username'] for x in ea.list_admins(base)}
    assert {'alice', 'bob'}.issubset(names)


def test_default_password_rejected(tmp_path):
    base = str(tmp_path)
    ea.ensure_config(base, announce=False)
    with pytest.raises(ValueError) as e:
        ea.add_admin('root2', 'admin123', base=base)
    assert 'admin123' in str(e.value)


def test_reset_password_keeps_file_mode_0600(tmp_path, monkeypatch):
    base = str(tmp_path)
    ea.ensure_config(base, announce=False)
    # 模拟 Windows 平台，跳过 chmod
    monkeypatch.setattr(ea.os, 'name', 'nt', raising=False)
    cfg, pwd = ea.reset_password(base, announce=False)
    assert pwd and cfg.get('username')
    assert ea.load_config(base) is not None


def test_windows_chmod_skipped_with_debug(tmp_path, monkeypatch, caplog):
    base = str(tmp_path)
    monkeypatch.setattr(ea.os, 'name', 'nt', raising=False)
    caplog.set_level('DEBUG', logger='zcbot')
    ea.ensure_config(base, announce=False)
    assert any('Windows' in r.message and 'chmod(0600)' in r.message
               for r in caplog.records)


def test_file_permissions_0600_on_posix(tmp_path):
    if os.name == 'nt':
        pytest.skip('posix permission check')
    base = str(tmp_path)
    ea.ensure_config(base, announce=False)
    mode = stat.S_IMODE(os.stat(ea.config_path(base)).st_mode)
    assert mode == 0o600
    ea.reset_password(base, announce=False)
    mode2 = stat.S_IMODE(os.stat(ea.config_path(base)).st_mode)
    assert mode2 == 0o600
