"""根据本轮改动推断要跑哪些测试，供 gate.sh 使用。

输出一行 pytest 的 -k 表达式；输出空串表示没有可缩小的范围（应跑全量）。
用法：python tools/oc_loop/gate_select.py
"""
import subprocess
import sys

RULES = [
    ('framework/database', 'db or database or sqlite or mysql or migration or backup'),
    ('framework/core', 'dispatch or framework or buffer or watchdog or stats or scheduler or plugin or dep or startup or ready or core'),
    ('framework/api', 'api or webapp or auth or config or backup or admin or observ'),
    ('framework/loader', 'plugin or loader or lifecycle or dep'),
    ('framework/hooks.py', 'hook or ctx'),
    ('framework/ctx', 'ctx or hook or plugin'),
    ('framework/messaging', 'router or message or adapter'),
    ('framework/security', 'security or secret or tls or token or crypto'),
    ('framework/perm', 'perm or auth or role'),
    ('framework/dual_auth.py', 'auth or nonce or ban'),
    ('framework/ipc', 'ipc or remote'),
    ('framework/terminal', 'terminal or panel or console'),
    ('framework/cli', 'cli or command'),
    ('framework/workflow', 'workflow'),
    ('framework/bootstrap', 'bootstrap or startup or dep or core'),
    ('framework/config.py', 'config'),
    ('framework/scheduler.py', 'scheduler'),
    ('core_plugins', 'plugin or aiwriter or webui or session'),
]


def changed_files() -> list[str]:
    out = subprocess.run(['git', 'diff', '--name-only', 'HEAD'],
                         capture_output=True, text=True).stdout
    untracked = subprocess.run(['git', 'ls-files', '-o', '--exclude-standard'],
                               capture_output=True, text=True).stdout
    files = [ln.strip() for ln in (out + untracked).splitlines() if ln.strip()]
    return files


def main() -> int:
    files = changed_files()
    hit = set()
    unknown = False
    for f in files:
        if f.startswith('tests/') or f.startswith('tools/'):
            continue
        for prefix, expr in RULES:
            if f == prefix or f.startswith(prefix + '/') or f.startswith(prefix):
                hit.add(expr)
                break
        else:
            if f.endswith('.py'):
                unknown = True
    if not hit or unknown:
        print()
        return 0
    print(' or '.join(sorted(hit)))
    return 0


if __name__ == '__main__':
    sys.exit(main())
