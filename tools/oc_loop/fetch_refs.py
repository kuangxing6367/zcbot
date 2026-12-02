"""拉取其他主流 IM/LLM 机器人框架源码，供对照使用。

思路：先 blob:none 克隆只拿 tree（几十 KB），再从 jsDelivr 按清单并行取文件。
用法：
    python fetch_refs.py nonebot2 nonebot/nonebot2 master src/nonebot .py 900
"""
import os
import ssl
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BASE = r'C:\zc-repos\_refs'
OC_DIR = r'C:\zc-repos\_refs\_trees'


def get_tree(repo: str, ref: str, workdir: str) -> list[str]:
    if not os.path.isdir(os.path.join(workdir, '.git')):
        os.makedirs(os.path.dirname(workdir), exist_ok=True)
        subprocess.run(
            ['git', '-c', 'http.schannelCheckRevoke=false', 'clone',
             '--filter=blob:none', '--depth', '1', '--no-checkout',
             f'https://github.com/{repo}.git', workdir],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    out = subprocess.run(['git', 'ls-tree', '-r', '--name-only', 'HEAD'],
                         cwd=workdir, capture_output=True, text=True, check=True)
    return [line.strip() for line in out.stdout.splitlines() if line.strip()]


def main():
    name, repo, ref, sub, ext, cap = sys.argv[1:7]
    cap = int(cap)
    tree = get_tree(repo, ref, os.path.join(OC_DIR, name))
    paths = [p for p in tree if p.startswith(sub) and p.endswith(ext)]
    paths.sort(key=lambda p: (p.count('/'), p))
    paths = paths[:cap]
    print(f'[{name}] tree={len(tree)} selected={len(paths)}')

    dest_root = os.path.join(BASE, name)
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    stat = {'ok': 0, 'fail': 0}

    def grab(path):
        dest = os.path.join(dest_root, path.replace('/', os.sep))
        if os.path.exists(dest) and os.path.getsize(dest) > 0:
            stat['ok'] += 1
            return
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        rel = path[len(sub):].lstrip('/') if sub else path
        urls = [
            f'https://cdn.jsdelivr.net/gh/{repo}@{ref}/{path}',
            f'https://raw.githubusercontent.com/{repo}/{ref}/{path}',
        ]
        for url in urls:
            for _ in range(2):
                try:
                    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
                    data = urllib.request.urlopen(req, timeout=45, context=ctx).read()
                    with open(dest, 'wb') as fh:
                        fh.write(data)
                    stat['ok'] += 1
                    return
                except Exception:
                    time.sleep(1.5)
        stat['fail'] += 1

    t0 = time.time()
    with ThreadPoolExecutor(max_workers=10) as ex:
        list(ex.map(grab, paths))
    print(f'[{name}] ok={stat["ok"]} fail={stat["fail"]} {int(time.time() - t0)}s -> {dest_root}')


if __name__ == '__main__':
    main()
