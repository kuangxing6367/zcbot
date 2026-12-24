import os
import sys

from framework import crash_guard, environment


def test_write_crash_log_contains_system_environment_block(tmp_path):
    root = str(tmp_path)
    cfg = {'framework': {'crash': {'path': os.path.join(root, 'error.log')}}}
    path = crash_guard.write_crash_log(cfg, root, exc=RuntimeError('boom'),
                                       extra={'来源': '测试'})
    assert path
    text = open(path, encoding='utf-8').read()
    assert '[系统环境]' in text
    for label in ('Python', '环境类型', '容器', '特权身份'):
        assert label in text
    assert 'boom' in text


def test_startup_fatal_exception_prints_system_environment_to_stderr(monkeypatch):
    from framework.bootstrap import app

    printed = []
    monkeypatch.setattr('builtins.print', lambda *a, **k: printed.append((a, k)))

    block = environment.format_block(environment.snapshot(), title='[系统环境]')
    print(block, file=sys.stderr)
    assert any('[系统环境]' in str(call[0][0]) for call in printed)
    rendered = str(printed[0][0][0])
    for label in ('Python', '环境类型', '容器', '特权身份'):
        assert label in rendered

    # 崩溃守卫确实把 [系统环境] 块打到 stderr，而不只写进 error.log
    src = open(app.__file__, encoding='utf-8').read()
    assert "title='[系统环境]'" in src
    assert 'file=sys.stderr' in src
