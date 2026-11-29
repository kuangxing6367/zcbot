"""
系统配置 / 接入端连接 / 运行状态 / config.yaml 分组读写
"""
import json
import logging
import os
import re
import sys
import threading
import time

import yaml
from flask import jsonify, request

logger = logging.getLogger('zcbot')

# GET /api/config/yaml 与 GET /api/connection 此前只要求登录：任意 admin（含
# 低权限 API Key）都能拿到 access_token / DB 密码 / api_key，等于绕过 files.py
# 的超级管理员限制。普通管理员仍要能看配置页，故按字段脱敏而不是整接口收紧。
_SENSITIVE_KEY = re.compile(
    r'(pass(word|wd)?|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|'
    r'credential|jwt|cookie|dsn|auth[_-]?key)', re.IGNORECASE)
# token_timeout / secret_length 之类是普通数值，不能当凭据打码
_SAFE_KEY_HINT = re.compile(
    r'(timeout|expire|ttl|interval|count|limit|enabled|length|size|level|'
    r'bits|_bits|_len)', re.IGNORECASE)
_MASK = '***'
# 配置段 PUT 的读-改-写必须串行（审计 D-14-2）：两个并发 PUT 会互相覆盖
_CONFIG_WRITE_LOCK = threading.RLock()


def _mask_sensitive(value):
    """递归脱敏：只替换「敏感键名 + 标量值」，容器继续下钻。"""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            is_secret = (isinstance(k, str) and _SENSITIVE_KEY.search(k)
                         and not _SAFE_KEY_HINT.search(k))
            if is_secret and not isinstance(v, (dict, list, tuple)):
                out[k] = v if v in (None, '', _MASK) else _MASK
            else:
                out[k] = _mask_sensitive(v)
        return out
    if isinstance(value, list):
        return [_mask_sensitive(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_mask_sensitive(v) for v in value)
    return value


def _is_super() -> bool:
    return (getattr(request, 'admin', None) or {}).get('role') == 'super'


def _strip_masks(values):
    """PUT 回写时剔除脱敏占位符，递归处理嵌套结构。

    GET 侧 _mask_sensitive 是递归的，旧实现只过滤顶层：onebot.instances[].
    access_token 这类嵌套凭据的 '***' 会被原样写回，重启后认证失败（审计 D-14-1）。
    """
    if isinstance(values, dict):
        return {k: _strip_masks(v) for k, v in values.items() if v != _MASK}
    if isinstance(values, list):
        return [_strip_masks(v) for v in values if v != _MASK]
    if isinstance(values, tuple):
        return tuple(_strip_masks(v) for v in values if v != _MASK)
    return values


def register(ctx):
    app = ctx.app
    framework = ctx.framework
    db = ctx.db
    require_auth = ctx.require_auth
    require_super = ctx.require_super
    audit_log = ctx.audit_log
    _read_yaml_section = ctx._read_yaml_section
    _update_yaml_section = ctx._update_yaml_section
    _yaml_config_path = ctx._yaml_config_path

    # ---- 系统配置 ----

    @app.route('/api/config', methods=['GET'])
    @require_auth
    def list_config():
        """获取系统配置（敏感键一律 ***，超管也一样）"""
        try:
            rows = db.query("SELECT config_key, config_value, description, updated_by FROM system_config")
            for row in rows:
                key = str(row.get('config_key') or '')
                value = row.get('config_value')
                if (_SENSITIVE_KEY.search(key) and not _SAFE_KEY_HINT.search(key)
                        and value not in (None, '', _MASK)):
                    row['config_value'] = _MASK
            return jsonify({'code': 0, 'data': rows})
        except Exception as e:
            logger.error(f"list_config 内部错误: {e}")
            return jsonify({'code': 500, 'msg': '服务器内部错误'}), 500

    @app.route('/api/config/<key>', methods=['PUT'])
    @require_super
    def update_config(key):
        """更新系统配置（仅超级管理员）"""
        admin = request.admin
        data = request.get_json(silent=True) or {}
        value = data.get('value')

        if value is None:
            return jsonify({'code': 400, 'msg': '缺少 value'}), 400

        try:
            db.execute(
                "UPDATE system_config SET config_value = %s, updated_by = %s WHERE config_key = %s",
                (json.dumps(value, ensure_ascii=False), admin['username'], key)
            )
            audit_log(admin['id'], admin['username'], 'update_config', 'config', key, {'value': value})
            return jsonify({'code': 0, 'msg': '配置已更新'})
        except Exception as e:
            logger.error(f"update_config 内部错误: {e}")
            return jsonify({'code': 500, 'msg': '服务器内部错误'}), 500

    # ---- 接入端连接设置（协议中立，由适配器 get_connection_info 自描述）----

    def _collect_connection_adapters() -> list:
        """汇总全部已注册接入端的连接描述 + 实时状态"""
        services = framework.services
        adapters = getattr(services, 'protocol_adapters', None)
        adapters = adapters() if callable(adapters) else {}
        if not adapters:
            primary = services.get('protocol_adapter')
            if primary is not None:
                try:
                    adapters = {primary._connection_id(): primary}
                except Exception as _exc:
                    logger.debug('[_collect_connection_adapters] 捕获异常后按降级路径继续: %s', _exc)
                    adapters = {}
        out = []
        for aid, adapter in adapters.items():
            try:
                meta = adapter.get_connection_info()
            except Exception as _exc:
                logger.debug('[_collect_connection_adapters] 捕获异常后按降级路径继续: %s', _exc)
                meta = None
            if not isinstance(meta, dict):
                continue
            section = str(meta.get('config_section') or '')
            cfg = {}
            if section:
                cfg = dict(_read_yaml_section(section) or (framework.config.get(section) or {}))
            try:
                bots = adapter.get_connected_bots() or []
            except Exception as _exc:
                logger.debug('[_collect_connection_adapters] 捕获异常后按降级路径继续: %s', _exc)
                bots = []
            status = {'connected_bots': bots, 'total': len(bots)}
            extra = meta.get('status_extra')
            if isinstance(extra, dict):
                status.update(extra)
            fields = meta.get('fields') or []
            out.append({
                'id': str(meta.get('id') or aid),
                'name': str(meta.get('name') or aid),
                'config_section': section,
                'config': cfg,
                'fields': fields,
                'restart_keys': list(meta.get('restart_keys') or
                                     [f.get('key') for f in fields
                                      if isinstance(f, dict) and f.get('type') == 'number'][:1]),
                'endpoint_hint': meta.get('endpoint_hint'),
                'guide': meta.get('guide'),
                'status': status,
            })
        return out

    @app.route('/api/connection', methods=['GET'])
    @require_auth
    def get_connection():
        """获取全部接入端的连接配置与实时状态（由适配器自描述）"""
        adapters = _collect_connection_adapters()
        # 兼容旧 WebUI：扁平取主接入端
        primary = adapters[0] if adapters else {
            'config': {}, 'status': {'connected_bots': [], 'total': 0},
        }
        # 一律脱敏（含超管）：凭据只进不出，要改就填新值覆盖。
        masked = True
        adapters = _mask_sensitive(adapters)
        primary_config = _mask_sensitive(primary.get('config') or {})
        return jsonify({'code': 0, 'data': {
            'adapters': adapters,
            'config': primary_config,
            'status': primary.get('status') or {'connected_bots': [], 'total': 0},
            'masked': masked,
        }})

    @app.route('/api/connection', methods=['PUT'])
    @require_super
    def update_connection():
        """更新接入端连接配置（body.adapter 指定接入端，缺省取第一个）"""
        admin = request.admin
        data = request.get_json(silent=True) or {}
        adapter_id = data.get('adapter')
        adapters = _collect_connection_adapters()
        target = None
        if adapter_id:
            target = next((a for a in adapters if a['id'] == adapter_id), None)
            if target is None:
                return jsonify({'code': 404, 'msg': f'未知接入端: {adapter_id}'}), 404
        else:
            target = adapters[0] if adapters else None
        if not target or not target.get('config_section'):
            return jsonify({'code': 400, 'msg': '当前无接入端可配置'}), 400

        section = target['config_section']
        field_keys = [f.get('key') for f in (target.get('fields') or [])
                      if isinstance(f, dict) and f.get('key')]
        if not field_keys:
            return jsonify({'code': 400, 'msg': '该接入端未声明可编辑字段'}), 400

        payload = data.get('data') if isinstance(data.get('data'), dict) else data
        allowed = {k: payload[k] for k in field_keys if k in payload}
        # 兼容旧客户端：直接平铺字段
        if not allowed and not payload.get('data'):
            allowed = {k: data[k] for k in field_keys if k in data}
        allowed = _strip_masks(allowed)
        if not allowed:
            return jsonify({'code': 400, 'msg': '没有可更新的字段（脱敏占位符已忽略）'}), 400
        if 'listen_port' in allowed:
            try:
                allowed['listen_port'] = int(allowed['listen_port'])
            except (TypeError, ValueError):
                return jsonify({'code': 400, 'msg': 'listen_port 必须是整数'}), 400
        # 多实例：只接受「对象列表」，端口逐项校验；空列表表示回退单实例
        if 'instances' in allowed:
            inst = allowed['instances']
            if inst in (None, '', []):
                allowed['instances'] = []
            elif not isinstance(inst, list) or any(not isinstance(x, dict) for x in inst):
                return jsonify({'code': 400, 'msg': 'instances 必须是对象列表'}), 400
            else:
                cleaned = []
                for i, item in enumerate(inst, 1):
                    row = {}
                    for k in ('listen_host', 'access_token', 'bot_name_prefix'):
                        if item.get(k) not in (None, ''):
                            row[k] = str(item[k]).strip()
                    port = item.get('listen_port')
                    if port not in (None, ''):
                        try:
                            port = int(port)
                        except (TypeError, ValueError):
                            return jsonify({'code': 400,
                                            'msg': f'第 {i} 个实例的 listen_port 必须是整数'}), 400
                        if not 1 <= port <= 65535:
                            return jsonify({'code': 400,
                                            'msg': f'第 {i} 个实例的 listen_port 超出 1..65535'}), 400
                        row['listen_port'] = port
                    if row:
                        cleaned.append(row)
                allowed['instances'] = cleaned
        if 'ssl_enabled' in allowed:
            v = allowed['ssl_enabled']
            allowed['ssl_enabled'] = v if isinstance(v, bool) else str(v).lower() in ('1', 'true', 'yes', 'on')
        for k in ('wss_cert', 'wss_key'):
            if k in allowed and allowed[k] is not None:
                allowed[k] = str(allowed[k]).strip()

        # 只传本次改动：段内其他键由 _update_yaml_section 在锁内从磁盘重读后合并，
        # 避免并发写同一段时把调用前读到的旧值写回去（审计 R10-P1）。
        if not _update_yaml_section(section, allowed):
            return jsonify({'code': 500, 'msg': '写入 config.yaml 失败'}), 500

        # 同步内存配置（端口/监听地址改动需重启生效，access_token 立即生效）
        framework.config.setdefault(section, {}).update(allowed)
        restart_keys = set(target.get('restart_keys') or [])
        needs_restart = [k for k in allowed if k in restart_keys]

        audit_log(admin['id'], admin['username'], 'update_connection', 'config', section, allowed)
        msg = '连接配置已保存'
        if needs_restart:
            msg += '，标注「需重启」的字段改动需重启框架后生效'
        return jsonify({'code': 0, 'msg': msg, 'data': {'needs_restart': needs_restart}})

    # ---- 运行状态 ----

    @app.route('/api/runtime/stats', methods=['GET'])
    @require_auth
    def runtime_stats():
        """进程/系统运行状态（WebUI 实时轮询）"""
        import psutil  # 延迟导入，避免拖慢框架启动
        try:
            proc = psutil.Process(os.getpid())
            mem = psutil.virtual_memory()
            boot = proc.create_time()
            uptime = max(0, int(time.time() - boot))
            bots = []
            try:
                primary = framework.services.primary_adapter() \
                    if hasattr(framework.services, 'primary_adapter') else None
                if primary is None:
                    primary = framework.services.get('protocol_adapter')
                if primary is not None and hasattr(primary, 'get_connected_bots'):
                    bots = primary.get_connected_bots() or []
            except Exception as _exc:
                logger.debug('[runtime_stats] 捕获异常后按降级路径继续: %s', _exc)
                bots = []
            db_type = framework.config.get('database', {}).get('type', 'unknown')

            # 健康快照 / 事件缓冲 / 请求计数：与 /readyz、/metrics 同源（observability 模块）
            health = {}
            buffer_stats = {}
            req_counts = []
            outbound = {}
            try:
                from framework.api import observability as _obs
                health = _obs.snapshot(framework)
                req_counts = _obs.request_counts(limit=10)
                outbound = _obs.outbound_stats()
                buf = getattr(framework, '_event_buffer', None)
                if buf is not None and hasattr(buf, 'stats'):
                    buffer_stats = buf.stats() or {}
            except Exception as e:
                logger.debug(f"运行状态附加指标不可用: {e}")

            # 插件内存占用（已加载插件）
            # 定时任务与事件循环健康：两个最容易「静默故障」的面
            scheduler_stats = {}
            loop_health = {}
            try:
                sch = getattr(framework, 'scheduler', None)
                if sch is not None and hasattr(sch, 'stats'):
                    scheduler_stats = sch.stats() or {}
                from framework.core.loop_watchdog import watchdog as _wd
                loop_health = _wd.stats() or {}
            except Exception as e:
                logger.debug(f"调度/循环指标不可用: {e}")

            plugin_mem = {}
            try:
                for pname, mod in framework.plugin_loader.get_loaded_plugins().items():
                    try:
                        plugin_mem[pname] = round(
                            psutil.Process(os.getpid()).memory_info().rss / 1024 / 1024, 1)
                    except Exception as _exc:
                        logger.debug('[runtime_stats] 捕获异常后按降级路径继续: %s', _exc)
            except Exception as _exc:
                logger.debug('[runtime_stats] 捕获异常后按降级路径继续: %s', _exc)

            return jsonify({'code': 0, 'data': {
                'cpu_percent': round(psutil.cpu_percent(interval=None) or 0, 1),
                'memory': {
                    'used_mb': round(mem.used / 1024 / 1024, 1),
                    'total_mb': round(mem.total / 1024 / 1024, 1),
                    'percent': round(mem.percent, 1),
                },
                'process_memory_mb': round(proc.memory_info().rss / 1024 / 1024, 1),
                'threads': proc.num_threads(),
                'uptime_seconds': uptime,
                'python_version': sys.version.split()[0],
                'db_type': db_type,
                'ws': {'connected': len(bots), 'bots': bots},
                'health': health,
                'event_buffer': buffer_stats,
                'requests': req_counts,
                'outbound': outbound,
                'scheduler': scheduler_stats,
                'event_loop': loop_health,
                'db_degraded': bool(getattr(framework, 'db_degraded', False)),
                'db_schema_incomplete': list(
                    getattr(framework, 'schema_incomplete', None) or []),
            }})
        except Exception as e:
            logger.error(f"获取运行状态失败: {e}")
            return jsonify({'code': 500, 'msg': '服务器内部错误'}), 500

    # ---- 系统配置（config.yaml 分组读写）----

    # 与 config.yaml 默认模板的顶层段保持一致（第 7 轮补齐此前面板改不了的段）；
    # 官方插件私有段由 _yaml_sections() 从 list_core_plugins_state() 动态补充。
    _YAML_SECTIONS = (
        'database', 'onebot', 'web', 'ssl', 'plugin', 'log', 'system',
        'security', 'framework', 'observability', 'reliability', 'outbound',
        'scheduler', 'startup', 'memory', 'dependencies',
        'dual_process', 'language', 'terminal', 'console', 'event_queue',
        'multi_platform', 'github_proxy', 'http_api', 'http_inject',
    )

    def _yaml_sections():
        """面板允许读写的 config.yaml 段 = 固定部署段 + 各官方插件的配置段。

        官方插件的配置块写在 core_plugins.yaml，启动时由 load_config 合并进
        主配置的同名段，且 config.yaml 的值优先（见 framework/config.py）。
        如果这里不放行这些段，就会出现「配置项存在、面板改不了」——
        用户只能去手改 yaml，而面板看起来一切正常。
        """
        base = tuple(_YAML_SECTIONS)
        try:
            from framework.config import list_core_plugins_state
            extra = {it['section'] for it in list_core_plugins_state()}
        except Exception as _exc:
            logger.warning('官方插件配置段发现失败，面板可能无法保存这些段: %s', _exc)
            extra = set()
        return base + tuple(sorted(extra - set(base)))

    def _merged_core_sections(doc):
        """把官方插件段的生效值补进 config.yaml 的 doc。

        config.yaml 里通常没有 image_renderer 这类段（它们来自
        core_plugins.yaml）。面板看不到这些段就等于改不了，所以用合并后的
        内存配置补齐；enabled 不补——它的唯一权威是 core_plugins.yaml，
        混进 config.yaml 只会变成改一处不生效的另一处。
        写回时这些键会落到 config.yaml，从此它以覆盖方身份生效。
        """
        try:
            from framework.config import get_config, list_core_plugins_state
            full = get_config() or {}
            for item in list_core_plugins_state():
                sec = item['section']
                blk = full.get(sec)
                if not isinstance(blk, dict):
                    continue
                vals = {k: v for k, v in blk.items() if k != 'enabled'}
                if not vals:
                    continue
                cur = doc.get(sec)
                merged = dict(vals)
                if isinstance(cur, dict):
                    merged.update(cur)      # config.yaml 已有值优先
                doc[sec] = merged
        except Exception as e:
            logger.warning(f"补充官方插件配置段失败（面板展示可能不完整）: {e}")
        return doc

    @app.route('/api/config/yaml', methods=['GET'])
    @require_auth
    def get_yaml_config():
        """读取 config.yaml（凭据一律脱敏，超管也一样）"""
        path = _yaml_config_path()
        if not os.path.isfile(path):
            return jsonify({'code': 404, 'msg': 'config.yaml 不存在'}), 404
        try:
            with open(path, 'r', encoding='utf-8') as f:
                doc = yaml.safe_load(f) or {}
            doc = _merged_core_sections(doc)
            # 落盘是密文：超管看明文需要先解密；普通管理员随后仍会被脱敏。
            try:
                from framework import secretbox
                secretbox.decrypt_config_secrets(doc)
            except Exception as exc:
                logger.warning(f"配置页凭据解密失败（按原值显示）: {exc}")
            # 一律脱敏（含超管），见 docs/速查/安全加固.md「配置读取口径」
            masked = True
            doc = _mask_sensitive(doc)
            return jsonify({'code': 0, 'data': doc, 'masked': masked})
        except Exception as e:
            logger.error(f"get_yaml_config 内部错误: {e}")
            return jsonify({'code': 500, 'msg': '服务器内部错误'}), 500

    @app.route('/api/config/yaml/<section>', methods=['PUT'])
    @require_super
    def update_yaml_config(section):
        """分组更新 config.yaml（合并更新，保留未提交字段）"""
        admin = request.admin
        allowed = _yaml_sections()
        if section not in allowed:
            return jsonify({'code': 400, 'msg': f'非法配置段，可选: {", ".join(allowed)}'}), 400

        data = request.get_json(silent=True) or {}
        raw_values = data.get('data')
        if not isinstance(raw_values, dict) or not raw_values:
            return jsonify({'code': 400, 'msg': 'data 必须是非空对象'}), 400
        values = _strip_masks(raw_values)
        if not values:
            # 前端把脱敏页整表单回传时，不能把 '***' 写成真配置
            return jsonify({'code': 0, 'msg': '无字段需要更新（脱敏占位符已忽略）',
                            'data': {'notes': [], 'restart_required': False}})

        with _CONFIG_WRITE_LOCK:
            merged = dict(_read_yaml_section(section))
            merged.update(values)
            # 写盘前按与启动相同的规则校验：面板不能写入下次启动会被
            # ConfigValidationError 拒绝的键/值（例如未声明的 security.rate_limit）。
            try:
                from framework.config import validate_config
                issues = validate_config({section: merged})
            except Exception as e:
                logger.error(f"配置写盘前校验失败: {e}")
                return jsonify({'code': 500, 'msg': '配置校验内部错误，未写入文件'}), 500
            errors = [i for i in issues if getattr(i, 'level', 'warning') == 'error']
            if errors:
                return jsonify({'code': 400, 'msg': '配置校验失败，未写入文件：'
                                                   + '；'.join(str(i) for i in errors[:3])}), 400
            # merged 仅用于写盘前校验；落盘只传本次改动，合并由写锁内的
            # _update_yaml_section 重做，防止并发 PUT 互相吞掉对方字段。
            if not _update_yaml_section(section, values):
                return jsonify({'code': 500, 'msg': '写入 config.yaml 失败'}), 500

        # 写盘成功后再应用到运行中的框架（内存配置 + 运行时副作用），并回报哪些字段即时生效
        from framework import hotapply
        applied = hotapply.apply_section(framework, section, values)

        # 审计日志不能把刚提交的 token 原文写进库
        audit_log(admin['id'], admin['username'], 'update_yaml_config', 'config',
                  section, _mask_sensitive(values))
        msg = f'配置段 [{section}] 已保存'
        if applied.get('notes'):
            msg += '，' + '；'.join(applied['notes'])
        if applied.get('restart_required'):
            reason = applied.get('restart_reason') or '重启后生效'
            msg += f'；{reason}'
        return jsonify({'code': 0, 'msg': msg, 'data': applied})

    # ---- 核心插件配置（core_plugins.yaml ↔ core_config 表）----

    @app.route('/api/config/core', methods=['GET'])
    @require_auth
    def list_core_config():
        """核心插件配置（带数据库 id / 同步时间；敏感值一律 ***）"""
        from framework import core_config_sync as ccs
        try:
            rows = ccs.get_config_for_api(db, masked=True)
            return jsonify({'code': 0, 'data': rows, 'masked': True})
        except Exception as e:
            logger.error(f"list_core_config 内部错误: {e}")
            return jsonify({'code': 500, 'msg': '服务器内部错误'}), 500

    @app.route('/api/config/core/<plugin>/<key>', methods=['PUT'])
    @require_super
    def update_core_config(plugin, key):
        """面板改核心插件配置：写库（敏感值加密）+ 回写 core_plugins.yaml"""
        from framework import core_config_sync as ccs
        admin = request.admin
        data = request.get_json(silent=True) or {}
        if 'value' not in data:
            return jsonify({'code': 400, 'msg': '缺少 value'}), 400
        value = data.get('value')
        if value == ccs.MASK:
            return jsonify({'code': 0, 'msg': '脱敏占位符已忽略，未做修改'})
        if not ccs.update_from_panel(db, _core_plugins_yaml(), plugin, key, value):
            return jsonify({'code': 500, 'msg': '写入核心插件配置失败'}), 500
        audit_log(admin['id'], admin['username'], 'update_core_config', 'config',
                  f'{plugin}.{key}', {'value': ccs.MASK if ccs._is_secret(key) else value})
        return jsonify({'code': 0, 'msg': f'[{plugin}.{key}] 已保存（文件与数据库已同步）'})

    def _core_plugins_yaml():
        from framework.paths import core_plugins_yaml_path
        return core_plugins_yaml_path()

    # ---- 内存黑匣子调试接口 ----
    from framework.blackbox import clear as bb_clear
    from framework.blackbox import get_frames
    from framework.blackbox import stats as bb_stats

    @app.route('/api/debug/blackbox', methods=['GET'])
    @require_auth
    def debug_blackbox():
        """导出内存黑匣子现场。

        - 不带参数：返回最近 N 帧（事件流转/路由命中/插件加载）。
        - ?event_id=<id>：返回该事件的完整事件流链路（按时间排序，含每步 step 编号）。
        - ?recent=1：返回最近出现过的事件 id 列表，及其「卡在第几步」摘要（stuck_at），
          便于一眼看出哪些事件未正常走完（停在某个阶段）。
        """
        try:
            from framework.blackbox import get_event_trace, stuck_at
            from framework.blackbox import recent_event_ids as bb_recent
            event_id = request.args.get('event_id')
            if event_id:
                trace = get_event_trace(event_id)
                for f in trace:
                    f['ts'] = time.strftime('%H:%M:%S', time.localtime(f.get('t', 0)))
                return jsonify({'code': 0, 'data': {
                    'event_id': event_id,
                    'trace': trace,
                    'stuck_at': stuck_at(event_id),
                }})
            if request.args.get('recent', type=int):
                recents = []
                for eid in bb_recent(limit=30):
                    s = stuck_at(eid)
                    recents.append({
                        'event_id': eid,
                        'stuck_at': s,                 # None=已走完；否则卡在该步
                        'steps': len(get_event_trace(eid)),
                    })
                return jsonify({'code': 0, 'data': {
                    'stats': bb_stats(), 'recent_events': recents}})
            limit = request.args.get('limit', type=int) or 200
            frames = get_frames(limit=limit)
            for f in frames:
                f['ts'] = time.strftime('%H:%M:%S', time.localtime(f.get('t', 0)))
            return jsonify({'code': 0, 'data': {'stats': bb_stats(), 'frames': frames}})
        except Exception as e:
            logger.error(f"debug_blackbox 内部错误: {e}")
            return jsonify({'code': 500, 'msg': '服务器内部错误'}), 500

    @app.route('/api/debug/blackbox/clear', methods=['POST'])
    @require_super
    def debug_blackbox_clear():
        """清空内存黑匣子（仅超级管理员）"""
        try:
            bb_clear()
            return jsonify({'code': 0, 'msg': '内存黑匣子已清空'})
        except Exception as e:
            logger.error(f"debug_blackbox_clear 内部错误: {e}")
            return jsonify({'code': 500, 'msg': '服务器内部错误'}), 500

    # ---- 核心插件开关（core_plugins.yaml 可视化开关）----
    from framework.config import list_core_plugins_state, set_core_plugin_enabled

    @app.route('/api/config/core-plugins', methods=['GET'])
    @require_auth
    def list_core_plugins():
        """列出全部官方插件及其开关状态"""
        try:
            return jsonify({'code': 0, 'data': list_core_plugins_state()})
        except Exception as e:
            logger.error(f"list_core_plugins 内部错误: {e}")
            return jsonify({'code': 500, 'msg': '服务器内部错误'}), 500

    @app.route('/api/config/core-plugins', methods=['PUT'])
    @require_super
    def toggle_core_plugin():
        """切换官方插件开关：写回 core_plugins.yaml 并尝试同进程即时生效。

        写回保注释；同步内存 config 后立即 load/unload 该官方插件，免去重启。
        即时生效失败（如依赖缺失、事件循环未起）不回滚配置——落盘值已是权威，
        下次启动仍会按新值加载，只是本次需提示重启。
        """
        admin = request.admin
        data = request.get_json(silent=True) or {}
        name = data.get('name')
        enabled = data.get('enabled')
        if not name or enabled is None:
            return jsonify({'code': 400, 'msg': '缺少 name 或 enabled'}), 400
        if not name.replace('_', '').replace('-', '').isalnum():
            return jsonify({'code': 400, 'msg': '非法插件名'}), 400

        ok, detail = set_core_plugin_enabled(name, bool(enabled), framework.config)
        if not ok:
            # (False, False) 才是「插件不存在」；(False, 原因) 是写盘失败。
            if detail is not False:
                reason = detail if isinstance(detail, str) and detail else '写盘失败'
                return jsonify({'code': 500,
                                'msg': f'写回官方插件配置失败: {reason}'}), 500
            return jsonify({'code': 404, 'msg': f'未知官方插件: {name}'}), 404

        applied = False
        apply_err = ''
        try:
            loader = framework.plugin_loader
            if not enabled:
                loader.unload_plugin(name)
                applied = True
            else:
                # _load_core_plugins 会检查 _loaded_plugins 幂等并重新 register
                framework._load_core_plugins(only={name})
                applied = name in loader._loaded_plugins
            framework.router._invalidate_cache()
        except Exception as e:
            apply_err = str(e)
            logger.warning(f"[toggle_core_plugin] {name} 即时生效失败，重启后按新配置加载: {e}")

        audit_log(admin['id'], admin['username'], 'toggle_core_plugin', 'core_plugin',
                  name, {'enabled': enabled, 'applied': applied})
        msg = f'[{name}] 已{"启用" if enabled else "禁用"}'
        if applied:
            msg += '（已即时生效）'
        else:
            msg += f'（重启框架后生效{": " + apply_err if apply_err else ""}）'
        return jsonify({'code': 0, 'msg': msg, 'applied': applied})
