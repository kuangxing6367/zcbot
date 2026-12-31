"""支持 `python -m framework` / `python -m zcbot`（等价于 `python -m zb`）。

`python -m zcbot` 走 `zcbot.__main__` → 别名到 `framework.__main__`，
runpy 需要从 loader 拿 code object，这条路径以前直接 AttributeError。
"""
import sys

from framework.cli import main

if __name__ == '__main__':
    sys.exit(main())
