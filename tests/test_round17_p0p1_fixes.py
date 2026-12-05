"""回归测试：第 17 轮审计的 4 条 P1 修复。

覆盖：
1. trigger_sync 不得让 serial=False 通知型 handler 的 False 参与短路；
2. add_plugin_task 注册失败要返回 False，_sync_tasks 回滚已插入的 tasks 行；
3. core_plugins.yaml 写盘失败与「插件不存在」返回可区分的结果，API 不误报 404；
4. config.yaml 顶层为 list/scalar 时抛 ConfigValidationError 而不是 AttributeError。
"""
import concurrent.futures
import functools
import types

import pytest

from framework.config import ConfigValidationError
from framework.hooks import HookPoints, HookRegistry
from framework.scheduler import TaskScheduler


def _hook_registry():
    framework = types.SimpleNamespace(
        loop=None,
        _db_executor=concurrent.futures.ThreadPoolExecutor(
            max_workers=2, thread_name_prefix='zcr17-test'),
    )
    return HookRegistry(framework), framework


# ---------- P1-1: trigger_sync 串行/并行分组 ----------

def test_trigger_sync_parallel_false_does_not_veto_or_skip_later_serial():
    hooks, framework = _hook_registry()
    try:
        seen = []

        def notify(event):
            seen.append('notify')
            return False          # 通知型 handler 的「本次未处理」

        def later(event):
            seen.append('later')
            return 'LATE'

        hooks.register(HookPoints.EVENT_BEFORE_DISPATCH, 'p:notify', notify,
                       priority=10, serial=False)
        hooks.register(HookPoints.EVENT_BEFORE_DISPATCH, 'p:later', later,
                       priority=20, serial=True)

        results = hooks.trigger_sync(HookPoints.EVENT_BEFORE_DISPATCH, {'id': 1})

        assert seen == ['notify', 'later'], seen
        assert False not in results, results
        assert 'LATE' in results, results
    finally:
        framework._db_executor.shutdown(wait=True)


def test_trigger_sync_serial_guard_false_still_short_circuits():
    hooks, framework = _hook_registry()
    try:
        seen = []

        def guard(event):
            seen.append('guard')
            return False

        def later(event):
            seen.append('later')

        hooks.register(HookPoints.EVENT_BEFORE_DISPATCH, 'g:guard', guard,
                       priority=10, serial=True)
        hooks.register(HookPoints.EVENT_BEFORE_DISPATCH, 'p:later', later,
                       priority=20, serial=True)

        results = hooks.trigger_sync(HookPoints.EVENT_BEFORE_DISPATCH, {'id': 1})

        assert seen == ['guard'], seen
        assert results == [False], results
    finally:
        framework._db_executor.shutdown(wait=True)


# ---------- P1-2: 非法 cron 不落僵尸任务 ----------

class _FakeDB:
    def __init__(self):
        self.rows = {}

    def execute(self, sql, params=None):
        if 'WHERE id = %s' in sql:
            self.rows.pop(params[0], None)
        elif 'WHERE plugin_name = %s' in sql:
            for rid in list(self.rows):
                if self.rows[rid]['plugin_name'] == params[0]:
                    self.rows.pop(rid)

    def insert(self, sql, params):
        rid = max(self.rows, default=0) + 1
        self.rows[rid] = {'id': rid, 'plugin_name': params[0],
                          'cron_expression': params[1], 'handler': params[2]}
        return rid


def _scheduler_with_module():
    module = types.ModuleType('r17_plugin')
    module.job = lambda: None
    framework = types.SimpleNamespace(
        config={},
        plugin_loader=types.SimpleNamespace(get_plugin_module=lambda name: module),
        loop=None,
        scheduler=None,
    )
    scheduler = TaskScheduler(framework)
    framework.scheduler = scheduler
    return scheduler, framework


def test_invalid_cron_returns_false_and_leaves_no_db_row_or_record():
    from framework.loader.base import PluginLoader

    scheduler, framework = _scheduler_with_module()
    db = _FakeDB()
    loader = types.SimpleNamespace(db=db, framework=framework)
    bad = {'plugin_name': 'p', 'cron_expression': '61 * * * *',
           'handler_name': 'job', 'description': 'bad cron'}

    assert scheduler.add_plugin_task(dict(bad)) is False
    PluginLoader._sync_tasks(loader, 'p', [dict(bad)])

    assert db.rows == {}, '非法 cron 不应在 tasks 表留下永不执行的行'
    assert scheduler.get_jobs() == []
    assert scheduler._task_records == {}, '非法 cron 不应残留执行记录'

    good = dict(bad, cron_expression='0 9 * * *')
    PluginLoader._sync_tasks(loader, 'p', [dict(good)])

    assert len(db.rows) == 1, db.rows
    assert next(iter(db.rows.values()))['cron_expression'] == '0 9 * * *'
    assert 'p:job' in scheduler._plugin_tasks
    assert scheduler._task_records, '合法 cron 仍要正常注册'


# ---------- P1-3: 写盘失败 ≠ 插件不存在 ----------

def test_set_core_plugin_enabled_write_failure_is_distinguishable(monkeypatch, tmp_path):
    import framework.cli.utils as cli_utils
    import framework.config as fc

    yaml_path = tmp_path / 'core_plugins.yaml'
    yaml_path.write_text('core_plugins:\n  echo:\n    enabled: false\n', encoding='utf-8')
    monkeypatch.setattr(fc, 'CORE_PLUGINS_YAML', str(yaml_path))
    monkeypatch.setattr(fc, '_scan_core_plugins', lambda: {'echo'})
    monkeypatch.setattr(cli_utils, 'set_core_plugin_enabled',
                        lambda *a, **kw: (False, 'PermissionError'))

    result = fc.set_core_plugin_enabled('echo', True)

    assert result != (False, False), result
    assert result[0] is False
    assert 'PermissionError' in str(result[1])


def test_toggle_api_reports_write_failure_as_500_not_404(monkeypatch, tmp_path):
    pytest.importorskip('flask')
    from flask import Flask, request

    import framework.api.config as cfg_api
    import framework.cli.utils as cli_utils
    import framework.config as fc

    yaml_path = tmp_path / 'core_plugins.yaml'
    yaml_path.write_text('core_plugins:\n  echo:\n    enabled: false\n', encoding='utf-8')
    monkeypatch.setattr(fc, 'CORE_PLUGINS_YAML', str(yaml_path))
    monkeypatch.setattr(fc, '_scan_core_plugins', lambda: {'echo'})
    monkeypatch.setattr(cli_utils, 'set_core_plugin_enabled',
                        lambda *a, **kw: (False, 'PermissionError'))

    def _auth(fn):
        @functools.wraps(fn)
        def view(*a, **kw):
            request.admin = {'id': 1, 'username': 't', 'role': 'super'}
            return fn(*a, **kw)
        return view

    class Ctx:
        app = Flask(__name__)
        framework = types.SimpleNamespace(
            config={'core_plugins': {'echo': {'enabled': False}}})
        db = None
        require_auth = staticmethod(_auth)
        require_super = staticmethod(_auth)
        audit_log = staticmethod(lambda *a, **kw: None)
        def _yaml_config_path(self):
            return str(tmp_path / 'config.yaml')
        def _read_yaml_section(self, s):
            return {}
        def _update_yaml_section(self, s, v):
            return True

    cfg_api.register(Ctx())
    response = Ctx.app.test_client().put(
        '/api/config/core-plugins', json={'name': 'echo', 'enabled': True})

    assert response.status_code == 500, response.get_json()
    assert 'PermissionError' in response.get_json()['msg']


# ---------- P1-4: 配置根节点类型 ----------

def test_load_config_rejects_list_root_with_config_validation_error(tmp_path):
    import framework.config as fc

    config_path = tmp_path / 'config.yaml'
    config_path.write_text('- foo\n- bar\n', encoding='utf-8')

    with pytest.raises(ConfigValidationError) as exc:
        fc.load_config(str(config_path))
    assert '配置根节点' in str(exc.value)

    issues = fc.validate_config(['foo'])
    assert issues and getattr(issues[0], 'level', None) == 'error'
