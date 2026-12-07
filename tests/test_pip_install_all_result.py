"""pip_install_all 必须返回可程序化判断的安装统计。

由来：round 57 P1。函数原先隐式返回 None，调用方只能靠日志判断依赖是否装上，
日志被关掉或忽视时就是静默失败。返回值保持向后兼容：现有调用点不读它。
"""
import framework.deps.pip as pipmod


def test_pip_install_all_reports_success_and_failure(monkeypatch):
    calls = []

    def fake_install(pip_exec, dep, timeout=120):
        calls.append((pip_exec, dep, timeout))
        return {'success': dep != 'bad-pkg', 'mirror': 'x',
                'error': '' if dep != 'bad-pkg' else 'boom'}

    monkeypatch.setattr(pipmod, 'pip_install_with_mirror', fake_install)
    result = pipmod.pip_install_all('demo', ['good-pkg', 'bad-pkg'])

    assert result == {
        'success': False,
        'installed': ['good-pkg'],
        'failed': ['bad-pkg'],
    }
    assert len(calls) == 2


def test_pip_install_all_success_when_all_installed(monkeypatch):
    monkeypatch.setattr(
        pipmod, 'pip_install_with_mirror',
        lambda pip_exec, dep, timeout=120: {'success': True, 'mirror': 'x', 'error': ''},
    )
    result = pipmod.pip_install_all('demo', ['a', 'b'])
    assert result == {'success': True, 'installed': ['a', 'b'], 'failed': []}
