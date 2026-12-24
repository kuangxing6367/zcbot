from framework import environment as env


def test_env_kind_venv_conda_system(monkeypatch):
    for key in ('CONDA_PREFIX', 'PIXI_ENVIRONMENT_NAME',
                'UV_PROJECT_ENVIRONMENT', 'PYENV_VERSION'):
        monkeypatch.delenv(key, raising=False)

    # pytest 的 tmp_path 目录名源自测试函数名，可能含 conda 字样；
    # 这里用固定路径，避免路径启发式误判。
    monkeypatch.setattr(env.sys, 'prefix', '/opt/app/.venv')
    monkeypatch.setattr(env.sys, 'base_prefix', '/opt/python')
    monkeypatch.setattr(env, '_prefix', lambda: '/opt/app/.venv')
    assert env.env_kind() == 'venv'

    monkeypatch.setenv('CONDA_PREFIX', '/opt/miniconda3')
    monkeypatch.setattr(env, '_prefix', lambda: '/opt/miniconda3/envs/x')
    assert env.env_kind() == 'conda'

    monkeypatch.delenv('CONDA_PREFIX', raising=False)
    monkeypatch.setattr(env.sys, 'prefix', '/opt/python')
    monkeypatch.setattr(env.sys, 'base_prefix', '/opt/python')
    monkeypatch.setattr(env, '_prefix', lambda: '/opt/python')
    assert env.env_kind() == 'system'


def test_container_kind_docker_kubernetes(monkeypatch):
    monkeypatch.setattr(env.os.path, 'exists', lambda p: p == '/.dockerenv')
    monkeypatch.delenv('KUBERNETES_SERVICE_HOST', raising=False)
    assert env.container_kind() == 'docker'

    monkeypatch.setattr(env.os.path, 'exists', lambda p: False)
    monkeypatch.setenv('KUBERNETES_SERVICE_HOST', '10.0.0.1')
    assert env.container_kind() == 'kubernetes'


def test_is_privileged_returns_tuple_and_detects_root(monkeypatch):
    privileged, detail = env.is_privileged()
    assert isinstance(privileged, bool)
    assert isinstance(detail, str)

    monkeypatch.setattr(env.os, 'geteuid', lambda: 0, raising=False)
    privileged, detail = env.is_privileged()
    assert privileged is True
    assert 'root' in detail.lower() or 'uid=0' in detail


def test_format_block_has_required_labels_and_no_none(monkeypatch):
    monkeypatch.setattr(env, 'snapshot', lambda config=None: {
        'version': '3.13.0',
        'implementation': 'CPython',
        'executable': 'C:/py/python.exe',
        'env': 'venv',
        'env_detail': 'sys.prefix != base_prefix',
        'container': None,
        'privileged': False,
        'privileged_reason': 'uid=1000',
        'os': 'Linux',
        'kernel': '6.1',
        'machine': 'x86_64',
        'hostname': 'host',
        'pid': 123,
        'cwd': '/app',
        'config_path': '/app/config.yaml',
        'db_type': 'sqlite',
        'db_path': '/app/data/zcbot.db',
        'mem_available': 1024 * 1024 * 512,
        'mem_total': 1024 * 1024 * 1024,
        'disk_target': '/app',
        'disk_free': 1024 * 1024 * 1024 * 10,
    })
    block = env.format_block(env.snapshot())
    for label in ('Python', '环境类型', '容器', '特权身份'):
        assert label in block
    assert 'None' not in block
    assert env._UNKNOWN in block  # container None -> 未检测到
