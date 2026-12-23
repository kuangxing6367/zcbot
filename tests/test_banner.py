"""启动品牌横幅测试：品牌名、版本、静音开关与启动链路降级。"""
import logging

from framework import banner
from framework.bootstrap import app


def test_format_banner_contains_brand_and_version():
    text = banner.format_banner('1.28.28')
    assert banner.NAME_EN in text
    assert banner.NAME_ZH in text
    assert banner.SHORT_NAME in text
    assert 'ZCBOT' in text or '____' in text
    assert 'v1.28.28' in text
    assert 'None' not in text


def test_format_banner_reads_version_file():
    text = banner.format_banner()
    assert 'v' in text
    assert banner.NAME_EN in text


def test_print_banner_silence_switch(monkeypatch, capsys):
    monkeypatch.setenv('ZCBOT_BANNER', '0')
    banner.print_banner('1.28.28')
    assert capsys.readouterr().out == ''


def test_print_banner_outputs(monkeypatch, capsys):
    monkeypatch.delenv('ZCBOT_BANNER', raising=False)
    banner.print_banner('1.28.28')
    out = capsys.readouterr().out
    assert banner.NAME_EN in out
    assert banner.NAME_ZH in out


def test_banner_emitted_with_startup_info(tmp_path, monkeypatch, capsys):
    cfg = {
        '_config_path': str(tmp_path / 'config.yaml'),
        'framework': {'startup_info': True, 'security': {'warn_if_root': False}},
    }
    monkeypatch.setattr('framework.config.load_config', lambda path=None: cfg,
                        raising=False)
    monkeypatch.setattr('framework.environment.is_privileged', lambda: (False, ''))
    monkeypatch.delenv('ZCBOT_BANNER', raising=False)

    app._emit_startup_environment(str(tmp_path / 'config.yaml'))

    out = capsys.readouterr().out
    assert banner.NAME_EN in out
    assert banner.NAME_ZH in out
    assert '[运行环境]' in out


def test_banner_failure_does_not_skip_privilege_warning(monkeypatch, caplog):
    """品牌横幅抛异常时仍必须执行特权检查并给出安全告警。"""
    checked = []

    def boom(*args, **kwargs):
        raise RuntimeError('横幅故障')

    def fake_privileged():
        checked.append(True)
        return True, 'uid=0 (root)'

    monkeypatch.setattr(banner, 'print_banner', boom)
    monkeypatch.setattr('framework.environment.is_privileged', fake_privileged)
    cfg = {'framework': {'startup_info': True, 'security': {'warn_if_root': True}}}
    with caplog.at_level(logging.WARNING, logger='zcbot'):
        app._emit_startup_environment(config=cfg)
    assert checked
    assert '[安全警告]' in caplog.text
