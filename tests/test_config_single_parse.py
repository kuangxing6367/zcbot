"""配置单解析回归：启动入口解析一次后，下游复用同一份配置。"""
import asyncio
import os
import sys
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import pytest

from framework.config import load_config as real_load_config
from framework.core import Framework
from framework.core import base as base_module

_PLUGIN_SWITCHES = (
    'onebot_adapter', 'webui', 'http_api', 'http_inject', 'ws_client',
    'qq_official', 'telegram', 'discord', 'session', 'scheduler',
    'image_renderer',
)


def _write_config(tmp_path, level='ERROR'):
    cfg_path = tmp_path / 'config.yaml'
    db = (tmp_path / 'single_parse.db').as_posix()
    switches = ''.join(f'  {name}: false\n' for name in _PLUGIN_SWITCHES)
    cfg_path.write_text(
        f"database:\n  type: sqlite\n  path: {db}\n"
        f"log:\n  level: {level}\n"
        f"core_plugins:\n{switches}",
        encoding='utf-8',
    )
    return str(cfg_path)


def _close(fw):
    executor = getattr(fw, '_db_executor', None)
    if executor is not None:
        executor.shutdown(wait=False)


@pytest.fixture
def counted_load(monkeypatch, tmp_path):
    """把入口与 Framework 内部的 load_config 都换成同一个计数入口。"""
    monkeypatch.setenv('ZCBOT_HOME', str(tmp_path))
    calls = []

    def counted(path=None):
        calls.append(path)
        return real_load_config(path)

    monkeypatch.setattr('framework.config.load_config', counted)
    monkeypatch.setattr(base_module, 'load_config', counted)
    return calls, counted


def test_framework_reuses_parsed_config_without_second_load(counted_load, tmp_path):
    calls, counted = counted_load
    cfg_path = _write_config(tmp_path, 'ERROR')

    cfg = counted(cfg_path)  # 入口处的唯一一次解析
    assert cfg['log']['level'] == 'ERROR'
    fw = Framework(cfg_path, config=cfg)
    try:
        assert calls == [cfg_path]
        assert fw.config is cfg
        assert fw.config['log']['level'] == 'ERROR'
    finally:
        _close(fw)


def test_framework_path_only_still_loads_once(counted_load, tmp_path):
    calls, _counted = counted_load
    cfg_path = _write_config(tmp_path, 'INFO')

    fw = Framework(cfg_path)  # 旧调用方式：只传路径仍然可用
    try:
        assert calls == [cfg_path]
        assert fw.config['log']['level'] == 'INFO'
        assert fw.config['_config_path'] == os.path.abspath(cfg_path)
    finally:
        _close(fw)


def test_passed_config_survives_file_rewrite_between_loads(counted_load, tmp_path):
    calls, counted = counted_load
    cfg_path = _write_config(tmp_path, 'ERROR')
    cfg = counted(cfg_path)

    _write_config(tmp_path, 'DEBUG')  # 两次调用之间改写同一个配置文件
    fw = Framework(cfg_path, config=cfg)
    try:
        assert calls == [cfg_path]
        assert fw.config is cfg
        assert fw.config['log']['level'] == 'ERROR'  # 仍是入口拿到的那份
    finally:
        _close(fw)


def test_startup_banner_reuses_parsed_config(counted_load, tmp_path):
    from framework.bootstrap.app import _emit_startup_environment

    calls, _counted = counted_load
    cfg = {'framework': {'startup_info': False, 'security': {'warn_if_root': False}}}

    _emit_startup_environment(str(tmp_path / 'config.yaml'), config=cfg)

    assert calls == []


def test_async_main_passes_parsed_config_downstream(monkeypatch):
    from framework.bootstrap import app as app_module

    cfg = {
        'log': {'level': 'ERROR'},
        'startup': {'wait_ready': False},
        'framework': {'loop_watchdog': {'enabled': False}},
    }
    captured = {}

    class FakeFramework:
        def __init__(self, config_path=None, config=None):
            captured['config'] = config
            self.config = config or {}

        async def start(self, wait_ready=True):
            captured['wait_ready'] = wait_ready

        async def stop(self):
            captured['stopped'] = True

    class DoneEvent:
        def set(self):
            pass

        async def wait(self):
            return None

    monkeypatch.setattr('framework.core.Framework', FakeFramework)
    monkeypatch.setattr(app_module, '_emit_startup_environment',
                        lambda path, config=None: captured.setdefault('banner', config))
    monkeypatch.setattr(app_module, 'acquire_instance_lock', lambda root: 1)
    monkeypatch.setattr(app_module, 'cleanup_instance_lock', lambda: None)
    monkeypatch.setattr(app_module.atexit, 'register', lambda *args, **kwargs: None)
    monkeypatch.setattr('framework.config._best_effort_crash_config',
                        lambda path, root: cfg)
    monkeypatch.setattr('framework.crash_guard.should_abort_boot',
                        lambda crash_cfg, root: False)
    monkeypatch.setattr(app_module.os.path, 'isfile', lambda path: False)
    monkeypatch.setattr('framework.crash_guard.clear_crash_markers',
                        lambda crash_cfg, root: None)
    monkeypatch.setattr(app_module.asyncio, 'Event', DoneEvent)
    monkeypatch.setattr(app_module.sys, 'argv', ['startup.py'])

    asyncio.run(app_module.amain(config=cfg))

    assert captured['config'] is cfg
    assert captured['banner'] is cfg
    assert captured['wait_ready'] is False
    assert captured['stopped'] is True


def test_optional_driver_uses_parsed_config_without_reading_file(monkeypatch):
    from framework.bootstrap import deps_check

    def no_read(*args, **kwargs):
        raise AssertionError('已传入配置时不应再读配置文件')

    monkeypatch.setattr('yaml.safe_load', no_read)
    monkeypatch.setattr('importlib.util.find_spec', lambda name: object())

    deps_check.ensure_optional_driver('ignored.yaml',
                                      config={'database': {'type': 'mysql'}})


def test_core_runtime_build_and_host_spawn_use_parsed_config(monkeypatch):
    import framework.core as core_pkg
    import framework.ipc.ipc_server as ipc_server_module
    import framework.ipc.remote_tx as remote_tx_module
    from framework.ipc import core_runtime as cr_module

    cfg = {'dual_process': {'enabled': True}}
    captured = {}

    class FakeFramework:
        def __init__(self, config_path=None, role=None, ipc_client=None, config=None):
            captured['config'] = config
            self.config = config or {}
            self.db = object()

    class FakeServer:
        def __init__(self, token):
            self.address = ('127.0.0.1', 12345)

        def register(self, *args, **kwargs):
            pass

    class FakeProcess:
        pid = 4242

        def __init__(self, **kwargs):
            captured['process'] = kwargs

        def start(self):
            pass

    class FakeCtx:
        def Process(self, **kwargs):
            return FakeProcess(**kwargs)

    monkeypatch.setattr(core_pkg, 'Framework', FakeFramework)
    monkeypatch.setattr(ipc_server_module, 'IpcServer', FakeServer)
    monkeypatch.setattr(remote_tx_module, 'RemoteTxManager', lambda db: object())
    monkeypatch.setattr(cr_module, 'register_core_handlers', lambda *a, **k: None)
    monkeypatch.setattr(cr_module, 'register_remote_route_handler', lambda *a, **k: None)
    monkeypatch.setattr(cr_module, 'register_host_log_relay', lambda *a, **k: None)
    monkeypatch.setattr(cr_module, 'register_tx_handlers', lambda *a, **k: None)
    monkeypatch.setattr(cr_module, 'bind_ipc_dispatch', lambda *a, **k: None)
    monkeypatch.setattr(cr_module.multiprocessing, 'get_context', lambda name: FakeCtx())

    rt = cr_module.CoreRuntime('cfg.yaml', config=cfg)
    rt._build()
    rt._spawn_host()

    assert captured['config'] is cfg
    assert captured['process']['args'][-1] is cfg
    assert isinstance(rt.config, dict) and rt.config is cfg
