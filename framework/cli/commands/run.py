"""``zb run`` —— 运行机器人（可选热重载）。"""
import logging
import os
import subprocess
import sys
import time

logger = logging.getLogger('zcbot')

# 热重载连续重启上限：文件一直在变 / 子进程一直拉不起来时，
# 防止 reload 循环无限 spawn 导致 CPU 飙升且机器人永远不可用。
MAX_RELOAD_RESTARTS = 10


def _spawn(python_path, file_path, working_dir):
    return subprocess.Popen(
        [python_path, file_path],
        cwd=working_dir,
        stdout=None, stderr=None,
    )


def _watch_files(working_dir, extra_dirs):
    """返回 {path: mtime} 快照（仅 *.py）。"""
    roots = [working_dir]
    if extra_dirs:
        roots.extend(d.rstrip("/\\") for d in extra_dirs.split(",") if d.strip())
    snap = {}
    for root in roots:
        for dirpath, _dirs, files in os.walk(root):
            if ".git" in dirpath.split(os.sep) or "node_modules" in dirpath.split(os.sep):
                continue
            for fn in files:
                if fn.endswith(".py"):
                    p = os.path.join(dirpath, fn)
                    try:
                        snap[p] = os.path.getmtime(p)
                    except OSError:
                        pass
    return snap


def _packaged_entry():
    """已安装包自带的入口脚本（pip 安装态的 startup.py）。

    pip 安装态本目录没有 startup.py，而它就在 site-packages 根上；
    ``zb init`` 又提示用户「zb run」。原实现只认 ``cwd/startup.py``，
    于是照着提示做必然报「入口文件不存在」——官方脚手架的第一条上手路径
    是断的。这里回退到包内入口，cwd 仍作为工作目录（状态按 get_home() 解析）。
    """
    try:
        import importlib.util
        spec = importlib.util.find_spec('startup')
        origin = getattr(spec, 'origin', None) if spec else None
        if origin and os.path.isfile(origin):
            return origin
    except Exception as _exc:
        logger.debug('[_packaged_entry] 捕获异常后按降级路径继续: %s', _exc)
    return None


def do_run(args, working_dir):
    """运行入口；--reload 时监听 *.py 变更并重启子进程。"""
    explicit = getattr(args, 'file', None)
    file_path = explicit or 'startup.py'
    if not os.path.isfile(os.path.join(working_dir, file_path)):
        fallback = None if explicit else _packaged_entry()
        if fallback:
            print(f"本目录无 {file_path}，使用已安装包的入口: {fallback}")
            file_path = fallback
        else:
            print(f"错误：入口文件不存在: {file_path}（工作目录 {working_dir}）")
            return 2

    python_path = args.python_path or sys.executable
    if not args.reload:
        # 直接前台运行（继承 stdio，Ctrl-C 即退出）
        try:
            return subprocess.call([python_path, file_path], cwd=working_dir)
        except KeyboardInterrupt:
            # Ctrl-C 同时传给了子进程；父进程别把 KeyboardInterrupt 打成 traceback
            print()
            return 130

    print("热重载模式（--reload）：Ctrl-C 退出")
    max_restarts = getattr(args, "max_restarts", None) or MAX_RELOAD_RESTARTS
    snap = _watch_files(working_dir, getattr(args, "reload_dirs", None))
    proc = _spawn(python_path, file_path, working_dir)
    restarts = 0
    try:
        while True:
            time.sleep(args.reload_delay or 0.5)
            if proc.poll() is not None:
                # 子进程自行退出，跟随退出
                return proc.returncode
            new_snap = _watch_files(working_dir, getattr(args, "reload_dirs", None))
            changed = [p for p in new_snap if snap.get(p) != new_snap[p]
                       and p not in snap] + \
                      [p for p in snap if p not in new_snap]
            if changed:
                if restarts >= max_restarts:
                    print("\n[reload] 连续重启 %d 次仍未稳定，已停止热重载（避免无限重启）。"
                          % restarts)
                    try:
                        proc.terminate()
                        proc.wait(timeout=5)
                    except Exception as _exc:
                        logger.debug('[do_run] 捕获异常后按降级路径继续: %s', _exc)
                        proc.kill()
                    return 1
                restarts += 1
                print("\n[reload] 检测到变更，重启…（第 %d/%d 次）"
                      % (restarts, max_restarts))
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except Exception as _exc:
                    logger.debug('[do_run] 捕获异常后按降级路径继续: %s', _exc)
                    proc.kill()
                snap = _watch_files(working_dir, getattr(args, "reload_dirs", None))
                proc = _spawn(python_path, file_path, working_dir)
            else:
                # 进程稳定运行了一个监听周期，之前的连续重启记录清零
                restarts = 0
    except KeyboardInterrupt:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception as _exc:
            logger.debug('[do_run] 捕获异常后按降级路径继续: %s', _exc)
            proc.kill()
        print()
        return 0
