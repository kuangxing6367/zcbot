"""
文件浏览器：列目录 / 读写 / 建删改 / 上传下载
"""
import logging
import os
import shutil

from flask import jsonify, request, send_from_directory

logger = logging.getLogger('zcbot')

# 预览/读取的最大字节数：面板只用来看配置与文本，不需要把整个大文件读进内存。
MAX_READ_BYTES = 2 * 1024 * 1024
# 单个上传文件的上限（与预览限制分开：上传允许稍大些）。
MAX_UPLOAD_BYTES = 16 * 1024 * 1024
# 与写入路由保持一致的禁止后缀；上传曾没有这个限制，形成绕过。
BLOCKED_WRITE_EXTS = frozenset({'.pyc', '.db', '.sqlite', '.db-wal', '.db-shm'})


def register(ctx):
    app = ctx.app
    framework = ctx.framework
    db = ctx.db
    require_auth = ctx.require_auth
    require_super = ctx.require_super
    audit_log = ctx.audit_log
    _project_root = ctx._project_root
    _data_dir = ctx._data_dir

    # ---- 文件浏览器 ----

    _FILE_BROWSER_ALLOWED_ROOTS = []  # 懒初始化

    def _get_file_browser_roots():
        """获取文件浏览器允许访问的根目录列表"""
        if not _FILE_BROWSER_ALLOWED_ROOTS:
            _FILE_BROWSER_ALLOWED_ROOTS.append(_project_root())
            _FILE_BROWSER_ALLOWED_ROOTS.append(framework.plugin_loader.plugins_dir)
            _FILE_BROWSER_ALLOWED_ROOTS.append(framework.plugin_loader.plugins_dat_dir)
            _FILE_BROWSER_ALLOWED_ROOTS.append(_data_dir())
        return _FILE_BROWSER_ALLOWED_ROOTS

    def _safe_file_path(relative_path: str) -> str:
        """将路径解析为绝对路径，并检查是否在允许的根目录内（解析符号链接防穿越）"""
        if not isinstance(relative_path, str) or not relative_path.strip():
            return None
        roots = _get_file_browser_roots()
        # 如果已经是绝对路径，直接规范化
        if os.path.isabs(relative_path):
            abs_path = os.path.normpath(relative_path)
        else:
            abs_path = os.path.normpath(os.path.join(roots[0], relative_path))
        # 解析符号链接后的真实路径必须仍在允许根目录内（防 symlink 逃逸）
        try:
            abs_real = os.path.realpath(abs_path)
        except Exception as _exc:
            logger.debug('[_safe_file_path] 捕获异常后按降级路径继续: %s', _exc)
            abs_real = abs_path
        # 检查是否在任意允许的根目录下
        for root in roots:
            root_real = os.path.realpath(os.path.normpath(root))
            try:
                # Windows 上跨盘符（C: 与 D:）会抛 ValueError，这是「不在允许根内」而不是服务端故障；
                # 同理 Linux 上混入相对路径也会抛，一并按拒绝处理。
                if os.path.commonpath([root_real, abs_real]) == root_real:
                    return abs_path
            except ValueError:
                continue
        return None

    # 允许根目录包含整个项目根，而写文件路由是 @require_super。
    # 若读路由只要求登录，普通 admin 就能 GET /api/files/read?path=config.yaml
    # 拿到数据库口令 / access_token / http_api token —— 读写权限倒挂。
    _SENSITIVE_NAMES = {
        'config.yaml', 'config.yml', 'core_plugins.yaml', 'core_plugins.yml',
        'local.debug.js', 'system_config.json',
        # 默认拒绝之外再点名一次：上传守卫也走这张表，不能让同名文件落盘
        'config_secret.yaml', 'admin_emergency.yaml',
    }
    _SENSITIVE_EXTS = {
        '.db', '.sqlite', '.sqlite3', '.db-wal', '.db-shm',
        '.key', '.pem', '.p12', '.pfx',
    }
    # <home>/data 顶层是框架内部状态（主加密密钥、应急管理员凭据、控制通道令牌、
    # 遥测……）。按文件名/后缀逐个拉黑永远追不上新增的密钥文件，所以默认全部
    # 视为敏感；白名单只列确实可被普通管理员预览的顶层文件，目前没有。
    _DATA_PREVIEW_ALLOWLIST = frozenset()

    def _is_sensitive_file(abs_path: str, *, for_upload: bool = False) -> bool:
        name = os.path.basename(abs_path).lower()
        if name in _SENSITIVE_NAMES or name.startswith('.env'):
            return True
        if os.path.splitext(name)[1] in _SENSITIVE_EXTS:
            return True
        # 统一成 / 分隔再做子串判断，Windows 的反斜杠路径同样命中
        norm = abs_path.replace('\\', '/').lower()
        # 降级后 JSON 行集与系统配置落在这里，同样含全量登录态
        if ('/data/db/' in norm) or ('/plugins_dat/' in norm and name.endswith('.json')):
            return True
        # 上传是要往 data 顶层落文件的（运维投放/回归用例），默认拒绝只用于
        # 读/下载；上传仍受上面的名字/后缀/子目录黑名单约束。
        if for_upload:
            return False
        # data 顶层（= state_dir()）的任意文件默认敏感：以后新增密钥文件自动覆盖。
        # 比较前 realpath 解符号链接、normcase 处理 Windows 盘符大小写差异。
        data_dir = os.path.realpath(os.path.normpath(_data_dir()))
        parent = os.path.realpath(os.path.dirname(os.path.abspath(abs_path)))
        if os.path.normcase(parent) == os.path.normcase(data_dir):
            return name not in _DATA_PREVIEW_ALLOWLIST
        return False

    @app.route('/api/files/list', methods=['GET'])
    @require_auth
    def file_browser_list():
        """列出指定目录下的文件和子目录"""
        path = request.args.get('path', '').strip()
        if not path:
            # 返回根目录列表
            roots = _get_file_browser_roots()
            return jsonify({'code': 0, 'data': {
                'entries': [
                    {'name': '项目根目录', 'path': _project_root(), 'is_dir': True, 'root': True},
                    {'name': '插件目录', 'path': framework.plugin_loader.plugins_dir, 'is_dir': True, 'root': True},
                    {'name': '插件数据目录', 'path': framework.plugin_loader.plugins_dat_dir, 'is_dir': True, 'root': True},
                    {'name': '数据目录', 'path': _data_dir(), 'is_dir': True, 'root': True},
                ]
            }})
        abs_path = _safe_file_path(path)
        if not abs_path or not os.path.isdir(abs_path):
            return jsonify({'code': 400, 'msg': '无效的目录路径'}), 400
        try:
            entries = []
            for name in sorted(os.listdir(abs_path)):
                fpath = os.path.join(abs_path, name)
                # 跳过隐藏文件（Windows 上 startswith('.') 对普通文件无影响）
                if name.startswith('.'):
                    continue
                try:
                    is_dir = os.path.isdir(fpath)
                    stat = os.stat(fpath)
                except OSError:
                    # 断链的符号链接、无权限项：跳过而不是让整页 500
                    continue
                if name == '.venv' and is_dir:
                    continue
                entries.append({
                    'name': name,
                    'path': fpath,
                    'is_dir': is_dir,
                    'size': stat.st_size if not is_dir else 0,
                    'mtime': stat.st_mtime,
                })
            # 目录在前、同名按字典序，和资源管理器一致
            entries.sort(key=lambda e: (not e['is_dir'], e['name'].lower()))
            parent = os.path.dirname(abs_path.rstrip('\\/')) or None
            if parent and not _safe_file_path(parent):
                parent = None
            return jsonify({'code': 0, 'data': {
                'current_path': abs_path,
                'parent': parent,
                'sep': os.sep,
                'entries': entries,
            }})
        except Exception as e:
            logger.error(f"file_browser_list 内部错误: {e}")
            return jsonify({'code': 500, 'msg': '服务器内部错误'}), 500

    @app.route('/api/files/read', methods=['GET'])
    @require_auth
    def file_browser_read():
        """读取文件内容"""
        path = request.args.get('path', '').strip()
        if not path:
            return jsonify({'code': 400, 'msg': '缺少 path'}), 400
        abs_path = _safe_file_path(path)
        if not abs_path or not os.path.isfile(abs_path):
            return jsonify({'code': 400, 'msg': '文件不存在'}), 400
        admin = getattr(request, 'admin', None) or {}
        if _is_sensitive_file(abs_path) and admin.get('role') != 'super':
            return jsonify({'code': 403, 'msg': '敏感文件需要超级管理员权限'}), 403
        try:
            ext = os.path.splitext(abs_path)[1].lower()
            binary_exts = {'.png', '.jpg', '.jpeg', '.gif', '.bmp', '.ico', '.zip', '.pyc', '.db', '.sqlite'}
            if ext in binary_exts:
                return jsonify({'code': 400, 'msg': '不支持预览二进制文件'}), 400
            if os.path.getsize(abs_path) > MAX_READ_BYTES:
                return jsonify({'code': 400,
                                'msg': f'文件超过 {MAX_READ_BYTES // 1024 // 1024}MB，不支持在线预览'}), 400
            with open(abs_path, 'r', encoding='utf-8', errors='replace') as f:
                content = f.read()
            # 扩展名不可靠（无后缀的二进制、被改名的图片）：读到 NUL 就直接拒绝预览
            if '\x00' in content:
                return jsonify({'code': 400, 'msg': '不支持预览二进制文件'}), 400
            return jsonify({'code': 0, 'data': {
                'path': abs_path,
                'content': content,
                'size': os.path.getsize(abs_path),
            }})
        except Exception as e:
            logger.error(f"file_browser_read 内部错误: {e}")
            return jsonify({'code': 500, 'msg': '服务器内部错误'}), 500

    @app.route('/api/files/write', methods=['PUT'])
    @require_super
    def file_browser_write():
        """写入文件内容（仅超级管理员）"""
        admin = request.admin
        data = request.get_json(silent=True) or {}
        path = str(data.get('path') or '').strip()
        content = data.get('content', '')
        if not path:
            return jsonify({'code': 400, 'msg': '缺少 path'}), 400
        abs_path = _safe_file_path(path)
        if not abs_path:
            return jsonify({'code': 400, 'msg': '路径不允许'}), 400
        ext = os.path.splitext(abs_path)[1].lower()
        if ext in BLOCKED_WRITE_EXTS:
            return jsonify({'code': 400, 'msg': '不允许写入该类型文件'}), 400
        try:
            with open(abs_path, 'w', encoding='utf-8') as f:
                f.write(content)
            audit_log(admin['id'], admin['username'], 'file_write', 'file', path,
                      {'size': len(content)})
            return jsonify({'code': 0, 'msg': '文件已保存'})
        except Exception as e:
            logger.error(f"file_browser_write 内部错误: {e}")
            return jsonify({'code': 500, 'msg': '服务器内部错误'}), 500

    @app.route('/api/files/mkdir', methods=['POST'])
    @require_super
    def file_browser_mkdir():
        """新建目录（仅超级管理员）"""
        admin = request.admin
        data = request.get_json(silent=True) or {}
        path = str(data.get('path') or '').strip()
        if not path:
            return jsonify({'code': 400, 'msg': '缺少 path'}), 400
        abs_path = _safe_file_path(path)
        if not abs_path:
            return jsonify({'code': 400, 'msg': '路径不允许'}), 400
        if os.path.exists(abs_path):
            return jsonify({'code': 400, 'msg': '目录已存在'}), 400
        try:
            os.makedirs(abs_path, exist_ok=True)
            audit_log(admin['id'], admin['username'], 'file_mkdir', 'dir', abs_path)
            return jsonify({'code': 0, 'msg': '目录已创建'})
        except Exception as e:
            logger.error(f"file_browser_mkdir 内部错误: {e}")
            return jsonify({'code': 500, 'msg': '服务器内部错误'}), 500

    @app.route('/api/files/rename', methods=['POST'])
    @require_super
    def file_browser_rename():
        """重命名文件/目录（仅超级管理员）"""
        admin = request.admin
        data = request.get_json(silent=True) or {}
        path = str(data.get('path') or '').strip()
        new_name = str(data.get('new_name') or '').strip()
        if not path or not new_name:
            return jsonify({'code': 400, 'msg': '缺少 path 或 new_name'}), 400
        if '/' in new_name or '\\' in new_name or new_name in ('.', '..'):
            return jsonify({'code': 400, 'msg': '非法名称'}), 400
        abs_path = _safe_file_path(path)
        if not abs_path or not os.path.exists(abs_path):
            return jsonify({'code': 400, 'msg': '文件不存在'}), 400
        new_abs = os.path.join(os.path.dirname(abs_path), new_name)
        if not _safe_file_path(new_abs):
            return jsonify({'code': 400, 'msg': '路径不允许'}), 400
        if os.path.exists(new_abs):
            return jsonify({'code': 400, 'msg': '目标已存在'}), 400
        try:
            os.rename(abs_path, new_abs)
            audit_log(admin['id'], admin['username'], 'file_rename', 'file', f"{path} -> {new_name}")
            return jsonify({'code': 0, 'msg': '重命名成功'})
        except Exception as e:
            logger.error(f"file_browser_rename 内部错误: {e}")
            return jsonify({'code': 500, 'msg': '服务器内部错误'}), 500

    @app.route('/api/files/copy', methods=['POST'])
    @require_super
    def file_browser_copy():
        """复制文件/目录到指定目录（自动避重名，仅超级管理员）"""
        admin = request.admin
        data = request.get_json(silent=True) or {}
        src = str(data.get('src') or '').strip()
        dest_dir = str(data.get('dest_dir') or '').strip()
        if not src or not dest_dir:
            return jsonify({'code': 400, 'msg': '缺少 src 或 dest_dir'}), 400
        abs_src = _safe_file_path(src)
        abs_dest = _safe_file_path(dest_dir)
        if not abs_src or not os.path.exists(abs_src):
            return jsonify({'code': 400, 'msg': '源文件不存在'}), 400
        if not abs_dest or not os.path.isdir(abs_dest):
            return jsonify({'code': 400, 'msg': '目标目录不存在'}), 400
        # 禁止把目录复制进自身内部
        if os.path.isdir(abs_src):
            src_real = os.path.realpath(abs_src)
            dest_real = os.path.realpath(abs_dest)
            if dest_real != src_real and os.path.commonpath([src_real, dest_real]) == src_real:
                return jsonify({'code': 400, 'msg': '不能复制到自身内部'}), 400
        name = os.path.basename(abs_src.rstrip('/\\'))
        if not name:
            return jsonify({'code': 400, 'msg': '非法路径'}), 400
        target = os.path.join(abs_dest, name)
        if os.path.exists(target):
            base, ext = os.path.splitext(name)
            i = 1
            while os.path.exists(target):
                target = os.path.join(abs_dest, f"{base}({i}){ext}")
                i += 1
        try:
            if os.path.isdir(abs_src):
                shutil.copytree(abs_src, target)
            else:
                shutil.copy2(abs_src, target)
            audit_log(admin['id'], admin['username'], 'file_copy', 'file',
                      f"{src} -> {target}")
            return jsonify({'code': 0, 'msg': f'已复制为 {os.path.basename(target)}'})
        except Exception as e:
            logger.error(f"file_browser_copy 内部错误: {e}")
            return jsonify({'code': 500, 'msg': '服务器内部错误'}), 500

    @app.route('/api/files/delete', methods=['POST'])
    @require_super
    def file_browser_delete():
        """删除文件/目录（递归，仅超级管理员）"""
        admin = request.admin
        data = request.get_json(silent=True) or {}
        path = str(data.get('path') or '').strip()
        if not path:
            return jsonify({'code': 400, 'msg': '缺少 path'}), 400
        abs_path = _safe_file_path(path)
        if not abs_path or not os.path.exists(abs_path):
            return jsonify({'code': 400, 'msg': '文件不存在'}), 400
        # 允许根目录本身（项目根 / 数据目录）一律不许删：删掉数据目录等于清库。
        # Windows 路径大小写不敏感，必须用 normcase 比较，否则 C:\FOO 能绕过 C:\foo 的保护。
        target_norm = os.path.normcase(os.path.realpath(abs_path))
        for root in _get_file_browser_roots():
            if target_norm == os.path.normcase(os.path.realpath(os.path.normpath(root))):
                return jsonify({'code': 400, 'msg': '禁止删除根目录'}), 400
        try:
            if os.path.isdir(abs_path):
                shutil.rmtree(abs_path)
            else:
                os.remove(abs_path)
            audit_log(admin['id'], admin['username'], 'file_delete', 'file', path)
            return jsonify({'code': 0, 'msg': '已删除'})
        except Exception as e:
            logger.error(f"file_browser_delete 内部错误: {e}")
            return jsonify({'code': 500, 'msg': '服务器内部错误'}), 500

    @app.route('/api/files/upload', methods=['POST'])
    @require_super
    def file_browser_upload():
        """上传文件到指定目录（multipart/form-data：字段 dir + 文件列表，仅超级管理员）"""
        admin = request.admin
        target = str(request.form.get('dir') or '').strip()
        if not target:
            return jsonify({'code': 400, 'msg': '缺少 dir'}), 400
        abs_dir = _safe_file_path(target)
        if not abs_dir or not os.path.isdir(abs_dir):
            return jsonify({'code': 400, 'msg': '目标目录不存在'}), 400
        files = request.files.getlist('files')
        if not files:
            return jsonify({'code': 400, 'msg': '未选择文件'}), 400
        saved, failed = [], []
        for f in files:
            # 浏览器在不同平台可能带上完整路径（老版 IE 的 C:\dir\x.txt），
            # 统一把反斜杠换成斜杠再取 basename，否则 Linux 下会把整个路径当文件名。
            raw_name = (f.filename or '').replace('\\', '/')
            name = os.path.basename(raw_name)
            if not name or name in ('.', '..'):
                failed.append({'name': f.filename, 'err': '非法文件名'})
                continue
            if _is_sensitive_file(os.path.join(abs_dir, name), for_upload=True) or \
                    os.path.splitext(name)[1].lower() in BLOCKED_WRITE_EXTS:
                failed.append({'name': name, 'err': '不允许上传该类型文件'})
                continue
            # content_length 在无 Content-Length 头的分块上传里可能是 None，
            # 这时跳过预检、落盘后再按实际大小兜底检查。
            if f.content_length is not None and f.content_length > MAX_UPLOAD_BYTES:
                failed.append({'name': name, 'err': '文件超过 16MB'})
                continue
            dest = os.path.join(abs_dir, name)
            if os.path.exists(dest):
                base, ext = os.path.splitext(name)
                i = 1
                while os.path.exists(dest):
                    dest = os.path.join(abs_dir, f"{base}({i}){ext}")
                    i += 1
            try:
                f.save(dest)
                if os.path.getsize(dest) > MAX_UPLOAD_BYTES:
                    os.remove(dest)
                    failed.append({'name': name, 'err': '文件超过 16MB'})
                    continue
                saved.append(os.path.basename(dest))
            except Exception as e:
                logger.debug('[file_browser_upload] 捕获异常后按降级路径继续: %s', e)
                failed.append({'name': name, 'err': str(e)})
        if saved:
            audit_log(admin['id'], admin['username'], 'file_upload', 'dir', target,
                      {'saved': saved, 'failed': failed})
        if failed:
            return jsonify({'code': 0, 'msg': f'上传完成：成功 {len(saved)}，失败 {len(failed)}', 'saved': saved}), 200
        return jsonify({'code': 0, 'msg': f'上传成功 {len(saved)} 个文件', 'saved': saved})

    @app.route('/api/files/download', methods=['GET'])
    @require_auth
    def file_browser_download():
        """下载文件（数据库等敏感文件仅超级管理员）"""
        path = request.args.get('path', '').strip()
        if not path:
            return jsonify({'code': 400, 'msg': '缺少 path'}), 400
        abs_path = _safe_file_path(path)
        if not abs_path or not os.path.isfile(abs_path):
            return jsonify({'code': 400, 'msg': '文件不存在'}), 400
        # 禁止普通管理员下载数据库、配置文件与密钥文件（含全量登录态）
        admin = getattr(request, 'admin', None) or {}
        if _is_sensitive_file(abs_path) and admin.get('role') != 'super':
            return jsonify({'code': 403, 'msg': '敏感文件需要超级管理员权限'}), 403
        return send_from_directory(
            os.path.dirname(abs_path),
            os.path.basename(abs_path),
            as_attachment=True,
        )
