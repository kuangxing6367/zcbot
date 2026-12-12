"""``zb plugin check`` 的进程级测试。

直接 subprocess 调 ``python -m framework.cli plugin check ...``，验证三种退出码、
``--json`` 的机器可读性、``--strict``、``--help`` 与非法参数的人话报错。
"""
import json
import os
import subprocess
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

NORMAL_PLUGIN = """
from framework.plugin import command


@command('/x')
def x(event, match):
    return 1
"""


def _run(*args):
    env = dict(os.environ)
    env['PYTHONIOENCODING'] = 'utf-8'
    return subprocess.run(
        [sys.executable, '-m', 'framework.cli', *list(args)],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        encoding='utf-8',
    )


def _plugin(tmp_path, source, name='demo'):
    d = tmp_path / name
    d.mkdir()
    (d / 'main.py').write_text(source, encoding='utf-8')
    return str(d)


def test_valid_plugin_exits_zero_with_human_summary(tmp_path):
    d = _plugin(tmp_path, NORMAL_PLUGIN, 'ok_plugin')

    proc = _run('plugin', 'check', d)

    assert proc.returncode == 0
    assert 'ok_plugin' in proc.stdout
    assert 'command: x' in proc.stdout
    assert '可用' in proc.stdout
    assert 'Traceback' not in proc.stderr


def test_error_plugin_exits_one(tmp_path):
    d = _plugin(tmp_path, "raise RuntimeError('bad')\n", 'bad_plugin')

    proc = _run('plugin', 'check', d)

    assert proc.returncode == 1
    assert 'RuntimeError' in proc.stdout
    assert 'Traceback' not in proc.stderr


def test_missing_or_non_plugin_path_exits_two(tmp_path):
    missing = str(tmp_path / 'no_such_dir')
    proc = _run('plugin', 'check', missing)
    assert proc.returncode == 2
    assert '不是插件目录' in proc.stdout
    assert 'Traceback' not in proc.stderr

    plain = tmp_path / 'plain'
    plain.mkdir()
    proc2 = _run('plugin', 'check', str(plain))
    assert proc2.returncode == 2
    assert '不是插件目录' in proc2.stdout


def test_json_output_is_pure_json_with_all_fields(tmp_path):
    d = _plugin(tmp_path, NORMAL_PLUGIN, 'json_plugin')
    # 合规清单：本用例原本断言 warnings 为空，补齐清单后该断言保持不变。
    with open(os.path.join(d, 'plugin.yaml'), 'w', encoding='utf-8') as f:
        f.write('id: "json_plugin"\nname: "JSON Plugin"\nversion: "0.1.0"\n'
                'description: "d"\nauthor: "tester"\n')

    proc = _run('plugin', 'check', d, '--json')

    assert proc.returncode == 0
    data = json.loads(proc.stdout)
    assert set(data) == {'ok', 'name', 'path', 'handlers', 'errors',
                         'warnings', 'schema_violations', 'sandbox_limited'}
    assert data['schema_violations'] == []
    assert data['sandbox_limited'] is False
    assert data['ok'] is True
    assert data['name'] == 'json_plugin'
    assert data['path'] == os.path.abspath(d)
    assert data['handlers']['command'] == ['x']
    assert data['errors'] == []
    assert data['warnings'] == []


def test_json_error_result_is_also_parseable(tmp_path):
    d = _plugin(tmp_path, "raise RuntimeError('bad')\n", 'json_bad')

    proc = _run('plugin', 'check', d, '--json')

    assert proc.returncode == 1
    data = json.loads(proc.stdout)
    assert data['ok'] is False
    assert data['errors']


def test_strict_makes_warnings_fail(tmp_path):
    d = _plugin(tmp_path, """
from framework.database.db import Database

Database({'type': 'sqlite', 'path': ':memory:'}).close()
""", 'warn_plugin')

    normal = _run('plugin', 'check', d)
    assert normal.returncode == 0

    strict = _run('plugin', 'check', d, '--strict')
    assert strict.returncode == 1
    assert 'warnings' in strict.stdout
    assert '不可用' in strict.stdout


def test_schema_violations_are_reported_in_json(tmp_path):
    d = _plugin(tmp_path, NORMAL_PLUGIN, 'bad_manifest')
    with open(os.path.join(d, 'plugin.yaml'), 'w', encoding='utf-8') as f:
        f.write('id: "BadId"\nname: "x"\nversion: 7\n')

    proc = _run('plugin', 'check', d, '--json')

    assert proc.returncode == 1
    data = json.loads(proc.stdout)
    assert data['schema_violations']
    assert all(v in data['errors'] for v in data['schema_violations'])
    assert 'Traceback' not in proc.stderr


def test_help_renders_and_invalid_args_are_human(tmp_path):
    help_proc = _run('plugin', 'check', '--help')
    assert help_proc.returncode == 0
    assert '--strict' in help_proc.stdout
    assert '--json' in help_proc.stdout

    missing_arg = _run('plugin', 'check')
    assert missing_arg.returncode != 0
    assert 'Traceback' not in (missing_arg.stdout + missing_arg.stderr)
    assert 'check' in (missing_arg.stdout + missing_arg.stderr)
