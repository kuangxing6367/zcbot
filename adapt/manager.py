"""适配器实例管理器：多实例加载 / 单实例热重载 / 状态统计。

为什么需要它（现状痛点）：
  · 现在每个适配器插件都用 `services.register('protocol_adapter', x)` 注册，
    同名键会被后加载者覆盖 —— 多适配器并存时「主适配器」是谁取决于加载顺序；
  · 适配器是核心插件，插件热重载机制**明确不覆盖核心插件**，改配置只能重启；
  · 一个插件 = 一个实例，多账号/多端口只能开多进程。

本管理器把「实例」变成一等公民：
  · 每个实例有稳定 id，注册进服务表用 `adapter:<id>` / `api_caller:<id>`，
    不再抢 `protocol_adapter` 这个单键（内核按来源选适配器的逻辑不受影响）；
  · `reload(id)` = 终止 + 重建，**不重启进程**；
  · `reload_module(id)` 额外清掉模块缓存，改适配器代码也能生效。

配置形态见 `adapt.base.AdapterSpec`。
"""
from __future__ import annotations

import asyncio
import logging
import time
import traceback
import types

from adapt.base import AdapterSpec, AdapterStatus
from adapt.registry import AdapterRegistry

logger = logging.getLogger('zcbot')


class AdapterInstance:
    """一个适配器实例的运行态：配置 + 实现对象 + 状态。"""

    def __init__(self, spec: AdapterSpec, adapter=None):
        self.spec = spec
        self.adapter = adapter
        self.status = AdapterStatus.PENDING
        self.errors: list[dict] = []
        self.started_at: float = 0.0
        self.last_error: str = ''

    @property
    def id(self) -> str:
        return self.spec.id

    def record_error(self, message: str) -> None:
        self.errors.append({'message': str(message), 'at': time.time()})
        if len(self.errors) > 50:
            del self.errors[:-50]
        self.last_error = str(message)
        self.status = AdapterStatus.ERROR

    def stats(self) -> dict:
        mf = getattr(self.adapter, 'manifest', None)
        return {
            'id': self.id,
            'type': self.spec.type,
            'display_name': getattr(mf, 'display_name', '') or self.spec.type,
            'mode': self.spec.mode,
            'enabled': self.spec.enabled,
            'status': self.status.value,
            'started_at': self.started_at or None,
            'error_count': len(self.errors),
            'last_error': self.last_error or None,
        }


class AdapterManager:
    """多实例适配器管理器。线程模型：全部操作在事件循环内串行执行。"""

    def __init__(self, framework, specs: list[AdapterSpec] = None,
                 registry: AdapterRegistry = None):
        self.framework = framework
        self.registry = registry or AdapterRegistry()
        self._instances: dict[str, AdapterInstance] = {}
        self._specs: dict[str, AdapterSpec] = {
            s.id: s for s in (specs or [])}
        self._lock = asyncio.Lock()
        self._primary_id: str | None = None  # 接管 protocol_adapter 单键的实例 id

    # ── 配置 ────────────────────────────────────────────────

    @staticmethod
    def specs_from_config(config: dict) -> list[AdapterSpec]:
        """从 config.yaml 的 `adapters` 段解析实例列表。

        段缺失 / 非列表一律当「没有配置」返回空表——**不会**自动接管
        core_plugins 里的旧适配器，避免升级后行为静默改变。
        """
        raw = (config or {}).get('adapters')
        if not isinstance(raw, list):
            return []
        out = []
        for idx, item in enumerate(raw):
            try:
                out.append(AdapterSpec.from_dict(item, idx))
            except Exception as e:
                logger.warning('adapt: 第 %d 个适配器配置无效，已跳过: %s', idx + 1, e)
        return out

    def set_specs(self, specs: list[AdapterSpec]) -> None:
        self._specs = {s.id: s for s in specs}

    # ── 加载 / 停止 ─────────────────────────────────────────

    async def load_all(self) -> list[AdapterInstance]:
        """加载所有 enabled 实例；单个失败不影响其他实例。"""
        results = []
        for spec in list(self._specs.values()):
            if not spec.enabled:
                continue
            try:
                results.append(await self.load(spec))
            except Exception as e:
                logger.exception('adapt: 实例 [%s] 加载失败: %s', spec.id, e)
        return results

    async def load(self, spec: AdapterSpec) -> AdapterInstance:
        """创建并启动一个实例。已存在同 id 实例时先终止（幂等）。"""
        async with self._lock:
            if spec.id in self._instances:
                await self._terminate_locked(spec.id)
            inst = AdapterInstance(spec)
            self._instances[spec.id] = inst
            try:
                factory = self.registry.load_factory(spec.type)
                adapter = self._instantiate(factory, spec)
                # 注入清单与实例 id：适配器自身日志/状态用得上
                adapter.manifest = self.registry.get(spec.type)
                try:
                    adapter.adapter_id = spec.id
                except Exception as _exc:
                    logger.debug('[adapt] 设置 adapter_id 失败（只读属性？）: %s', _exc)
                # 多实例关键：ServiceRegistry 按 _connection_id() 汇总 _adapters，
                # 而多数适配器的 get_connection_info()['id'] 是固定值（如 'onebot'）。
                # 不覆写的话同类型多实例会互相覆盖，adapter_for_source() 只剩一个。
                # 覆写成实例 id 后，drive 表登记与 _adapters 汇总都按实例隔离，
                # 且仍走既有契约（不碰驱动层）。
                adapter._connection_id = types.MethodType(
                    lambda _self, _iid=spec.id: _iid, adapter)
                inst.adapter = adapter
                self._register_services(inst)
                self._ensure_primary(inst)
                await self._start_adapter(adapter)
                inst.status = AdapterStatus.RUNNING
                inst.started_at = time.time()
                logger.info('adapt: 实例 [%s] (%s/%s) 已启动',
                            spec.id, spec.type, spec.mode or 'default')
            except Exception as e:
                inst.record_error(f'{type(e).__name__}: {e}')
                logger.error('adapt: 实例 [%s] 启动失败: %s\n%s',
                             spec.id, e, traceback.format_exc())
            return inst

    def _instantiate(self, factory, spec: AdapterSpec):
        """工厂可以是类，也可以是 create(framework, config) 函数。"""
        if isinstance(factory, type):
            return factory(self.framework, spec.config)
        return factory(self.framework, spec.config)

    async def _start_adapter(self, adapter) -> None:
        start = getattr(adapter, 'start', None)
        if not callable(start):
            return
        result = start()
        if asyncio.iscoroutine(result):
            await result

    async def terminate(self, instance_id: str) -> bool:
        """停止并移除一个实例。"""
        async with self._lock:
            return await self._terminate_locked(instance_id)

    async def _terminate_locked(self, instance_id: str) -> bool:
        inst = self._instances.pop(instance_id, None)
        if inst is None:
            return False
        self._unregister_services(inst)
        adapter = inst.adapter
        if adapter is not None:
            try:
                stop = getattr(adapter, 'stop', None)
                if callable(stop):
                    result = stop()
                    if asyncio.iscoroutine(result):
                        await result
            except Exception as e:
                logger.warning('adapt: 实例 [%s] 停止异常: %s', instance_id, e)
        inst.status = AdapterStatus.STOPPED
        logger.info('adapt: 实例 [%s] 已停止', instance_id)
        return True

    async def shutdown(self) -> None:
        """停止全部实例（进程退出时调用）"""
        for iid in list(self._instances):
            try:
                await self.terminate(iid)
            except Exception as e:
                logger.warning('adapt: 关闭实例 [%s] 异常: %s', iid, e)

    # ── 热重载 ──────────────────────────────────────────────

    async def reload(self, instance_id: str, spec: AdapterSpec = None) -> AdapterInstance | None:
        """热重载一个实例：终止 → 按（新）配置重建。不重启进程。

        改端口、改 token、改接入方式都走这条路；实例 id 不变，
        因此 WebUI 上的引用与插件里缓存的会话都不会错位。
        """
        new_spec = spec or self._specs.get(instance_id)
        if new_spec is None:
            inst = self._instances.get(instance_id)
            new_spec = inst.spec if inst else None
        if new_spec is None:
            raise KeyError(f'未知适配器实例: {instance_id}')
        self._specs[new_spec.id] = new_spec
        await self.terminate(instance_id)
        if not new_spec.enabled:
            logger.info('adapt: 实例 [%s] 已禁用，不重新加载', instance_id)
            return None
        return await self.load(new_spec)

    async def reload_module(self, instance_id: str) -> AdapterInstance | None:
        """代码级热重载：清掉该适配器包的模块缓存后重建实例。

        适用于「改了 adapt/<type>/ 下的代码」；只影响该 type 的实例。
        """
        inst = self._instances.get(instance_id)
        if inst is None:
            raise KeyError(f'未知适配器实例: {instance_id}')
        type_ = inst.spec.type
        self.registry.reload_module(type_)
        logger.info('adapt: 已重载模块 [%s]，重建实例 [%s]', type_, instance_id)
        return await self.reload(instance_id)

    # ── 服务注册 ────────────────────────────────────────────

    def _register_services(self, inst: AdapterInstance) -> None:
        """按实例 id 注册，避免抢 `protocol_adapter` 单键。

        ServiceRegistry 见到 ProtocolAdapter 会自动收进 `_adapters`（按
        adapter_id 汇总），所以内核按来源选适配器、契约自检、连接页聚合
        这些既有逻辑全部照旧生效。
        """
        svc = getattr(self.framework, 'services', None)
        if svc is None or inst.adapter is None:
            return
        try:
            svc.register(f'adapter:{inst.id}', inst.adapter)
        except Exception as e:
            logger.warning('adapt: 实例 [%s] 注册失败: %s', inst.id, e)
        caller = getattr(inst.adapter, 'api_caller', None)
        if caller is not None:
            try:
                svc.register(f'api_caller:{inst.id}', caller)
            except Exception as e:
                logger.warning('adapt: 实例 [%s] api_caller 注册失败: %s', inst.id, e)

    def _ensure_primary(self, inst: AdapterInstance) -> None:
        """主适配器兜底：核心大量路径读 services['protocol_adapter'] 单键。

        新层按 adapter:<id> 注册以支持多实例，但若用户只配新层、没启用旧
        core_plugins 适配器，单键空着会让 ctx.api()/terminal/主动发送失效。
        这里在单键未被占用时让第一个实例接管；旧层已注册则不覆盖（保持兼容）。
        """
        svc = getattr(self.framework, 'services', None)
        if svc is None or inst.adapter is None:
            return
        if not svc.has('protocol_adapter'):
            svc.register('protocol_adapter', inst.adapter)
            self._primary_id = inst.id
            logger.info('adapt: 实例 [%s] 接管主适配器单键（旧层未占用）', inst.id)
        if not svc.has('api_caller') and getattr(inst.adapter, 'api_caller', None) is not None:
            svc.register('api_caller', inst.adapter.api_caller)

    def _unregister_services(self, inst: AdapterInstance) -> None:
        svc = getattr(self.framework, 'services', None)
        if svc is None:
            return
        for name in (f'adapter:{inst.id}', f'api_caller:{inst.id}'):
            try:
                svc.remove(name)
            except Exception as e:
                logger.debug('adapt: 注销 %s 失败: %s', name, e)
        # 被移除的是当前主适配器：把单键让给仍在运行的下一个实例，
        # 避免停掉主实例后 ctx.api()/主动发送指向已断开的对象。
        if getattr(self, '_primary_id', None) == inst.id:
            svc.remove('protocol_adapter')
            self._primary_id = None
            for other_id, other in self._instances.items():
                if other_id == inst.id or other.status != AdapterStatus.RUNNING:
                    continue
                if other.adapter is not None:
                    svc.register('protocol_adapter', other.adapter)
                    self._primary_id = other_id
                    logger.info('adapt: 主适配器切换到实例 [%s]', other_id)
                    break

    # ── 查询 ────────────────────────────────────────────────

    def get(self, instance_id: str) -> AdapterInstance | None:
        return self._instances.get(instance_id)

    def adapter(self, instance_id: str):
        inst = self._instances.get(instance_id)
        return inst.adapter if inst else None

    def list(self) -> list[dict]:
        return [inst.stats() for inst in self._instances.values()]

    def stats(self) -> dict:
        items = self.list()
        return {
            'total': len(items),
            'running': sum(1 for i in items if i['status'] == 'running'),
            'error': sum(1 for i in items if i['status'] == 'error'),
            'instances': items,
            # 可用类型：WebUI「新增实例」下拉框直接用
            'available': [mf.to_dict()
                          for mf in self.registry.all().values()],
        }


def bootstrap(framework, config: dict = None) -> AdapterManager | None:
    """按配置启动适配器层；`adapters` 段为空时返回 None（零行为改变）。

    刻意不自动接管 core_plugins 里的旧适配器插件：
    升级后行为必须可预期，迁移由用户显式配置 `adapters:` 完成。
    """
    cfg = config if config is not None else getattr(framework, 'config', {}) or {}
    specs = AdapterManager.specs_from_config(cfg)
    if not specs:
        return None
    return AdapterManager(framework, specs)
