"""适配器注册表：扫描 adapt/*/manifest.yaml，按 type 动态加载实现。

发现规则（刻意做得很笨）：
  · adapt/ 下的**每个一级子目录**只要带 manifest.yaml 就是一个适配器
  · manifest 里 name 即配置中的 `type`
  · entry 形如 "main:OneBotAdapter"（类）或 "main:create"（工厂函数）

不做插件加载器那套 AST 扫描 / 依赖图：适配器数量少、每个都自带 manifest，
按需 import 即可，也便于热重载时只重载一个包。
"""
from __future__ import annotations

import importlib
import logging
import os

from adapt.manifest import AdapterManifest, load_manifest

logger = logging.getLogger('zcbot')


def adapt_root() -> str:
    """adapt/ 目录绝对路径"""
    return os.path.dirname(os.path.abspath(__file__))


class AdapterRegistry:
    """type → manifest 的注册表；负责把 manifest 的 entry 解析成可调用对象。"""

    def __init__(self, root: str = None):
        self.root = root or adapt_root()
        self._manifests: dict[str, AdapterManifest] = {}

    # ── 发现 ────────────────────────────────────────────────

    def discover(self) -> dict[str, AdapterManifest]:
        """扫描目录并刷新注册表，返回 {type: manifest}。"""
        found: dict[str, AdapterManifest] = {}
        if not os.path.isdir(self.root):
            self._manifests = {}
            return {}
        for name in sorted(os.listdir(self.root)):
            path = os.path.join(self.root, name)
            if not os.path.isdir(path) or name.startswith(('_', '.')):
                continue
            mf = load_manifest(path)
            if mf is None:
                # 没有 manifest 的目录（如 __pycache__）静默跳过；
                # 有 manifest 但写坏的，registry 无从区分，同样跳过，
                # 由 load_manifest 的调用方在需要时报错
                continue
            if mf.name in found:
                logger.warning('adapt: 适配器 type 重复 [%s]，后者覆盖前者（%s）',
                               mf.name, path)
            found[mf.name] = mf
        self._manifests = found
        return dict(found)

    # ── 查询 ────────────────────────────────────────────────

    def get(self, type_: str) -> AdapterManifest | None:
        if not self._manifests:
            self.discover()
        return self._manifests.get(type_)

    def all(self) -> dict[str, AdapterManifest]:
        if not self._manifests:
            self.discover()
        return dict(self._manifests)

    # ── 加载实现 ────────────────────────────────────────────

    def load_factory(self, type_: str):
        """返回适配器的工厂：类或 create(framework, config) 函数。

        找不到 / 导入失败时抛异常——这是配置错误，必须让调用方看见，
        不能静默降级成一个「永远收不到消息」的空适配器。
        """
        mf = self.get(type_)
        if mf is None:
            raise KeyError(f'未知适配器类型: {type_}（adapt/ 下没有对应 manifest）')
        module = importlib.import_module(mf.import_path)
        try:
            return getattr(module, mf.attr)
        except AttributeError as e:
            raise AttributeError(
                f'适配器 {type_} 的 entry "{mf.entry}" 在 '
                f'{mf.import_path} 中不存在') from e

    def reload_module(self, type_: str):
        """热重载实现模块（磁盘上的适配器代码改动后生效）。

        先清掉该适配器包下所有子模块的缓存再重新导入；调用方负责重建实例。
        """
        mf = self.get(type_)
        if mf is None:
            raise KeyError(f'未知适配器类型: {type_}')
        prefix = f'adapt.{mf.package}'
        import sys

        for mod_name in [m for m in sys.modules if m == prefix
                         or m.startswith(prefix + '.')]:
            sys.modules.pop(mod_name, None)
        importlib.invalidate_caches()
        return self.load_factory(type_)
