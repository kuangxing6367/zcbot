"""aiwriter 配置持久化失败必须可见（round 64 P1）。

_persist_cfg 原先 except 后只 logger.debug，用户改配置时文件写不进去也毫无提示，
重启后配置回退，看起来像「改了没生效」。内存态仍更新属既有语义，不改变；
这里只钉住「失败必须是 WARNING 级」这一条可见性契约。
"""
import logging

import core_plugins.aiwriter.main as aw_main


class _Cfg:
    def __init__(self):
        self.config = {}


def test_persist_failure_logs_warning(tmp_path, monkeypatch, caplog):
    # 指到一个不存在的父目录，写入必定 FileNotFoundError
    missing = tmp_path / 'no_such_dir' / 'core_plugins.yaml'
    monkeypatch.setenv('ZCBOT_CORE_PLUGINS_YAML', str(missing))

    # 让模块重新解析 CORE_PLUGINS_YAML 的环境变量路径
    import framework.config as fw_config

    monkeypatch.setattr(fw_config, 'CORE_PLUGINS_YAML', str(missing), raising=False)

    fw = _Cfg()
    cfg = {'mode': 'full', 'model': 'demo'}
    with caplog.at_level(logging.WARNING, logger='zcbot'):
        aw_main._persist_cfg(fw, cfg)

    assert any(
        rec.levelno >= logging.WARNING and 'core_plugins.yaml' in rec.getMessage()
        for rec in caplog.records
    ), f'未记录 WARNING 级持久化失败: {[r.getMessage() for r in caplog.records]}'
    # 内存态仍更新（既有语义，保持兼容）
    assert fw.config['aiwriter']['mode'] == 'full'
