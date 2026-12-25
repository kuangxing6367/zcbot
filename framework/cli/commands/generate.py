"""``zb generate`` —— 生成启动脚本（统一指向唯一入口 startup.py）。"""
import os

from ..utils import PROG

LAUNCHER = '''# -*- coding: utf-8 -*-
"""启动脚本（由 `{prog} generate` 生成）；启动逻辑统一在已安装包的 startup.py。"""
import os
import sys

# 本脚本默认名为 startup.py，与已安装的 startup 模块同名。直接
# `from startup import main` 时 sys.path[0] 会命中本文件，造成循环导入
# （ImportError: cannot import name 'main' from partially initialized module 'startup'）。
# 先从 sys.path 移除自身目录，再经 framework 包定位真实代码根（startup.py 与之同级）。
_self_dir = os.path.dirname(os.path.abspath(__file__))
sys.path = [p for p in sys.path if os.path.abspath(p or ".") != _self_dir]

import framework

_code_root = os.path.dirname(os.path.dirname(os.path.abspath(framework.__file__)))
if _code_root not in sys.path:
    sys.path.insert(0, _code_root)

from startup import main

if __name__ == "__main__":
    main()
'''


def do_generate(args, working_dir):
    file_path = os.path.join(working_dir, args.file)
    if os.path.exists(file_path):
        print(f"错误：文件已存在: {file_path}（不覆盖）")
        return 1
    with open(file_path, "w", encoding="utf-8") as f:
        f.write(LAUNCHER.format(prog=PROG))
    print(f"已生成启动脚本: {file_path}")
    print(f"运行：python {args.file}")
    return 0
