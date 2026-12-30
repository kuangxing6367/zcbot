"""
内置帮助菜单插件（默认开启）

教程《快速开始》《对接 IM 平台》都让用户「对机器人发 /help（或 /帮助、/菜单）
看全部命令」——但框架此前没有任何 IM 插件响应 /help，按文档操作永远收不到回复
（与 echo 缺失是同一类设计缺陷）。本插件补齐这一缺口，默认开启、覆盖全部接入端。

实现：从 commands 与 dynamic_commands 表读取命令与动态注册项，
按「已启用 / 未启用 / 动态注册」三类分组回显。只有插件已加载且 is_active=1
的静态命令才进入「已启用」，避免把 /ping 这类当前不会响应的命令混进可用清单。
"""
from framework.plugin import command

__plugin_meta__ = {
    "name": "help",
    "version": "1.0.0",
    "author": "ZCBOT",
    "desc": "内置帮助菜单：/help 分类列出已启用、未启用与动态注册命令（覆盖所有接入端）",
    "priority": 1,
    "official": True,
    "process": "core",
}

ctx = None


def register(ctx):
    ctx.log("help 帮助菜单已就绪（/help 分类列出已启用/未启用/动态注册命令）")


def _loaded_plugins():
    """取已加载插件名集合；拿不到框架引用时返回 None（仅按 is_active 分类）。"""
    fw = getattr(ctx, '_framework', None)
    loader = getattr(fw, 'plugin_loader', None)
    if loader is None:
        return None
    try:
        return set(loader.get_loaded_plugins())
    except Exception:
        return None


def _classify(rows, dynamic_rows=None, loaded=None):
    """把命令分成 已启用 / 未启用 / 动态注册 三组，组内按插件名聚合。

    - 已启用：commands 表中 is_dynamic=0、is_active=1、且插件在 loaded 中的命令；
      与 router 实际可路由条件一致（router 只加载已加载插件的 is_dynamic=0 命令，
      且 _compile_command 仅对 is_active=1 编译匹配）。
    - 未启用：is_active=0 或插件未加载的静态命令，当前发出来不会响应。
    - 动态注册：commands 表 is_dynamic=1 的命令，及 dynamic_commands 表的关键词回复。
    """
    enabled, disabled, dynamic = {}, {}, {}
    for r in rows or []:
        pn = (r.get('plugin_name') or '未知插件').strip()
        pat = (r.get('pattern') or '').strip()
        if not pat:
            continue
        desc = (r.get('description') or '').strip()
        is_active = r.get('is_active', 1)
        is_active = 1 if is_active is None else is_active
        if r.get('is_dynamic'):
            dynamic.setdefault(pn, []).append((pat, desc))
        elif is_active and (loaded is None or pn in loaded):
            enabled.setdefault(pn, []).append((pat, desc))
        else:
            disabled.setdefault(pn, []).append((pat, desc))

    for r in dynamic_rows or []:
        if not r.get('is_active', 1):
            continue
        kw = (r.get('keyword') or '').strip()
        if not kw:
            continue
        pn = (r.get('plugin_name') or 'system').strip()
        dynamic.setdefault(pn, []).append((kw, '动态关键词回复'))
    return enabled, disabled, dynamic


def _render_group(title, groups):
    """把一个分组渲染为文本行列表。"""
    lines = [title, ""]
    for pn in sorted(groups):
        lines.append(f"【{pn}】")
        for pat, desc in groups[pn]:
            lines.append(f"  {pat} — {desc}" if desc else f"  {pat}")
        lines.append("")
    return lines


@command("/help", priority=1, alias=["/帮助", "/菜单"],
         description="查看全部已注册命令与说明")
def handle_help(event, match):
    try:
        rows = ctx.db_query(
            "SELECT plugin_name, pattern, description, priority, is_active, is_dynamic "
            "FROM commands "
            "WHERE pattern IS NOT NULL AND pattern != '' "
            "ORDER BY plugin_name, priority"
        ) or []
    except Exception:
        # 极老库没有 is_active / is_dynamic 列 → 回退基础查询并补默认启用值
        rows = ctx.db_query(
            "SELECT plugin_name, pattern, description, priority FROM commands "
            "WHERE pattern IS NOT NULL AND pattern != '' "
            "ORDER BY plugin_name, priority"
        ) or []
        for r in rows:
            r['is_active'] = 1
            r['is_dynamic'] = 0

    try:
        dynamic_rows = ctx.db_query(
            "SELECT keyword, plugin_name, is_active FROM dynamic_commands "
            "ORDER BY plugin_name, keyword"
        ) or []
    except Exception:
        dynamic_rows = []

    enabled, disabled, dynamic = _classify(
        rows, dynamic_rows, _loaded_plugins())
    if not (enabled or disabled or dynamic):
        ctx.send_msg(
            user_id=event.user_id, group_id=event.group_id,
            message="当前没有任何已注册命令。",
        )
        return

    lines = ["命令清单：", ""]
    lines += _render_group("一、已启用命令（可直接触发）", enabled)
    lines += _render_group("二、未启用命令（当前不会响应）", disabled)
    lines += _render_group("三、动态注册（关键词/动态命令）", dynamic)
    lines.append("插件与命令的启用状态可在 Web 管理后台调整。")

    ctx.send_msg(
        user_id=event.user_id, group_id=event.group_id,
        message="\n".join(lines),
    )
