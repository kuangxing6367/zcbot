"""测试公共约定：首次初始化统一预设非默认管理员密码，避免随机密码干扰断言。"""
import os

import pytest


@pytest.fixture(scope='session', autouse=True)
def _fixed_initial_admin_password():
    # session 作用域：必须早于各测试模块 module 级 env fixture 执行
    key = 'ZCBOT_INITIAL_ADMIN_PASSWORD'
    old = os.environ.get(key)
    os.environ[key] = 'TestPass9!x'
    yield
    if old is None:
        os.environ.pop(key, None)
    else:
        os.environ[key] = old
