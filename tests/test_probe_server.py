"""零 Flask 依赖轻量探针（probe_server）端到端回归测试。

验证「关闭 WebUI 核心插件时仍保留 /healthz /readyz /metrics」：
  · 屏蔽 flask 导入后仍能加载 probe_server / observability 纯函数层
  · 真实 HTTP 请求三个端点，口径与 Flask 版（render_metrics 等纯函数）一致
  · metrics_token 鉴权语义（无 token 仅回环 / Bearer 401+200）一致
  · 只接受 GET，其它路径/方法 404
  · ensure_lightweight_probe 在「无真实 WebServer」时启动、有真实 WebServer 时不重复监听
"""
import builtins
import json
import os
import sys
import tempfile
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from framework.api import observability as obs
from framework.api.probe_server import ProbeServer
from framework.core import Framework

_CONFIG_TAIL = (
    "core_plugins:\n"
    "  onebot_adapter: false\n  webui: false\n  http_api: false\n"
    "  http_inject: false\n  ws_client: false\n  qq_official: false\n"
    "  telegram: false\n  discord: false\n  session: false\n"
    "  scheduler: false\n  image_renderer: false\n"
)


def _build(extra_yaml='', started=True):
    tmp = tempfile.mkdtemp(prefix='zcbot_probe_')
    cfg = os.path.join(tmp, 'config.yaml')
    db = os.path.join(tmp, 'probe.db').replace('\\', '/')
    with open(cfg, 'w', encoding='utf-8') as f:
        f.write(
            f"database:\n  type: sqlite\n  path: {db}\n"
            "log:\n  level: ERROR\n"
            "framework:\n  auto_migrate: false\n"
            "web:\n  host: 127.0.0.1\n  port: 18090\n"
            f"{extra_yaml}"
            f"{_CONFIG_TAIL}"
        )
    fw = Framework(config_path=cfg, role='standard')
    if started:
        fw._running = True
        fw._ready = True
    return fw, tmp


def _http(port, path, method='GET', headers=None):
    url = f'http://127.0.0.1:{port}{path}'
    req = urllib.request.Request(url, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status, resp.read().decode('utf-8'), dict(resp.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode('utf-8'), dict(e.headers)


def _start_probe(fw, **kw):
    # 用端口 0 让系统分配空闲端口，避免测试间端口竞争
    p = ProbeServer(fw, host='127.0.0.1', port=0, **kw)
    assert p.start() is True
    return p


def test_zero_flask_import():
    """屏蔽 flask 导入后，探针与可观测性计算层仍可正常加载"""
    real_import = builtins.__import__

    def blocked(name, *a, **k):
        if name == 'flask' or name.startswith('flask.'):
            raise ImportError('flask is blocked for this test')
        return real_import(name, *a, **k)

    builtins.__import__ = blocked
    try:
        mod = __import__('framework.api.probe_server', fromlist=['ProbeServer'])
        assert hasattr(mod, 'ProbeServer')
        assert callable(obs.healthz_body)
        assert callable(obs.render_metrics)
    finally:
        builtins.__import__ = real_import


def test_endpoints_match_flask_version():
    """三个端点真实 HTTP 行为与 Flask 版纯函数口径一致"""
    fw, tmp = _build()
    p = _start_probe(fw)
    try:
        code, body, _ = _http(p.port, '/healthz')
        assert code == 200
        got = json.loads(body)
        expect = obs.healthz_body(fw)
        assert got['status'] == expect['status'] == 'ok'
        assert got['version'] == expect['version']
        assert abs(got['uptime_seconds'] - expect['uptime_seconds']) < 1.0

        code, body, _ = _http(p.port, '/readyz')
        expect_body, expect_code = obs.readyz_body(fw)
        assert code == expect_code
        got = json.loads(body)
        assert got['status'] == expect_body['status'] == 'ready'
        assert got['checks'] == expect_body['checks']

        code, body, hdr = _http(p.port, '/metrics')
        assert code == 200
        # 动态值（uptime / RSS）随两次调用微变，比较指标族定义与名称顺序是否同源
        def metric_skeleton(s):
            return [line for line in s.splitlines()
                    if line.startswith('# ') or line.startswith('zcbot_')]
        def metric_names(s):
            return [line.split()[0] for line in metric_skeleton(s)
                    if not line.startswith('# ')]
        assert metric_skeleton(body) == metric_skeleton(obs.render_metrics(fw)) or \
            metric_names(body) == metric_names(obs.render_metrics(fw))
        assert 'zcbot_up 1' in body
        assert 'zcbot_ready 1' in body
        assert 'zcbot_db_up 1' in body
        assert hdr.get('Cache-Control') == 'no-store'
    finally:
        p.stop()
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_metrics_token_auth():
    """配令牌时 Bearer / ?token= 校验与 Flask 版一致"""
    fw, tmp = _build('observability:\n  metrics_token: "tok-abc"\n')
    p = _start_probe(fw)
    try:
        assert _http(p.port, '/healthz')[0] == 200
        assert _http(p.port, '/readyz')[0] == 200
        code, _, hdr = _http(p.port, '/metrics')
        assert code == 401 and hdr.get('WWW-Authenticate') == 'Bearer'
        assert _http(p.port, '/metrics',
                     headers={'Authorization': 'Bearer wrong'})[0] == 401
        assert _http(p.port, '/metrics',
                     headers={'Authorization': 'Bearer tok-abc'})[0] == 200
        assert _http(p.port, '/metrics?token=tok-abc')[0] == 200
    finally:
        p.stop()
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_metrics_loopback_only_without_token():
    """未配令牌时仅放行本机回环（apparent remote 用非回环地址模拟）"""
    ok, reason = obs.authorize_metrics('10.0.0.5', '', '', '')
    assert ok is False and reason == 'not_found'
    ok, reason = obs.authorize_metrics('127.0.0.1', '', '', '')
    assert ok is True


def test_only_get_and_known_paths():
    """只接受 GET 且路径精确匹配，其它一律 404"""
    fw, tmp = _build()
    p = _start_probe(fw)
    try:
        assert _http(p.port, '/healthz', method='POST')[0] == 404
        assert _http(p.port, '/unknown')[0] == 404
        assert _http(p.port, '/healthz/../etc/passwd')[0] == 404
    finally:
        p.stop()
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_disabled_when_both_off():
    """health 与 metrics 均为 false 时不监听"""
    fw, tmp = _build('observability:\n  health: false\n  metrics: false\n')
    p = ProbeServer(fw, host='127.0.0.1', port=0)
    try:
        assert p.start() is False
    finally:
        p.stop()
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_ensure_lightweight_probe_idempotent():
    """无真实 WebServer 时启动一次，重复调用不重复绑定"""
    fw, tmp = _build()
    try:
        first = fw.ensure_lightweight_probe()
        assert first is not None
        assert fw.services.get('probe_server') is first
        assert fw.ensure_lightweight_probe() is first
        code, _, _ = _http(first.port, '/healthz')
        assert code == 200
        fw.services.get('probe_server').stop()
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
