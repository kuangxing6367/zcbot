"""适配器层公共类型与基类。

**边界声明（很重要）**：本层不替换驱动 / 传输层。
网络收发（websockets / requests / aiohttp）仍由各适配器自己实现，
`adapt/` 只负责「实例编址 + 生命周期 + 热重载 + 元数据」。
适配器实现仍须满足 `framework.messaging.protocol.ProtocolAdapter` 契约，
因此内核的事件路由、api_caller 解析、契约自检一行都不用改。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import StrEnum

from framework.messaging.protocol import ProtocolAdapter

logger = logging.getLogger('zcbot')


class AdapterStatus(StrEnum):
    """实例状态（与 AstrBot 的 PlatformStatus 对齐，便于前端统一渲染）"""

    PENDING = 'pending'   # 已登记，未启动
    RUNNING = 'running'   # 运行中
    ERROR = 'error'       # 启动/运行出错
    STOPPED = 'stopped'   # 已停止


@dataclass
class AdapterSpec:
    """一个适配器实例的配置。

    配置形态（config.yaml → adapters）：
        adapters:
          - id: qq-main          # 实例唯一 id，WebUI 与 API 按它引用
            type: onebot11       # 对应 adapt/<dir>/manifest.yaml 的 name
            enabled: true
            mode: reverse_ws     # 接入方式，见 manifest.connection_modes
            listen_port: 6830    # 其余键原样交给适配器
    """

    id: str
    type: str
    enabled: bool = True
    mode: str = ''
    config: dict = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: dict, index: int = 0) -> AdapterSpec:
        """从配置项构造；缺 id 时按 type + 序号补一个稳定 id。"""
        if not isinstance(raw, dict):
            raise TypeError('适配器配置项必须是对象')
        type_ = str(raw.get('type') or '').strip()
        if not type_:
            raise ValueError('适配器配置缺少 type')
        iid = str(raw.get('id') or '').strip() or f'{type_}-{index + 1}'
        enabled = raw.get('enabled', raw.get('enable', True))
        rest = {k: v for k, v in raw.items()
                if k not in ('id', 'type', 'enabled', 'enable', 'mode')}
        return cls(id=iid, type=type_, enabled=bool(enabled),
                   mode=str(raw.get('mode') or ''), config=rest)


class AdapterBase(ProtocolAdapter):
    """适配器基类：补齐清单与状态样板，协议方法仍由子类实现。

    继承 ProtocolAdapter 是刻意的——内核既有的多接入端机制（按来源选适配器、
    服务注册表按 adapter_id 汇总）全部复用，不需要新的分发通道。
    """

    # 实例 id（由 manager 注入，作为服务注册与日志的稳定标识）
    adapter_id: str = ''
    # 对应 manifest（manager 注入，WebUI 读能力/表单用）
    manifest = None

    def __init__(self, framework, config: dict = None):
        self.framework = framework
        self.config = dict(config or {})
        self.status = AdapterStatus.PENDING
        self.errors: list[dict] = []

    # ── 状态 ────────────────────────────────────────────────

    def record_error(self, message: str, traceback_str: str = None) -> None:
        """记录一次错误并置为 ERROR（不抛出，避免打断运行循环）"""
        self.errors.append({'message': str(message),
                            'traceback': traceback_str or ''})
        if len(self.errors) > 50:
            del self.errors[:-50]
        self.status = AdapterStatus.ERROR

    def clear_errors(self) -> None:
        self.errors.clear()
        if self.status == AdapterStatus.ERROR:
            self.status = AdapterStatus.RUNNING

    def meta(self) -> dict:
        """元信息：日志上下文 / WebUI 展示用"""
        mf = self.manifest
        return {
            'id': self.adapter_id,
            'type': getattr(mf, 'name', ''),
            'display_name': getattr(mf, 'display_name', '') or getattr(mf, 'name', ''),
            'description': getattr(mf, 'description', ''),
            'version': getattr(mf, 'version', ''),
        }

    def get_stats(self) -> dict:
        """实例统计：WebUI 平台卡片直接消费这个结构"""
        return {
            **self.meta(),
            'status': self.status.value,
            'error_count': len(self.errors),
            'last_error': self.errors[-1] if self.errors else None,
        }
