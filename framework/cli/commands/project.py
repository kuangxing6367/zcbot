"""``zb create`` / ``zb init`` —— 项目与插件 / 适配器脚手架。"""
import logging
import os

from ..utils import PROG

logger = logging.getLogger('zcbot')

PLUGIN_TEMPLATE = '''# -*- coding: utf-8 -*-
"""{desc}"""
from framework.plugin import command, on_message

__plugin_meta__ = {{
    "name": "{name}",
    "version": "0.1.0",
    "author": "your-name",
    "desc": "{desc}",
    "priority": 50,
}}

_ctx = None


def register(ctx):
    """插件入口：框架加载时调用，注入 ctx。"""
    global _ctx
    _ctx = ctx
    ctx.log("插件已加载: {id}")


@command("/hello")
def hello(event, match):
    """示例命令：/hello"""
    message = "hello, %s" % (event.sender.get("nickname") or event.user_id)
    _ctx.send_msg(
        message=message,
        user_id=event.user_id,
        group_id=event.group_id,
    )
    return message


@on_message
def on_message(event):
    """订阅所有消息（示例：计数，可删）。"""
    # PluginContext 没有 set_config（配置写入走框架 API，插件侧只读）。
    # 示例只做进程内计数，需要持久化请用 _ctx.get_data_dir() 自行落盘。
    on_message.count = getattr(on_message, "count", 0) + 1
    _ctx.log("收到消息 #%d" % on_message.count)
'''


# 插件清单：键名对齐 framework/loader/base.py:210 read_plugin_yaml 返回后实际被消费的字段
# （lifecycle.py:534-541 的 version/author/description、docs/指南/配置系统.md 的 name /
# version / author / description / priority），另含任务书要求的 id 与入口 entry。
PLUGIN_YAML_TEMPLATE = '''# 插件清单（由 `zb create plugin` 生成）
id: "%(id)s"
name: "%(name)s"
version: "0.1.0"
description: "%(desc)s"
author: "your-name"
entry: "main.py"
'''

PLUGIN_TEST_TEMPLATE = '''"""由 `zb create plugin` 生成的自检测试：只依赖框架公开 harness，开箱即过。"""
import os
from types import SimpleNamespace

from framework.plugin_dev.harness import PluginHarness


def test_plugin_scaffold():
    plugin_dir = os.path.dirname(os.path.abspath(__file__))
    with PluginHarness(plugin_dir, name="%(id)s") as harness:
        assert not harness.errors, harness.errors
        commands = dict(harness.commands())
        assert "/hello" in commands, list(commands)
        event = SimpleNamespace(
            sender=SimpleNamespace(get=lambda key, default=None: "tester"),
            user_id=1,
            group_id=2,
        )
        result = commands["/hello"](event, None)
        assert result, "命令 handler 应返回非空内容"
'''

PLUGIN_README_TEMPLATE = '''# %(name)s 插件

由 `zb create plugin %(id)s` 生成的骨架：提供 `/hello` 命令和一个消息 handler。

## 怎么改

- 编辑 `main.py` 的 `register(ctx)`、`@command("/hello")` 与 `@on_message` 实现。
- 编辑 `plugin.yaml` 改 id / 显示名 / 版本 / 描述 / 作者 / 入口。

## 怎么测

%(test_line)s
- 或用 `zb plugin check <本目录> --json` 看能否加载与登记。
'''

ADAPTER_TEMPLATE = '''# -*- coding: utf-8 -*-
"""{desc}（适配器脚手架）

这是 core_plugins 下的一个适配器骨架。在这里建立与上游协议的连接，
把收到的消息转成框架事件，并通过 ``_ctx.send_msg`` 下发回复。
网络循环建议放在独立线程 / 协程里，避免阻塞框架主线程。
"""
from framework.plugin import command

__plugin_meta__ = {{
    "name": "{name}",
    "version": "0.1.0",
    "author": "your-name",
    "desc": "{desc}",
    "priority": 50,
}}

_ctx = None


def register(ctx):
    global _ctx
    _ctx = ctx
    ctx.log("适配器已加载: {id}（TODO: 建立协议连接）")


@command("/{id} status")
def status(event, match):
    """适配器状态自检（示例）。"""
    _ctx.send_msg(
        message="[{id}] 适配器在线（连接逻辑待实现）",
        user_id=event.user_id,
        group_id=event.group_id,
    )
'''

PROJECT_CONFIG = '''# ZCBOT 项目配置（由 `{prog} create project` 生成）
language: zh

database:
  type: sqlite
  path: data/zcbot.db

onebot:
  listen_port: 6830          # 反向 WS 监听端口，与接入端配置保持一致
  access_token: ''

web:
  port: 8080
  # ui_enabled: false        # 纯 API 模式：只提供 /api，不启动 WebUI 前端

plugin:
  dat_dir: data/plugins_dat  # 插件数据目录（顶层 plugins_dat 键不会被读取）
'''

PROJECT_REQUIREMENTS = '''# ZCBOT 项目依赖（核心）
websockets>=12.0
apscheduler>=3.10.0
pyyaml>=6.0
bcrypt>=4.0.0
requests>=2.28.0
psutil>=5.9.0
'''

BOT_LAUNCHER = '''# -*- coding: utf-8 -*-
"""项目入口（由 `{prog} create project` 生成）。

确保 zcbot 框架在 PYTHONPATH 中：
    export ZCBOT_HOME=/path/to/zcbot
    export PYTHONPATH=$ZCBOT_HOME:$PYTHONPATH
然后运行：python bot.py
"""
import os
import sys

_home = os.environ.get("ZCBOT_HOME")
if _home:
    sys.path.insert(0, _home)

from main import main

if __name__ == "__main__":
    main()
'''

README_TPL = '''# {name}

ZCBOT 项目（由 `{prog} create project` 生成）。

## 运行

    python bot.py

或在本目录下使用脚手架：

    {prog} run
    {prog} plugin list
    {prog} config list
'''


def _prompt(text, default=""):
    import sys
    if not sys.stdin.isatty():
        # 非交互环境（管道 / CI）：不要阻塞在 input()，直接回退默认值
        return default
    try:
        val = input(text).strip()
    except (EOFError, KeyboardInterrupt):
        val = ""
    return val or default


def _write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def _slug(name):
    return name.strip().replace(" ", "_").lower()


def do_create(args, working_dir):
    """创建 project / plugin / adapter。"""
    if args.action == "plugin":
        return _create_plugin(args, working_dir)
    if args.action == "adapter":
        return _create_adapter(args, working_dir)
    if args.action in (None, "project"):
        return _create_project(args, working_dir)
    print(f"未知 create 子命令: {args.action}")
    return 2


def _create_project(args, working_dir):
    # 裸 `zb create`（无子命令）走这里：argparse 没给这条路径挂 name/output_dir
    name = getattr(args, "name", None) or _prompt("项目名称: ", "awesome-bot")
    if not name:
        print("错误：项目名不能为空")
        return 2
    slug = _slug(name)
    base = os.path.abspath(getattr(args, "output_dir", None) or working_dir)
    proj = os.path.join(base, slug)
    if os.path.exists(proj):
        print(f"错误：目录已存在: {proj}")
        return 1
    os.makedirs(proj, exist_ok=True)

    _write(os.path.join(proj, "config.yaml"),
           PROJECT_CONFIG.format(prog=PROG))
    _write(os.path.join(proj, "requirements.txt"), PROJECT_REQUIREMENTS)
    _write(os.path.join(proj, "bot.py"), BOT_LAUNCHER.format(prog=PROG))
    _write(os.path.join(proj, "README.md"), README_TPL.format(name=name, prog=PROG))

    plug_dir = os.path.join(proj, "plugins", "hello_world")
    os.makedirs(plug_dir, exist_ok=True)
    _write(os.path.join(plug_dir, "main.py"),
           PLUGIN_TEMPLATE.format(id="hello_world", name="Hello World",
                                   desc="示例插件：/hello 命令 + 消息计数"))

    print(f"已创建项目: {proj}")
    print("  - config.yaml")
    print("  - plugins/hello_world/main.py")
    print("  - bot.py / requirements.txt / README.md")
    print()
    print("下一步：")
    print(f"  cd {slug}")
    print("  pip install -r requirements.txt")
    print(f"  {PROG} run")
    return 0


def _create_plugin(args, working_dir):
    name = _slug(args.name or "")
    if not name:
        print("错误：插件名不能为空（全小写下划线）")
        return 2
    if not re_fullmatch(name):
        print(f"错误：插件 id 只能含 [a-z0-9_]: {name}")
        return 2

    # --dir 指向插件根目录本身；相对路径按工作目录解析。缺省仍走原有解析路径。
    plugin_dir = getattr(args, "plugin_dir", None)
    if plugin_dir:
        root = plugin_dir if os.path.isabs(plugin_dir) else os.path.join(working_dir, plugin_dir)
        plugin_root = os.path.abspath(root)
    else:
        plugin_root = os.path.join(_state_paths(working_dir)[1], name)
    no_test = getattr(args, "no_test", False)

    # 存在且非空就整段拒绝：既不覆盖旧文件，也不写一半。
    if os.path.exists(plugin_root) and (
        not os.path.isdir(plugin_root) or os.listdir(plugin_root)
    ):
        print(f"错误：目标目录已存在且非空，未覆盖: {plugin_root}")
        return 1

    pretty = name.replace("_", " ").title()
    desc = f"{pretty} 插件"
    test_file = f"test_{name}.py"
    _write(os.path.join(plugin_root, "main.py"), PLUGIN_TEMPLATE.format(
        id=name, name=pretty, desc=desc))
    _write(os.path.join(plugin_root, "plugin.yaml"), PLUGIN_YAML_TEMPLATE % {
        "id": name, "name": pretty, "desc": desc})
    if not no_test:
        _write(os.path.join(plugin_root, test_file), PLUGIN_TEST_TEMPLATE % {
            "id": name})
    if no_test:
        test_line = "- 本次用了 --no-test，没有生成测试文件。"
    else:
        test_line = f"- 在框架仓库根目录运行：`python -m pytest {test_file} -q`。"
    _write(os.path.join(plugin_root, "README.md"), PLUGIN_README_TEMPLATE % {
        "id": name, "name": pretty, "test_line": test_line})

    target = os.path.join(plugin_root, "main.py")
    print(f"已创建插件: {target}")
    print("  register(ctx) 已注入全局 _ctx；@command / @on_message 可直接用")
    print(f"  启动后访问: {PROG} plugin list")
    print("  - plugin.yaml / README.md%s" % ("" if no_test else " / " + test_file))
    return 0


def _create_adapter(args, working_dir):
    name = _slug(args.name or "")
    if not name:
        print("错误：适配器名不能为空（全小写下划线）")
        return 2
    if not re_fullmatch(name):
        print(f"错误：适配器 id 只能含 [a-z0-9_]: {name}")
        return 2
    target = os.path.join(working_dir, "core_plugins", name, "main.py")
    if os.path.exists(target):
        print(f"错误：适配器已存在: {target}")
        return 1
    pretty = name.replace("_", " ").title()
    _write(target, ADAPTER_TEMPLATE.format(
        id=name, name=pretty, desc=f"{pretty} 适配器"))
    # 默认在 core_plugins.yaml 里登记为禁用；清单路径与运行时同一套解析
    from ..utils import set_core_plugin_enabled
    try:
        from framework.paths import core_plugins_yaml_path
        yaml_path = core_plugins_yaml_path()
    except Exception as _exc:
        logger.debug('[_create_adapter] 捕获异常后按降级路径继续: %s', _exc)
        yaml_path = os.path.join(working_dir, "core_plugins.yaml")
    set_core_plugin_enabled(yaml_path, name, False)
    print(f"已创建适配器: {target}（默认 disabled，改 core_plugins.yaml 启用）")
    return 0


def _state_paths(working_dir):
    """配置与用户插件目录：与内核运行时用同一套解析（framework.paths）。

    原实现把两者都写死成 ``working_dir/config.yaml`` 与 ``working_dir/plugins``。
    在 pip 安装态，运行时读的是 ``<home>/data``（home 默认 ``~/.zcbot``），
    于是 ``zb init`` 在 cwd 造出一份运行时根本不读的**旧布局**配置，下次启动
    被内核迁移识别成「新旧两处并存」，用户莫名其妙被要求人工确认信哪份。
    """
    cfg = os.path.join(working_dir, "config.yaml")
    plugins = os.path.join(working_dir, "plugins")
    try:
        from framework import paths
        cfg = paths.resolve_config_path()
        plugins = paths.user_plugins_dir()
    except Exception as _exc:
        logger.debug('[_state_paths] 捕获异常后按降级路径继续: %s', _exc)
    return cfg, plugins


def do_init(args, working_dir):
    """在状态目录初始化 ZCBOT 项目（config.yaml + 用户插件目录）。"""
    args.name or os.path.basename(working_dir)
    cfg, plug_root = _state_paths(working_dir)
    if not os.path.isfile(cfg):
        _write(cfg, PROJECT_CONFIG.format(prog=PROG))
        print(f"已生成 config.yaml: {cfg}")
    else:
        print(f"config.yaml 已存在，跳过: {cfg}")
    os.makedirs(plug_root, exist_ok=True)
    print(f"已就绪：{os.path.dirname(cfg)}")
    print(f"  运行: {PROG} run")
    return 0


def re_fullmatch(name):
    import re
    return re.fullmatch(r"[a-z][a-z0-9_]*", name) is not None
