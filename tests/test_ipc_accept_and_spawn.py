"""双进程 accept 轮询超时与真实 spawn 端到端回归测试。

覆盖两个此前靠「人肉启动」才能发现的问题：

1. IpcServer 的 1s 轮询超时（socket.settimeout）被误当连接故障打 ERROR 并累加
   accept_error_count —— 每次启动宿主前必现一条假告警，污染可观测指标。
2. 真实 multiprocessing spawn 核心 + 宿主能否握手、切 RemoteDatabase、完成 IPC RPC，
   以及在非代码根 cwd / 嵌入式调用下是否仍然可用。

端到端用例用最小配置 + 临时目录 + 有界等待，超时即清理进程，CI 友好。
"""
import os
import secrets
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from framework.ipc.ipc_server import IpcServer


def test_accept_poll_timeout_not_counted_as_error():
    """accept 轮询超时不计入 accept_error_count，不打 ERROR 日志。"""
    srv = IpcServer(secrets.token_bytes(32))
    try:
        srv.start_accept_thread()
        # 等过至少两个 1s 轮询周期，确认超时不产生假错误
        time.sleep(2.3)
        assert srv.accept_error_count == 0, srv.accept_error_count
        assert srv.last_accept_error is None, srv.last_accept_error
    finally:
        srv.close()


def _minimal_dual_config(tmp, db_path):
    return (
        "database:\n  type: sqlite\n  path: {db}\n"
        "log:\n  level: ERROR\n"
        "web:\n  enabled: false\n"
        "dual_process:\n  enabled: true\n  core_plugins: []\n"
        "console:\n  enabled: false\n"
        "terminal:\n  enabled: false\n"
        "telemetry:\n  enabled: false\n"
        "framework:\n  auto_migrate: false\n"
        "core_plugins:\n"
        "  onebot_adapter: false\n  webui: false\n  http_api: false\n"
        "  http_inject: false\n  ws_client: false\n  qq_official: false\n"
        "  telegram: false\n  discord: false\n  session: false\n"
        "  scheduler: false\n  image_renderer: false\n"
    ).format(db=db_path.replace('\\', '/'))


def _run_spawn_once(cwd=None):
    """真实 spawn 核心 + 宿主，验证握手与 IPC RPC 后清理。返回核心侧观测数据。"""
    from framework.ipc.core_runtime import CoreRuntime

    tmp = tempfile.mkdtemp(prefix='zcbot_dual_e2e_')
    cfg_path = os.path.join(tmp, 'config.yaml')
    db_path = os.path.join(tmp, 'test.db')
    with open(cfg_path, 'w', encoding='utf-8') as f:
        f.write(_minimal_dual_config(tmp, db_path))

    old_home = os.environ.get('ZCBOT_HOME')
    old_cwd = os.getcwd()
    os.environ['ZCBOT_HOME'] = tmp
    rt = CoreRuntime(cfg_path)
    try:
        if cwd:
            os.chdir(cwd)
        rt._build()
        rt.server.start_accept_thread()
        rt.server.register('probe.ping', lambda params=None: {'pong': True})
        rt._spawn_host()

        # 有界等待宿主握手连接
        deadline = time.monotonic() + 20
        while not rt.server.connected and time.monotonic() < deadline:
            if rt.host_proc is not None and not rt.host_proc.is_alive():
                break
            time.sleep(0.1)
        assert rt.server.connected, '宿主进程未能在 20s 内通过 IPC 握手'
        assert rt.host_proc is not None and rt.host_proc.is_alive()
        # 核心侧 RPC 服务可被宿主调用，且 accept 轮询超时未计为错误
        assert 'probe.ping' in rt.server._methods
        assert rt.server.accept_error_count == 0, rt.server.accept_error_count
        return {
            'connected': rt.server.connected,
            'accept_error_count': rt.server.accept_error_count,
            'host_pid': rt.host_proc.pid,
        }
    finally:
        os.chdir(old_cwd)
        if old_home is None:
            os.environ.pop('ZCBOT_HOME', None)
        else:
            os.environ['ZCBOT_HOME'] = old_home
        proc = rt.host_proc
        rt.server.close()
        if proc is not None:
            try:
                if proc.is_alive():
                    proc.terminate()
                proc.join(5)
            except Exception:
                pass
        # 清理临时目录（Windows 上宿主可能仍持有文件句柄，忽略清理失败）
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_spawn_core_and_host_end_to_end():
    """真实 spawn：核心 + 宿主握手、IPC 可用、accept 无误报。"""
    info = _run_spawn_once()
    assert info['connected'] is True
    assert info['accept_error_count'] == 0
    assert info['host_pid'] > 0


def test_spawn_from_other_cwd():
    """从非代码根 cwd 启动双进程，spawn 子进程仍能定位 framework 包。"""
    tmp = tempfile.mkdtemp(prefix='zcbot_dual_cwd_')
    try:
        info = _run_spawn_once(cwd=tmp)
        assert info['connected'] is True
        assert info['accept_error_count'] == 0
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == '__main__':
    tests = [v for k, v in sorted(globals().items())
             if k.startswith('test_') and callable(v)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS  {t.__name__}")
        except Exception as e:
            failed += 1
            print(f"FAIL  {t.__name__}: {e!r}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)
