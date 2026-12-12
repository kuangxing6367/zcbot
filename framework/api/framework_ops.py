"""
框架操作：版本 / 重启 / 终端命令（编排入口）

检查更新与源码更新见 framework_update.py；
register 同时注册两域路由（webapp 仅调用 framework_ops.register）。
"""
import asyncio
import logging
import os
import threading

from flask import jsonify, request

logger = logging.getLogger('zcbot')


def register(ctx):
    # 编排：版本检查 / 源码更新
    from framework.api import framework_update
    framework_update.register(ctx)

    app = ctx.app
    framework = ctx.framework
    require_auth = ctx.require_auth
    require_super = ctx.require_super
    audit_log = ctx.audit_log
    get_client_ip = ctx.get_client_ip
    _project_root = ctx._project_root
    _get_framework_local_version = ctx._get_framework_local_version
    _check_public_rate = ctx._check_public_rate

    @app.route('/api/version', methods=['GET'])
    def public_version():
        """公开版本信息（登录页/未登录页展示，无需认证；限速防刷）"""
        if not _check_public_rate(get_client_ip()):
            return jsonify({'code': 429, 'msg': '请求过于频繁，请稍后再试'}), 429
        ver = _get_framework_local_version()
        return jsonify({
            'code': 0,
            'data': {
                'name': 'ZCBOT',
                'version': ver or 'unknown',
                'alpha': 'alpha' in ver,
            }
        })

    @app.route('/api/version-check', methods=['GET'])
    @require_auth
    def version_check_status():
        """版本拉取检查的状态（只读检查，不触发更新/下载）"""
        try:
            from framework import version_check as _vc

            svc = _vc.current()
            data = svc.status() if svc is not None else {'enabled': False,
                                                         'last': None}
        except Exception as e:
            logger.debug('[version-check] 读取状态失败: %s', e)
            data = {'enabled': False, 'last': None, 'error': str(e)}
        return jsonify({'code': 0, 'data': data})

    @app.route('/api/version-check', methods=['POST'])
    @require_super
    def version_check_now():
        """手动触发一次拉取检查（仍只读，不更新代码）"""
        try:
            from framework import version_check as _vc

            svc = _vc.current()
            if svc is None:
                svc = _vc.start(framework.config)
            result = svc.poll_once()
            return jsonify({'code': 0 if result.get('ok') else 500,
                            'data': svc.status(), 'msg': result.get('error') or ''})
        except Exception as e:
            logger.warning('[version-check] 手动拉取失败: %s', e)
            return jsonify({'code': 500, 'msg': str(e)}), 500

    @app.route('/api/restart', methods=['POST'])
    @require_super
    def restart_framework():
        """重启框架：用 os.execv 原地替换进程，不依赖外部进程管理器"""
        admin = request.admin
        audit_log(admin['id'], admin['username'], 'restart_framework', 'system', 'framework')

        # 异步停止并重启，先返回响应
        def _do_restart():
            import time
            time.sleep(1)
            try:
                loop = getattr(framework, 'loop', None)
                if loop is not None and loop.is_running():
                    fut = asyncio.run_coroutine_threadsafe(framework.stop(), loop)
                    fut.result(timeout=15)
                else:
                    asyncio.run(framework.stop())
            except Exception as _exc:
                logger.debug('[_do_restart] 捕获异常后按降级路径继续: %s', _exc)
            # 用当前 Python 解释器重载唯一入口 startup.py，原地替换进程
            from framework.paths import code_root
            from framework.process_restart import build_restart_argv, reexec
            entry = os.path.join(code_root(), 'startup.py')
            os.chdir(os.path.dirname(entry))
            reexec(build_restart_argv(entry))

        threading.Thread(target=_do_restart, daemon=False).start()
        return jsonify({'code': 0, 'msg': '框架正在重启...'})

    # 普通管理员经 Web 终端可执行的命令白名单（只读查询与常规消息操作）。
    # 其余一律需超级管理员：shell/sh 是 subprocess.run(shell=True) 的任意命令执行，
    # dbdump / update / restart / reload / config / enable / disable / plugins / exit
    # 会改代码、改配置或停进程。旧实现只挂 @require_auth，任一 admin token
    # （含 role=admin 的 API Key）即可 POST 'shell <任意命令>' 拿到宿主权限。
    _ADMIN_SAFE_COMMANDS = {
        'help', 'status', 'log', 'groups', 'users', 'tasks', 'clear',
        'tui', 'recv', 'send', 'broadcast',
    }

    @app.route('/api/terminal/ws-ticket', methods=['POST'])
    @require_super
    def terminal_ws_ticket():
        """为 WebSocket 交互终端签发一次性票据（30 秒有效、仅超管）。

        WS 服务器不重复实现会话令牌校验：票据由这里经既有 @require_super
        鉴权后签发，WS 侧只校验票据本身。票据存在框架共享的字典里，
        由 framework/terminal/ws_terminal.py 消费。
        """
        import secrets as _secrets
        admin = request.admin
        ticket = _secrets.token_urlsafe(24)
        from framework.terminal import ws_terminal
        ws_terminal.issue_ticket(
            ticket,
            username=str(admin.get('username') or ''),
            role=str(admin.get('role') or ''),
        )
        audit_log(admin['id'], admin['username'], 'terminal_ws_ticket',
                  'system', 'terminal', {})
        return jsonify({'code': 0, 'data': {
            'ticket': ticket,
            'url': ws_terminal.public_url(),
        }})

    @app.route('/api/terminal/exec', methods=['POST'])
    @require_auth
    def terminal_exec():
        """执行终端命令并返回输出（危险命令仅超级管理员）"""
        admin = request.admin
        data = request.json or {}
        command = (data.get('command') or '').strip()
        if not command:
            return jsonify({'code': 400, 'msg': '命令不能为空'})

        from framework.terminal import terminal_commands

        # 查找命令处理器
        cmd_name = command.split()[0].lower()
        if cmd_name not in _ADMIN_SAFE_COMMANDS and admin.get('role') != 'super':
            audit_log(admin['id'], admin['username'], 'terminal_exec_denied',
                      'system', 'terminal', {'command': command})
            return jsonify({'code': 403, 'msg': f'命令 [{cmd_name}] 需要超级管理员权限'}), 403
        handler = terminal_commands.get(cmd_name)
        if handler is None:
            return jsonify({'code': 404, 'msg': f'未知命令: {cmd_name}，输入 help 查看可用命令'})

        args = command[len(cmd_name):].strip()

        # log 是普通管理员也能调用的白名单命令：行数必须在 Web 层截断，
        # 不能让单个请求把整份日志收进 StringIO 再放进一个 JSON 响应。
        if cmd_name == 'log' and args:
            from framework.terminal.cmd_core import MAX_LOG_LINES
            try:
                requested = int(args)
            except ValueError:
                return jsonify({'code': 400, 'msg': '日志行数必须是整数'}), 400
            if requested < 1 or requested > MAX_LOG_LINES:
                return jsonify({
                    'code': 400,
                    'msg': f'日志行数须在 1 到 {MAX_LOG_LINES} 之间',
                }), 400

        # 捕获本线程 stdout（并标记为「远程调用」——全屏界面类命令据此拒绝并给出指引）。
        # 不用 contextlib.redirect_stdout：它替换全局 sys.stdout，会串写并发请求
        # 和后台线程的输出（审计 R10-P1）。
        from framework.terminal.context import (
            capture_stdout,
            remote_session,
            run_command_handler,
        )
        try:
            with capture_stdout() as output_buffer, remote_session():
                run_command_handler(handler, args, framework, output_buffer)
        except Exception as e:
            logger.debug('[terminal_exec] 捕获异常后按降级路径继续: %s', e)
            output_buffer.write(f"\n执行异常: {e}")

        output = output_buffer.getvalue()
        audit_log(admin['id'], admin['username'], 'terminal_exec', 'system', 'terminal', {'command': command})
        return jsonify({'code': 0, 'data': {'output': output, 'command': command}})
