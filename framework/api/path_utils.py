"""API 路径规范化：让 /api/v1/* 别名与原 /api/* 共用同一套策略判定。"""
_API_V1_PREFIX = '/api/v1'


def canonical_api_path(path: str) -> str:
    """把 /api/v1/xxx 归一为 /api/xxx，其余路径原样返回。

    _mount_api_v1_aliases() 用同一个 view_func 注册两条路由，但限速分档、
    人机验证免检、软封禁自救与会话闸门都按 request.path 判断。若判定前不做
    归一，客户端改用 /api/v1/* 就会绕过这些守卫（444 / 限速放宽 / 闸门失效）。
    """
    if not path:
        return path
    if path == _API_V1_PREFIX:
        return '/api'
    if path.startswith(_API_V1_PREFIX + '/'):
        return '/api' + path[len(_API_V1_PREFIX):]
    return path
