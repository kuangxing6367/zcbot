"""启动收尾失败语义与半启动清理的回归测试。

覆盖三处故障路径：
1. 路由表预热抛异常 -> 记为启动降级，wait_ready() 不报就绪（进程不退出）。
2. 启动扩展点抛异常 -> 同上，插件故障只降级不终止框架。
3. 插件加载抛异常 -> start() 原样抛错，且已起服务经 stop() 回收、_running 复位。

沿用 tests/test_api_security.py 的 Framework 构造方式：临时目录 + SQLite +
显式 config.yaml，只构造不依赖网络；所有后台服务用 monkeypatch 置桩。
"""
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from framework.core import base as base_module
from framework.core.base import Framework
from framework.hooks import HookPoints

PLUGIN_SWITCHES = (
    'onebot_adapter', 'webui', 'http_api', 'http_inject', 'ws_client',
    'qq_official', 'telegram', 'discord', 'session', 'scheduler',
    'image_renderer',
)


@pytest.fixture
def fw(tmp_path, monkeypatch):
    monkeypatch.setenv('ZCBOT_HOME', str(tmp_path))
    cfg = tmp_path / 'config.yaml'
    db = (tmp_path / 'startup_readiness.db').as_posix()
    switches = ''.join(f'  {name}: false\n' for name in PLUGIN_SWITCHES)
    cfg.write_text(
        f"database:\n  type: sqlite\n  path: {db}\n"
        "log:\n  level: ERROR\n"
        f"core_plugins:\n{switches}",
        encoding='utf-8',
    )
    instance = Framework(config_path=str(cfg), role='standard')
    yield instance
    instance._db_executor.shutdown(wait=False)


def _stub_lifecycle(instance, monkeypatch):
    """把 start()/stop() 触及的后台服务全部置桩，不真起线程/网络/控制通道。"""
    from framework.ctx import base as ctx_base

    def noop(*args, **kwargs):
        return None

    async def noop_async(*args, **kwargs):
        return None

    monkeypatch.setattr(instance, '_warn_insecure_config', noop)
    monkeypatch.setattr(instance, 'start_console_server', noop)
    monkeypatch.setattr(instance, '_start_control_channel', noop_async)
    monkeypatch.setattr(instance, '_flush_member_sync', noop)
    monkeypatch.setattr(instance.router, 'start', noop)
    monkeypatch.setattr(instance.router, 'stop', noop_async)
    monkeypatch.setattr(instance._event_buffer, 'start_l4', noop)
    monkeypatch.setattr(instance._event_buffer, 'stop_l4', noop_async)
    monkeypatch.setattr(instance.stats_writer, 'start', noop)
    monkeypatch.setattr(instance.stats_writer, 'stop', noop_async)
    monkeypatch.setattr(instance.audit, 'start', noop)
    monkeypatch.setattr(instance.audit, 'stop', noop_async)
    monkeypatch.setattr(instance.terminal, 'start', noop)
    monkeypatch.setattr(instance.terminal, 'stop', noop)
    monkeypatch.setattr(instance.hooks, 'trigger_async', noop_async)
    monkeypatch.setattr(instance.event_bus, 'aemit', noop_async)
    monkeypatch.setattr(instance.plugin_loader, '_stop_memory_monitor', noop)
    monkeypatch.setattr(ctx_base, 'shutdown_async_executor', noop)
    monkeypatch.setattr(base_module, 'register_builtins', noop)
    instance.backup_service = None


async def test_route_rebuild_failure_marks_degraded_not_ready(fw, monkeypatch):
    """路由预热失败必须可见且 wait_ready() 返回 False，不能静默置就绪。"""
    _stub_lifecycle(fw, monkeypatch)

    def boom():
        raise RuntimeError('route-rebuild-boom')

    monkeypatch.setattr(fw.router, '_rebuild_routes', boom)

    await fw._finalize_startup([])

    assert any(
        '路由表预热失败' in reason and 'route-rebuild-boom' in reason
        for reason in fw.startup_degraded
    ), '预热失败原因未记入 startup_degraded'
    assert fw._ready is False, '降级状态仍被置为就绪'
    assert await fw.wait_ready(timeout=0.01) is False


async def test_startup_hook_failure_degrades_without_aborting_startup(
        fw, monkeypatch):
    """插件的启动扩展点抛异常只记降级并告警，不终止框架、不报就绪。"""
    _stub_lifecycle(fw, monkeypatch)

    async def boom(point, *args, **kwargs):
        assert point == HookPoints.LIFECYCLE_STARTUP
        raise RuntimeError('startup-hook-boom')

    monkeypatch.setattr(fw.hooks, 'trigger_async', boom)

    await fw._finalize_startup([])

    assert any(
        '启动扩展点异常' in reason and 'startup-hook-boom' in reason
        for reason in fw.startup_degraded
    ), '启动扩展点失败原因未记入 startup_degraded'
    assert fw._ready is False, '插件扩展失败仍被置为就绪'
    assert await fw.wait_ready(timeout=0.01) is False


async def test_finalize_startup_success_still_ready(fw, monkeypatch):
    """无故障时保持原子清理前的就绪语义，避免修复把正常启动误判为降级。"""
    _stub_lifecycle(fw, monkeypatch)

    await fw._finalize_startup([])

    assert fw.startup_degraded == []
    assert fw._ready is True
    assert await fw.wait_ready(timeout=0.01) is True


async def test_plugin_load_failure_reraises_and_stops_started_services(
        fw, monkeypatch):
    """插件加载抛异常时 start() 原样抛错，且调用 stop() 复位已起服务。"""
    _stub_lifecycle(fw, monkeypatch)

    def boom():
        raise RuntimeError('plugin-load-boom')

    monkeypatch.setattr(fw, '_load_plugins_sync', boom)

    original_stop = fw.stop
    stop_calls = []

    async def spy_stop():
        stop_calls.append(True)
        await original_stop()

    monkeypatch.setattr(fw, 'stop', spy_stop)

    with pytest.raises(RuntimeError, match='plugin-load-boom'):
        await fw.start(wait_ready=True)

    assert stop_calls == [True], '启动失败后未调用 stop() 回收已起服务'
    assert fw._running is False, '启动失败后 _running 仍为 True'
