"""``zb create plugin`` 生成完整骨架的端到端测试。"""
import os
import subprocess
import sys

import pytest
import yaml

from framework import paths
from framework.cli import main as cli_main
from framework.plugin_dev.harness import check_plugin

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FOUR_FILES = ("main.py", "plugin.yaml", "README.md", "test_hello_demo.py")


def _make(tmp_path, name="hello_demo", *extra):
    """用真实 CLI 在 tmp_path 下建插件，返回插件目录与退出码。"""
    plugin_dir = os.path.join(str(tmp_path), "scaffold", name)
    code = cli_main(["create", "plugin", name, "--dir", plugin_dir, *extra])
    return plugin_dir, code


def test_default_layout_creates_full_scaffold(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ZCBOT_HOME", str(tmp_path))
    code = cli_main(["create", "plugin", "hello_demo"])
    assert code == 0

    plugin_dir = os.path.join(paths.user_plugins_dir(), "hello_demo")
    for filename in FOUR_FILES:
        assert os.path.isfile(os.path.join(plugin_dir, filename)), filename

    out = capsys.readouterr().out
    assert "已创建插件:" in out
    assert "register(ctx) 已注入全局 _ctx" in out
    assert "启动后访问: zb plugin list" in out

    main_src = open(os.path.join(plugin_dir, "main.py"), encoding="utf-8").read()
    assert "def register(ctx)" in main_src
    assert '@command("/hello")' in main_src
    assert "@on_message" in main_src

    readme = open(os.path.join(plugin_dir, "README.md"), encoding="utf-8").read()
    assert 3 <= len(readme.splitlines()) <= 15


def test_plugin_yaml_is_parseable_and_plugin_loads(tmp_path):
    plugin_dir, code = _make(tmp_path)
    assert code == 0

    with open(os.path.join(plugin_dir, "plugin.yaml"), encoding="utf-8") as f:
        data = yaml.safe_load(f)
    assert data == {
        "id": "hello_demo",
        "name": "Hello Demo",
        "version": "0.1.0",
        "description": "Hello Demo 插件",
        "author": "your-name",
        "entry": "main.py",
    }
    assert check_plugin(plugin_dir).ok is True


def test_generated_test_passes_in_real_subprocess(tmp_path):
    plugin_dir, code = _make(tmp_path)
    assert code == 0
    test_file = os.path.join(plugin_dir, "test_hello_demo.py")
    source = open(test_file, encoding="utf-8").read()
    assert "from framework.plugin_dev.harness import PluginHarness" in source
    assert "conftest" not in source

    result = subprocess.run(
        [sys.executable, "-m", "pytest", test_file, "-q"],
        cwd=REPO_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout


def test_no_test_flag_skips_test_file(tmp_path):
    plugin_dir, code = _make(tmp_path, "quiet_plugin", "--no-test")
    assert code == 0
    assert os.path.isfile(os.path.join(plugin_dir, "main.py"))
    assert os.path.isfile(os.path.join(plugin_dir, "plugin.yaml"))
    assert os.path.isfile(os.path.join(plugin_dir, "README.md"))
    assert not os.path.exists(os.path.join(plugin_dir, "test_quiet_plugin.py"))


def test_nonempty_target_is_refused_without_overwriting(tmp_path, capsys):
    plugin_dir = os.path.join(str(tmp_path), "scaffold", "hello_demo")
    os.makedirs(plugin_dir)
    main_py = os.path.join(plugin_dir, "main.py")
    with open(main_py, "w", encoding="utf-8") as f:
        f.write("# 用户已有内容\n")

    code = cli_main(["create", "plugin", "hello_demo", "--dir", plugin_dir])
    assert code == 1
    with open(main_py, encoding="utf-8") as f:
        assert f.read() == "# 用户已有内容\n"
    for filename in ("plugin.yaml", "README.md", "test_hello_demo.py"):
        assert not os.path.exists(os.path.join(plugin_dir, filename))
    assert "非空" in capsys.readouterr().out


def test_create_project_artifacts_unchanged(tmp_path, capsys):
    proj = os.path.join(str(tmp_path), "proj", "demo")
    code = cli_main(["create", "project", "-o", os.path.dirname(proj), "-n", "demo"])
    assert code == 0

    found = set()
    for root, _dirs, files in os.walk(proj):
        for filename in files:
            found.add(os.path.relpath(os.path.join(root, filename), proj))
    assert found == {
        "config.yaml",
        "requirements.txt",
        "bot.py",
        "README.md",
        os.path.join("plugins", "hello_world", "main.py"),
    }
    out = capsys.readouterr().out
    assert "已创建项目:" in out
    assert "  - plugins/hello_world/main.py" in out
    assert "下一步：" in out


def test_create_plugin_help_renders(capsys):
    with pytest.raises(SystemExit) as exc:
        cli_main(["create", "plugin", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "--dir" in out
    assert "--no-test" in out
