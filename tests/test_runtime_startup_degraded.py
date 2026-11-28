"""官方插件加载降级回归测试（oc-loop round 05）。"""
import asyncio
import threading

from framework.core.runtime import FrameworkRuntimeMixin, scan_mode, scan_plugin


class _FakePluginLoader:
    def __init__(self):
        self._loaded_plugins = {}
        self._lock = threading.Lock()
        self._missing_deps = {}


class _FakeFramework:
    _load_core_plugins = FrameworkRuntimeMixin._load_core_plugins

    def __init__(self, config):
        self.config = config
        self.plugin_loader = _FakePluginLoader()
        self.startup_degraded = []
        self._ready = False
        self._ready_event = asyncio.Event()
        self._role = 'standard'

    async def wait_ready(self, timeout: float | None = None) -> bool:
        if self._ready and not self.startup_degraded:
            return True
        try:
            await asyncio.wait_for(self._ready_event.wait(), timeout)
        except asyncio.TimeoutError:
            return False
        return self._ready and not self.startup_degraded


def test_blocked_core_plugin_marks_startup_degraded_and_not_ready(tmp_path, monkeypatch):
    core_dir = tmp_path / 'core_plugins' / 'demo'
    core_dir.mkdir(parents=True)
    (core_dir / 'main.py').write_text(
        "__plugin_meta__ = {'name': 'demo'}\n"
        "def register(ctx):\n    pass\n",
        encoding='utf-8',
    )

    import framework.core.runtime as runtime_mod

    monkeypatch.setattr(runtime_mod, '_core_plugins_dir', lambda: str(tmp_path / 'core_plugins'), raising=False)
    # _load_core_plugins 内部 from framework.paths import core_plugins_dir as _core_plugins_dir
    import framework.paths as paths_mod
    monkeypatch.setattr(paths_mod, 'core_plugins_dir', lambda: str(tmp_path / 'core_plugins'))
    monkeypatch.setattr(runtime_mod, 'scan_plugin', lambda *a, **k: ['hit'])
    monkeypatch.setattr(runtime_mod, 'scan_mode', lambda *a, **k: 'block')

    fw = _FakeFramework({'core_plugins': {'demo': True}})

    async def run():
        fw._load_core_plugins()
        fw._ready = not fw.startup_degraded
        fw._ready_event.set()
        assert fw.startup_degraded
        assert await fw.wait_ready(timeout=0.1) is False

    asyncio.run(run())
