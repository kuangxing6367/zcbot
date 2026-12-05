"""``zb config`` —— CLI 配置控制台（查看 / 修改 config.yaml）。

``set`` 采用按行原地替换，不动 YAML 里的注释（直接 yaml.dump 会把注释全冲掉）。
"""
import os
import re

import yaml

from ..utils import PROG, _locked_update


def _yaml_scalar(value):
    """把用户输入的字符串转成安全的 YAML 标量文本。

    借 PyYAML 自己的转义规则（用一个临时映射取值），不手写字符黑名单：
    `#`、`:`、`[`、换行等会破坏 YAML 结构的字符会被自动加引号/转义；
    简单值仍保持原样（``language: en``），不引入文档结束标记 ``...``。
    """
    dumped = yaml.safe_dump({'v': value}, allow_unicode=True, sort_keys=False)
    return dumped.split(':', 1)[1].strip()


def _print_config_item(key, value):
    print("  %-22s %s" % (key, value))


def do_config(args, working_dir):
    from framework import i18n
    from framework.config import load_config

    action = args.action or "list"
    # 统一口径：优先 <home>/data/config.yaml，旧根目录布局兼容
    _data_cfg = os.path.join(working_dir, "data", "config.yaml")
    path = _data_cfg if os.path.isfile(_data_cfg) \
        else os.path.join(working_dir, "config.yaml")

    try:
        cfg = load_config(path) or {}
    except Exception as e:
        print(f"读取配置失败: {e}")
        return 1

    if action in ("list", "show"):
        print(f"配置文件: {path}")
        print(f"{PROG} 配置摘要")
        print("-" * 46)
        _print_config_item("language", cfg.get("language", "zh"))
        db = cfg.get("database", {}) or {}
        if isinstance(db, str):
            _print_config_item("database", db)
        else:
            _print_config_item("database.type", db.get("type", "sqlite"))
        _print_config_item("onebot.listen_port",
                           (cfg.get("onebot", {}) or {}).get("listen_port"))
        _print_config_item("web.port", (cfg.get("web", {}) or {}).get("port"))
        print("-" * 46)
        print("可用语言: {}".format(", ".join(i18n.available_languages())))
        print(f"示例: {PROG} config set language ciallo（重启后生效）")
        return 0

    if action == "get":
        key = getattr(args, "key", None)
        if not key:
            print(f"用法: {PROG} config get <key>")
            return 2
        print(f"{key} = {cfg.get(key)!r}")
        return 0

    if action == "set":
        key = getattr(args, "key", None)
        value_parts = getattr(args, "value", None) or []
        if not key or not value_parts:
            print(f"用法: {PROG} config set <key> <value>")
            return 2
        value = " ".join(value_parts)
        # 写盘用转义后的标量，展示/语言归一化仍用原值
        yaml_value = _yaml_scalar(value)
        if key == "language":
            norm = i18n.normalize(value)
            if norm != value.strip().lower():
                print(f"提示: 语言 {value!r} 将按 {norm!r} 生效")
        # 防路径穿越 / 注入：key 仅允许字母/数字/下划线/点，且不许以 . 开头。
        # 在校验文件存在性之前就拦截非法键，避免对可疑键做任何文件操作。
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", key):
            print(f"错误：非法配置键（仅允许字母/数字/下划线/点）: {key!r}")
            return 2
        if not os.path.isfile(path):
            print(f"配置文件不存在: {path}（先启动一次让框架生成默认配置）")
            return 1
        # 两条并发 config set 各自读到同一份旧文本再写回时，后写者会静默吞掉
        # 前者的修改；把读文本 + 替换/追加 + 写回放进同一把跨进程锁。
        with _locked_update(path):
            try:
                with open(path, encoding="utf-8") as f:
                    text = f.read()
            except Exception as e:
                print(f"读取失败: {e}")
                return 1
            # 只匹配「行首（可含空格）+ key:」，注释行以 # 开头不会被误伤
            pattern = re.compile(r"(?m)^([ \t]*" + re.escape(key) + r"[ \t]*:[ \t]*).*$")
            if pattern.search(text):
                new_text = pattern.sub(lambda m: m.group(1) + yaml_value, text, count=1)
            else:
                new_text = text.rstrip() + f"\n{key}: {yaml_value}\n"
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(new_text)
            except Exception as e:
                print(f"写入失败: {e}")
                return 1
        print(f"已设置 {key} = {value}（重启后生效）")
        return 0

    print(f"未知动作: {action}")
    print("可用: list / get <key> / set <key> <value>")
    return 2
