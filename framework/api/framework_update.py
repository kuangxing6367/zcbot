"""
框架版本检查与源码更新（自 framework_ops.py 剥离）
check_update / update_from_zip 白名单覆盖，用户数据一律跳过。
"""
import functools
import logging
import os
import shutil
import tempfile
import threading
import zipfile

import requests
from flask import jsonify, request

from framework import net as _net
from framework.security.archive import (
    FRAMEWORK_UPDATE_LIMITS,
    SafeArchiveError,
    safe_extract_zip,
)

logger = logging.getLogger('zcbot')

# 源码更新会整片替换 framework/、core_plugins/ 等白名单目录；两个并发请求
# 交错 rmtree/copytree 会写出混合版本，必须进程内串行（审计 R10-P1）。
_UPDATE_LOCK = threading.Lock()


def _serialized_update(fn):
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        with _UPDATE_LOCK:
            return fn(*args, **kwargs)
    return wrapped


def register(ctx):
    app = ctx.app
    framework = ctx.framework
    require_auth = ctx.require_auth
    require_super = ctx.require_super
    audit_log = ctx.audit_log
    _project_root = ctx._project_root
    _get_framework_local_version = ctx._get_framework_local_version
    _install_new_requirements = ctx._install_new_requirements
    _parse_version_tuple = ctx._parse_version_tuple
    _latest_release_tag = ctx._latest_release_tag
    _download_zip_file = ctx._download_zip_file
    _github_url_candidates = ctx._github_url_candidates

    # 框架源码更新白名单：只覆盖这些代码/配置文件，用户数据一律跳过。
    # 不含根目录 'webui' —— 那是闭源前端源码（.gitignore: /webui/），
    # 发布包里本就不该有；线上前端只用 core_plugins/webui/web 构建产物。
    _FW_UPDATE_INCLUDE = {
        'framework', 'core_plugins', 'core_plugins/webui/web', 'sql',
        'startup.py', 'main.py', 'requirements.txt',
        'start.sh', '.gitignore', 'README.md', 'LICENSE', 'VERSION', 'CHANGELOG.md',
    }


    def _get_framework_local_commit() -> str:
        """获取本地 git 当前提交短 SHA（无 .git 时返回空）"""
        git_dir = os.path.join(_project_root(), '.git')
        if not os.path.isdir(git_dir):
            return ''
        try:
            head_file = os.path.join(git_dir, 'HEAD')
            if not os.path.isfile(head_file):
                return ''
            with open(head_file, 'r', encoding='utf-8') as f:
                ref = f.read().strip()
            if ref.startswith('ref:'):
                ref_path = os.path.join(git_dir, ref[5:].strip().replace('/', os.sep))
                if os.path.isfile(ref_path):
                    with open(ref_path, 'r', encoding='utf-8') as f:
                        return f.read().strip()[:7]
            return ref[:7]
        except Exception as _exc:
            logger.debug('[_get_framework_local_commit] 捕获异常后按降级路径继续: %s', _exc)
            return ''

    @app.route('/api/framework/check_update', methods=['GET'])
    @require_auth
    def check_framework_update():
        """检查框架是否有更新（主依据 GitHub 最新 Release 版本号；无 Release 时回退 commit 对比）"""
        repo = 'kuangxing6367/zcbot'
        branch = 'main'
        try:
            local_ver = _get_framework_local_version()
            local_sha = _get_framework_local_commit()
            lt = _parse_version_tuple(local_ver)

            # 主依据：GitHub Release 列表（tag_name 即版本号，含 pre-release）
            # 不用 /releases/latest：它会跳过 pre-release，导致 alpha 版检测不到。
            # 从所有 Release 中取版本号最高的一个（而非发布时间最新，避免低版本覆盖）。
            release = None
            all_releases = []
            try:
                rresp = requests.get(
                    f"https://api.github.com/repos/{repo}/releases?per_page=30",
                    headers=_net.default_headers({'Accept': 'application/vnd.github+json'}),
                    timeout=15,
                )
                if rresp.status_code == 200:
                    releases = rresp.json()
                    if isinstance(releases, list) and releases:
                        best = None
                        best_t = None
                        for rel in releases:
                            t = rel.get('tag_name') or ''
                            tv = _parse_version_tuple(t[1:] if t.startswith('v') else t)
                            if tv is None:
                                continue
                            all_releases.append({
                                'tag': t,
                                'version': t[1:] if t.startswith('v') else t,
                                'name': rel.get('name') or t,
                                'published_at': rel.get('published_at', ''),
                            })
                            if best_t is None or tv > best_t:
                                best, best_t = rel, tv
                        release = best
            except Exception as _exc:
                logger.warning('[check_framework_update] 捕获异常后按降级路径继续: %s', _exc)

            if release:
                tag = release.get('tag_name', '') or ''
                remote_version = tag[1:] if tag.startswith('v') else tag
                rt = _parse_version_tuple(remote_version)
                if lt is not None and rt is not None:
                    n = max(len(lt), len(rt))
                    has_update = (rt + (0,) * (n - len(rt))) > (lt + (0,) * (n - len(lt)))
                else:
                    has_update = None  # 本地版本缺失，无法判断
                body = release.get('body') or ''
                name = (release.get('name') or '').strip()
                commit_msg = name or (body.split('\n')[0] if body else '') or f"Release {tag}"
                # 可用版本列表（按版本号从高到低），供前端指定版本更新
                all_releases.sort(
                    key=lambda x: _parse_version_tuple(x['version']) or (0,),
                    reverse=True)
                return jsonify({
                    'code': 0,
                    'data': {
                        'repo': repo,
                        'branch': branch,
                        'local_version': local_ver or '未知',
                        'latest_version': remote_version or '未知',
                        'local_commit': local_sha or '未知',
                        'latest_commit': tag,
                        'commit_message': commit_msg,
                        'commit_date': release.get('published_at', ''),
                        'author': (release.get('author') or {}).get('login', ''),
                        'has_update': has_update,
                        'available_versions': all_releases,
                    }
                })

            # 回退：仓库无任何 Release → 按 main 分支最新提交对比
            api_url = f"https://api.github.com/repos/{repo}/commits/{branch}"
            resp = requests.get(
                api_url,
                headers=_net.default_headers({'Accept': 'application/vnd.github.v3+json'}),
                timeout=15)
            if resp.status_code == 404:
                return jsonify({'code': 404, 'msg': '仓库或分支不存在'}), 404
            if resp.status_code != 200:
                return jsonify({'code': 500, 'msg': f'GitHub API 返回 {resp.status_code}'}), 500

            data = resp.json()
            latest_sha = data.get('sha', '')[:7]
            commit_msg = data.get('commit', {}).get('message', '').split('\n')[0]
            commit_date = data.get('commit', {}).get('author', {}).get('date', '')
            author = data.get('commit', {}).get('author', {}).get('name', '')
            has_update = bool(local_sha) and local_sha != latest_sha

            return jsonify({
                'code': 0,
                'data': {
                    'repo': repo,
                    'branch': branch,
                    'local_version': local_ver or '未知',
                    'latest_version': '未知（仓库无 Release）',
                    'local_commit': local_sha or '未知',
                    'latest_commit': latest_sha,
                    'commit_message': commit_msg,
                    'commit_date': commit_date,
                    'author': author,
                    'has_update': has_update,
                }
            })
        except requests.exceptions.Timeout:
            return jsonify({'code': 500, 'msg': 'GitHub API 请求超时'}), 500
        except Exception as e:
            logger.error(f"检查框架更新失败: {e}")
            return jsonify({'code': 500, 'msg': '服务器内部错误'}), 500

    @app.route('/api/framework/update', methods=['POST'])
    @require_super
    @_serialized_update
    def update_framework():
        """
        从 GitHub 更新框架源码到指定版本（默认最新 Release）
        只覆盖框架代码（framework / core_plugins / webui/web / sql / startup.py / main.py 等），
        保留用户数据（plugins/、data/、config.yaml、*.db 等），
        更新后需重启生效。
        请求体可选 version 指定目标版本号（如 1.0.0）。
        """
        admin = request.admin
        repo = 'kuangxing6367/zcbot'
        branch = 'main'
        root = _project_root()
        req_version = (request.json or {}).get('version') or ''

        try:
            # 指定版本 → 用对应 tag；否则用最新 Release tag；无 Release 回退 main 分支 ZIP
            tag = ''
            if req_version:
                want = req_version[1:] if req_version.startswith('v') else req_version
                tag = f'v{want}' if want and not want.startswith('v') else want
                zip_url = f"https://github.com/{repo}/archive/refs/tags/{tag}.zip"
                logger.info(f"正在下载框架更新（指定版本 {tag}）: {zip_url}")
            else:
                tag = _latest_release_tag(repo)
                if tag:
                    zip_url = f"https://github.com/{repo}/archive/refs/tags/{tag}.zip"
                    logger.info(f"正在下载框架更新（Release {tag}）: {zip_url}")
                else:
                    zip_url = f"https://github.com/{repo}/archive/refs/heads/{branch}.zip"
                    logger.info(f"仓库无 Release，回退下载分支 ZIP: {zip_url}")

            # 代理 → 镜像 → 直连，逐个候选下载并校验 ZIP 有效性
            tmp_zip = _download_zip_file(_github_url_candidates(zip_url))
            if tmp_zip is None:
                return jsonify({'code': 500, 'msg': '框架更新 ZIP 下载失败（代理/镜像/直连均不可用）'}), 500

            # 解压到临时目录
            tmp_dir = tempfile.mkdtemp(prefix='zcbot_fw_')
            try:
                with zipfile.ZipFile(tmp_zip, 'r') as zf:
                    # 显式前置守卫（保留原有快速拒绝语义），与下方共享解包形成双保险。
                    # safe_extract_zip 负责 canonical containment、盘符/ADS/保留名、
                    # NFC+casefold 碰撞、条目数与总展开体积、压缩比（zip bomb）。
                    for name in zf.namelist():
                        if '..' in name or name.startswith('/') or '\\' in name:
                            raise RuntimeError(f'框架更新 ZIP 含非法路径条目: {name}')
                        info = zf.getinfo(name)
                        if (info.external_attr >> 16) & 0xF000 == 0xA000:
                            raise RuntimeError(f'框架更新 ZIP 拒绝符号链接条目: {name}')
                    # GitHub archive 包条目远多于插件包，单独放宽配额。
                    archive_stats = safe_extract_zip(
                        zf, tmp_dir, limits=FRAMEWORK_UPDATE_LIMITS)
                    logger.info(f"框架更新 ZIP 校验通过: {archive_stats}")

                # GitHub ZIP 内含一层 repo-tag/ 目录
                entries = [e for e in os.listdir(tmp_dir) if os.path.isdir(os.path.join(tmp_dir, e))]
                src_root = os.path.join(tmp_dir, entries[0]) if entries else tmp_dir

                # 先在临时目录备齐全部白名单项，再逐项原子替换：不再对目标
                # 目录先 rmtree 再复制，避免中途失败留下混合/半截文件树。
                stage_root = os.path.join(tmp_dir, 'staged')
                old_root = os.path.join(tmp_dir, 'replaced')
                updated = []
                swaps = []
                for name in os.listdir(src_root):
                    if name not in _FW_UPDATE_INCLUDE:
                        continue  # 保护 plugins/ data/ config.yaml 等用户数据
                    src = os.path.join(src_root, name)
                    staged = os.path.join(stage_root, name)
                    if os.path.isdir(src):
                        shutil.copytree(src, staged)
                    elif os.path.isfile(src):
                        os.makedirs(os.path.dirname(staged), exist_ok=True) if os.path.dirname(staged) else None
                        shutil.copy2(src, staged)
                    else:
                        continue
                    updated.append(name)
                try:
                    for name in updated:
                        dst = os.path.join(root, name)
                        staged = os.path.join(stage_root, name)
                        old = os.path.join(old_root, name.replace(os.sep, '_').replace('/', '_'))
                        if os.path.lexists(dst):
                            os.makedirs(os.path.dirname(old), exist_ok=True)
                            shutil.move(dst, old)
                        else:
                            old = None
                        parent = os.path.dirname(dst)
                        if parent:
                            os.makedirs(parent, exist_ok=True)
                        shutil.move(staged, dst)
                        swaps.append((dst, old))
                except Exception:
                    for dst, old in reversed(swaps):
                        if os.path.isdir(dst):
                            shutil.rmtree(dst, ignore_errors=True)
                        elif os.path.lexists(dst):
                            os.unlink(dst)
                        if old and os.path.lexists(old):
                            shutil.move(old, dst)
                    raise

                # 新版本可能引入新增依赖：自动安装缺失项（不覆盖已安装包）
                dep_error = None
                try:
                    _install_new_requirements()
                except Exception as e:
                    dep_error = str(e)
                    logger.warning(f"框架更新：依赖自动安装异常: {e}")

                detail = {'files': updated, 'target': tag or branch}
                if dep_error:
                    # 源码已经覆盖完成，不能回滚成 500；但绝不能记 success / 提示
                    # 「更新成功」——重启后缺依赖会直接起不来，必须如实回报。
                    detail['dependency_error'] = dep_error
                    audit_log(admin['id'], admin['username'], 'update_framework', 'system',
                              'framework', detail, 'partial', dep_error)
                    return jsonify({
                        'code': 0,
                        'msg': (f'源码已更新到 {tag or "最新"}（{len(updated)} 项），'
                                f'但依赖安装失败，请手动安装后重启：{dep_error}'),
                        'data': {'updated': updated, 'target': tag or 'latest',
                                 'dependency_status': 'failed',
                                 'dependency_error': dep_error},
                    })

                audit_log(admin['id'], admin['username'], 'update_framework', 'system',
                          'framework', detail, 'success')
                return jsonify({
                    'code': 0,
                    'msg': f'框架已更新到 {tag or "最新"}（{len(updated)} 项），请重启框架生效。',
                    'data': {'updated': updated, 'target': tag or 'latest',
                             'dependency_status': 'ok'},
                })
            finally:
                try:
                    os.unlink(tmp_zip)
                except Exception as _exc:
                    logger.debug('[update_framework] 捕获异常后按降级路径继续: %s', _exc)
                shutil.rmtree(tmp_dir, ignore_errors=True)
        except SafeArchiveError as e:
            return jsonify({'code': 400, 'msg': f'更新包安全校验失败: {e}'}), 400
        except zipfile.BadZipFile:
            return jsonify({'code': 400, 'msg': '下载的 ZIP 文件无效'}), 400
        except Exception as e:
            logger.error(f"更新框架失败: {e}", exc_info=True)
            audit_log(admin['id'], admin['username'], 'update_framework', 'system', 'framework',
                      {}, 'failure', str(e))
            return jsonify({'code': 500, 'msg': '服务器内部错误'}), 500

