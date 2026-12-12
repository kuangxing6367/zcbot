"""``zb plugin`` —— 管理插件（list / search / store / install / uninstall / check）。"""
import json
import logging
import os
import webbrowser

from ..utils import (
    PROG,
    discover_plugins,
    enable_user_plugin,
    plugin_enabled_state,
    render_table,
    set_core_plugin_enabled,
)

logger = logging.getLogger('zcbot')

MARKET_URL = "https://github.com/kuangxing6367/zcbot"


def do_plugin(args, working_dir):
    action = args.action
    if action in (None, "list"):
        return _list(working_dir)
    if action == "search":
        print("集市插件检索（本地已发现）：")
        return _list(working_dir)
    if action == "store":
        print(f"打开插件集市: {MARKET_URL}")
        try:
            webbrowser.open(MARKET_URL)
        except Exception as _exc:
            logger.debug('[do_plugin] 捕获异常后按降级路径继续: %s', _exc)
        return 0
    if action == "install":
        return _enable(args.id, working_dir, True)
    if action == "uninstall":
        return _enable(args.id, working_dir, False)
    if action == "check":
        return _check(args.path, args.json, args.strict)
    print(f"未知 plugin 子命令: {action}")
    return 2


def _check(path, as_json, strict):
    """``zb plugin check`` 的实现：加载插件、输出摘要或 JSON、按约定返回退出码。"""
    from framework.plugin_dev.harness import check_plugin

    plugin_dir = os.path.abspath(path)
    main_path = os.path.join(plugin_dir, 'main.py')
    if not os.path.isdir(plugin_dir) or not os.path.isfile(main_path):
        name = os.path.basename(os.path.normpath(plugin_dir))
        detail = f'不是插件目录（缺少 main.py）: {plugin_dir}'
        if as_json:
            print(json.dumps({
                'ok': False, 'name': name, 'path': plugin_dir,
                'handlers': {}, 'errors': [detail], 'warnings': [],
                'schema_violations': [], 'sandbox_limited': False,
            }, ensure_ascii=False))
        else:
            print(f"错误：{detail}")
        return 2

    result = check_plugin(plugin_dir)
    ok = result.ok and (not strict or not result.warnings)
    if as_json:
        # 只打 JSON：不混任何前缀文字，方便脚本直接 json.loads(stdout)
        print(json.dumps(result.to_dict(), ensure_ascii=False))
    else:
        _print_check_summary(result, strict)
    return 0 if ok else 1


def _print_check_summary(result, strict):
    print(f"插件自检: {result.name}")
    print(f"路径: {result.path}")
    if result.handlers:
        print("注册的 handler:")
        for method in sorted(result.handlers):
            print("  {}: {}".format(method, ', '.join(result.handlers[method])))
    else:
        print("注册的 handler: （无）")
    print("errors: %s" % ('；'.join(result.errors) if result.errors else '（无）'))
    print("warnings: %s" % ('；'.join(result.warnings) if result.warnings else '（无）'))
    if getattr(result, 'sandbox_limited', False):
        print("说明: 有分支因自检能力边界未执行（warnings 里已标注），不影响真机行为")
    if strict and result.warnings and not result.errors:
        print("结论: 不可用（--strict：warnings 视为失败）")
    else:
        print("结论: %s" % ('可用' if result.ok else '不可用'))


def _list(working_dir):
    plugins = discover_plugins(working_dir)
    if not plugins:
        print(f"未找到任何插件（已检查内核目录 {_plugin_roots_desc()} 与当前目录下的 plugins/ 、core_plugins/）")
        return 0
    rows = []
    for pid, _path, meta, kind in plugins:
        enabled = plugin_enabled_state(working_dir, pid, kind)
        rows.append([
            pid,
            meta.get("version", "-"),
            "on" if enabled else "off",
            kind,
            meta.get("desc", "") or "",
        ])
    print("%s plugin list —— 共 %d 个" % (PROG, len(rows)))
    print(render_table(rows, ["ID", "VER", "STATE", "KIND", "DESC"]))
    return 0


def _plugin_roots_desc():
    """把实际扫描到的插件根目录列出来，别再让用户猜"为什么列表是空的"。"""
    try:
        from ..utils import _kernel_plugin_dirs
        user_root, core_root = _kernel_plugin_dirs()
        parts = [p for p in (user_root, core_root) if p]
        return " 、".join(parts) if parts else "（未解析到）"
    except Exception as _exc:
        logger.debug('[_plugin_roots_desc] 捕获异常后按降级路径继续: %s', _exc)
        return "（未解析到）"


def _enable(plugin_id, working_dir, enabled):
    plugins = {pid: (path, kind) for pid, path, meta, kind in discover_plugins(working_dir)}
    disabled_path = os.path.join(working_dir, "plugins_disabled", plugin_id)
    if plugin_id not in plugins and not os.path.isdir(disabled_path):
        print(f"错误：未找到插件: {plugin_id}（先用 `{PROG} plugin list` 查看）")
        return 1
    if plugin_id in plugins:
        _path, kind = plugins[plugin_id]
    else:
        kind = "user"  # 位于 plugins_disabled/ 的禁用插件
    if kind == "core":
        _data_yaml = os.path.join(working_dir, "data", "core_plugins.yaml")
        _yaml = _data_yaml if os.path.isfile(_data_yaml) \
            else os.path.join(working_dir, "core_plugins.yaml")
        ok, detail = set_core_plugin_enabled(_yaml, plugin_id, enabled)
    else:
        ok, detail = enable_user_plugin(working_dir, plugin_id, enabled)
    if not ok:
        print(f"失败：{detail}")
        return 1
    print("插件 {}: {}".format(plugin_id, "启用" if enabled else "禁用"))
    print(f"  {detail}")
    return 0
