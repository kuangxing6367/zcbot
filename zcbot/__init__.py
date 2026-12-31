"""``zcbot`` 是 ``framework`` 的兼容别名。

``import zcbot`` 返回的就是 ``framework`` 模块对象本身；``zcbot.*`` 子模块
（包括嵌套子模块）会被解析到对应的 ``framework.*``，不产生第二份模块实例。
原有 ``framework.*`` 导入路径完全保留。
"""
import importlib.abc
import importlib.util
import os
import sys

import framework as _framework

# import zcbot 等价于 import framework（同一个模块对象）
sys.modules[__name__] = _framework

if not getattr(_framework, '__zcbot_alias_installed__', False):
    class _ZcbotAliasLoader(importlib.abc.Loader):
        def create_module(self, spec):
            target = 'framework' + spec.name[len('zcbot'):]
            module = importlib.import_module(target)
            sys.modules[spec.name] = module
            return module

        def exec_module(self, module):
            return None

        def get_code(self, fullname):
            # runpy（python -m zcbot）会先向 loader 要 code object；
            # 没有这个方法就直接 AttributeError，不在导入路径上。
            target = 'framework' + fullname[len('zcbot'):]
            spec = importlib.util.find_spec(target)
            loader = getattr(spec, 'loader', None) if spec is not None else None
            if loader is None or not hasattr(loader, 'get_code'):
                raise ImportError(f'No module named {fullname!r}')
            return loader.get_code(target)

    class _ZcbotAliasFinder(importlib.abc.MetaPathFinder):
        def find_spec(self, fullname, path=None, target=None):
            if fullname == 'zcbot' or not fullname.startswith('zcbot.'):
                return None
            return importlib.util.spec_from_loader(
                fullname, _ZcbotAliasLoader(), is_package=False)

    sys.meta_path.insert(0, _ZcbotAliasFinder())
    _framework.__zcbot_alias_installed__ = True


# 首次导入时的控制台彩蛋：只写 stdout，不写日志、不写文件。
# 用 ZCBOT_EASTER_EGG=0 可静音（CI / 无人值守场景）。
if not getattr(_framework, '__zcbot_greeting_shown__', False):
    _framework.__zcbot_greeting_shown__ = True
    if os.environ.get('ZCBOT_EASTER_EGG', '1').strip().lower() not in (
            '0', 'false', 'no', 'off'):
        print(
            '\n'
            '        .--.\n'
            "       ( o.o )  import zcbot ?\n"
            '        > ^ <   import 我干吗，有病吗？\n'
            '\n'
            '    你导进来的其实是 framework 本体（同一个模块对象）。\n'
            '    这里没有 SDK：写插件用 framework.plugin，跑框架敲 zb。\n'
            '    懵了就 `zb --help` 或翻 README，别再 import 我了（笑）。\n',
            flush=True,
        )
