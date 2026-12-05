"""适配器清单（manifest.yaml）的读取与校验。

每个适配器目录下放一份 `manifest.yaml`，声明：
  · 身份（name / display_name / description / version）
  · 入口（entry: "模块:类名或工厂函数"）
  · 接入方式（connection_modes）
  · 能力（capabilities，入站/出站/动作）
  · 配置表单（config_schema，WebUI 直接按此渲染，不用为每个适配器手写页面）

这样 WebUI 只需读 manifest 就能画出配置页，新增适配器不用改前端——
这也是 AstrBot 那套 Dashboard 能"一屏管所有平台"的原因。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field

MANIFEST_NAME = 'manifest.yaml'


@dataclass
class AdapterManifest:
    """一份适配器清单。字段缺省值保证最小实现也能加载。"""

    name: str
    entry: str
    display_name: str = ''
    description: str = ''
    version: str = '0.0.0'
    builtin: bool = True
    # [{id, label, description}]：同一个适配器支持多种接入方式时在此声明
    connection_modes: list = field(default_factory=list)
    # {inbound: [...], outbound: [...], actions: [...]}
    capabilities: dict = field(default_factory=dict)
    # [{key, label, type, default, options, required, help}]
    config_schema: list = field(default_factory=list)
    # 目录绝对路径（加载实现时用）
    path: str = ''

    @property
    def package(self) -> str:
        """adapt 下的包名（目录名）"""
        return os.path.basename(self.path) if self.path else self.name

    @property
    def module(self) -> str:
        """entry 的模块部分，如 'main'"""
        return self.entry.split(':', 1)[0]

    @property
    def attr(self) -> str:
        """entry 的属性部分，如 'OneBotAdapter'；缺省 create"""
        parts = self.entry.split(':', 1)
        return parts[1] if len(parts) > 1 else 'create'

    @property
    def import_path(self) -> str:
        """完整导入路径，如 'adapt.onebot11.main'"""
        return f'adapt.{self.package}.{self.module}'

    def to_dict(self) -> dict:
        """给 WebUI / API 用的摘要（不含内部路径）"""
        return {
            'name': self.name,
            'display_name': self.display_name or self.name,
            'description': self.description,
            'version': self.version,
            'builtin': self.builtin,
            'connection_modes': self.connection_modes,
            'capabilities': self.capabilities,
            'config_schema': self.config_schema,
        }


def load_manifest(adapter_dir: str) -> AdapterManifest | None:
    """读取一个适配器目录下的 manifest.yaml；缺失或非法返回 None。

    故意不抛异常：一个适配器清单写坏不应该让整个适配器层起不来，
    调用方（registry）会把问题记进日志并跳过该目录。
    """
    path = os.path.join(adapter_dir, MANIFEST_NAME)
    if not os.path.isfile(path):
        return None
    try:
        import yaml

        with open(path, encoding='utf-8') as f:
            data = yaml.safe_load(f)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    name = str(data.get('name') or '').strip()
    entry = str(data.get('entry') or '').strip()
    if not name or not entry:
        return None
    return AdapterManifest(
        name=name,
        entry=entry,
        display_name=str(data.get('display_name') or ''),
        description=str(data.get('description') or ''),
        version=str(data.get('version') or '0.0.0'),
        builtin=bool(data.get('builtin', True)),
        connection_modes=list(data.get('connection_modes') or []),
        capabilities=dict(data.get('capabilities') or {}),
        config_schema=list(data.get('config_schema') or []),
        path=os.path.abspath(adapter_dir),
    )
