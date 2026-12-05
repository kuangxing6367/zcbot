"""适配器实例管理 API：对齐 AstrBot「一屏管所有平台」。

路由（均需认证，实例增删改需超管）：
  GET    /api/adapters             实例列表 + 可用类型（manifest 渲染表单用）
  POST   /api/adapters             新增实例（写 adapters 段 + 即时 load）
  PUT    /api/adapters/<id>        改配置热重载（reload）；body.code=true 走代码级重载
  DELETE /api/adapters/<id>        停止并移除实例

所有异步操作投递到框架主事件循环，绝不在 Flask 请求线程里直接跑协程。
config.adapters 段缺失时 GET 返回空实例表 + 可用类型，不创建管理器（零行为改变）。
"""
import asyncio
import logging

from flask import jsonify, request

logger = logging.getLogger('zcbot')


def register(ctx):
    app = ctx.app
    framework = ctx.framework
    require_auth = ctx.require_auth
    require_super = ctx.require_super
    audit_log = ctx.audit_log
    _read_yaml_section = ctx._read_yaml_section
    _update_yaml_section = ctx._update_yaml_section

    def _run(coro, timeout=20):
        """把协程投递到主循环并同步等待结果（Flask 线程调用）。"""
        loop = getattr(framework, 'loop', None)
        if loop is not None and loop.is_running():
            try:
                return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=timeout)
            except Exception as e:
                return {'ok': False, 'error': str(e)}
        try:
            return asyncio.run(coro)
        except Exception as e:
            return {'ok': False, 'error': str(e)}

    def _read_specs() -> list:
        """从磁盘读 adapters 段（权威来源，与进程内管理器解耦）。"""
        try:
            raw = _read_yaml_section('adapters')
        except Exception:
            raw = None
        if isinstance(raw, list):
            return raw
        if isinstance(raw, dict):
            return list(raw.values())
        return []

    def _write_specs(specs: list) -> bool:
        try:
            return bool(_update_yaml_section('adapters', specs))
        except Exception as e:
            logger.warning('adapters 段写回失败: %s', e)
            return False

    @app.route('/api/adapters', methods=['GET'])
    @require_auth
    def get_adapters():
        mgr = getattr(framework, 'adapter_manager', None)
        stats = mgr.stats() if mgr is not None else {
            'total': 0, 'running': 0, 'error': 0, 'instances': [],
        }
        # 可用类型始终可读（即便管理器未创建），供前端渲染「新增」表单
        if 'available' not in stats:
            try:
                from adapt.registry import AdapterRegistry
                registry = mgr.registry if mgr is not None else AdapterRegistry()
                stats['available'] = [mf.to_dict()
                                      for mf in registry.all().values()]
            except Exception as e:
                logger.debug('读取适配器清单失败: %s', e)
                stats['available'] = []
        stats['configured'] = _read_specs()
        return jsonify({'code': 0, 'data': stats})

    @app.route('/api/adapters', methods=['POST'])
    @require_super
    def create_adapter():
        payload = request.get_json(silent=True) or {}
        spec = dict(payload)
        # 兼容两种请求体：扁平 `{type, listen_port: 6830}` 与
        # `{type, config: {listen_port: 6830}}`。内部与 YAML 一律扁平存储——
        # AdapterSpec.from_dict 会把非 identity 键全部当配置，
        # 留着嵌套的 config 会在每次读写后多套一层。
        inner = spec.pop('config', None)
        if isinstance(inner, dict):
            spec.update(inner)
        type_ = str(spec.get('type') or '').strip()
        if not type_:
            return jsonify({'code': 400, 'msg': '缺少 type'}), 400
        specs = _read_specs()
        iid = str(spec.get('id') or '').strip() or f'{type_}-{len(specs) + 1}'
        if any(str(s.get('id')) == iid for s in specs if isinstance(s, dict)):
            return jsonify({'code': 409, 'msg': f'实例 id 已存在: {iid}'}), 409
        spec['id'] = iid
        specs.append(spec)
        if not _write_specs(specs):
            return jsonify({'code': 500, 'msg': '配置写回失败'}), 500
        admin = request.admin
        audit_log(admin['id'], admin['username'], 'adapter_create', 'adapter', iid)

        # 即时生效：主循环里创建/重建管理器并加载该实例
        async def _apply():
            from adapt.manager import AdapterManager
            mgr = getattr(framework, 'adapter_manager', None)
            if mgr is None:
                mgr = AdapterManager(framework)
                framework.adapter_manager = mgr
            from adapt.base import AdapterSpec
            try:
                parsed = AdapterSpec.from_dict(spec, len(specs) - 1)
            except Exception as e:
                return {'ok': False, 'error': str(e)}
            mgr._specs[parsed.id] = parsed
            inst = await mgr.load(parsed)
            return {'ok': inst.status.value != 'error', 'status': inst.status.value,
                    'error': inst.last_error or None}

        result = _run(_apply())
        return jsonify({'code': 0 if result.get('ok') else 500,
                        'data': result, 'msg': result.get('error') or ''})

    @app.route('/api/adapters/<iid>', methods=['PUT'])
    @require_super
    def reload_adapter(iid):
        mgr = getattr(framework, 'adapter_manager', None)
        if mgr is None or mgr.get(iid) is None:
            return jsonify({'code': 404, 'msg': f'实例未运行: {iid}'}), 404
        payload = request.get_json(silent=True) or {}
        code_reload = bool(payload.get('code'))
        admin = request.admin

        async def _apply():
            if code_reload:
                inst = await mgr.reload_module(iid)
            else:
                new_spec = None
                if payload:
                    from adapt.base import AdapterSpec
                    cur = mgr._specs[iid]
                    # 扁平合并：当前配置打底 → identity 字段 → 本次改动。
                    # 不能直接拿 cur.__dict__ 合并：它带一个 config 子字典，
                    # from_dict 会把它当成配置键 `config` 塞进新 config，
                    # 于是每次 PUT 都多套一层、旧值还留在里面。
                    flat = {**dict(cur.config), 'id': cur.id, 'type': cur.type,
                            'enabled': cur.enabled, 'mode': cur.mode}
                    # id / type 是主键与协议身份，改它们等于换一个实例，
                    # 这里一律忽略，避免 _specs 里留下孤立旧键。
                    for k, v in payload.items():
                        if k in ('code', 'id', 'type'):
                            continue
                        if k == 'config' and isinstance(v, dict):
                            flat.update(v)
                        else:
                            flat[k] = v
                    try:
                        new_spec = AdapterSpec.from_dict(flat)
                    except Exception as e:
                        return {'ok': False, 'error': str(e)}
                inst = await mgr.reload(iid, new_spec)
            if inst is None:
                return {'ok': True, 'status': 'disabled'}
            return {'ok': inst.status.value != 'error', 'status': inst.status.value,
                    'error': inst.last_error or None}

        result = _run(_apply())
        audit_log(admin['id'], admin['username'],
                  'adapter_reload_code' if code_reload else 'adapter_reload',
                  'adapter', iid)
        return jsonify({'code': 0 if result.get('ok') else 500,
                        'data': result, 'msg': result.get('error') or ''})

    @app.route('/api/adapters/<iid>', methods=['DELETE'])
    @require_super
    def delete_adapter(iid):
        specs = _read_specs()
        kept = [s for s in specs if str(s.get('id')) != iid]
        if len(kept) == len(specs):
            return jsonify({'code': 404, 'msg': f'实例不存在: {iid}'}), 404
        if not _write_specs(kept):
            return jsonify({'code': 500, 'msg': '配置写回失败'}), 500
        admin = request.admin
        audit_log(admin['id'], admin['username'], 'adapter_delete', 'adapter', iid)

        async def _apply():
            mgr = getattr(framework, 'adapter_manager', None)
            if mgr is None:
                return {'ok': True}
            ok = await mgr.terminate(iid)
            mgr._specs.pop(iid, None)
            return {'ok': True, 'stopped': ok}

        result = _run(_apply())
        return jsonify({'code': 0, 'data': result})
