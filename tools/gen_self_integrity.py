"""生成 framework/integrity.json：随包分发的框架源码 sha256 清单。

用法：``python tools/gen_self_integrity.py``
发版前跑一次；清单随 wheel 分发，运行期只读，不会回写安装目录。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from framework.security.self_integrity import manifest_path, write_manifest

if __name__ == '__main__':
    count = write_manifest()
    print(f'已写入 {count} 个文件哈希 → {manifest_path()}')
