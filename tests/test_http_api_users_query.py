"""http_api 用户列表查询必须是参数化 SQL（round 63 P2）。

limit 虽然经 coerce_int 限定 1..1000，但 f-string 拼 SQL 是错误范式：
阈值一改、校验一绕开就是注入入口。这里钉住「SQL 文本不含插值、limit 走参数」。
"""
import inspect

from core_plugins.http_api.main import ApiHandler


def test_handle_users_uses_parameterized_limit():
    source = inspect.getsource(ApiHandler._handle_users)
    assert 'LIMIT %s' in source, 'LIMIT 应使用占位符'
    assert 'LIMIT {limit}' not in source, '不得用 f-string 把 limit 拼进 SQL'
    assert '(limit,)' in source, 'limit 应作为查询参数传入'
