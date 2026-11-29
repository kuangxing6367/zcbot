"""回归测试：round_26 审计的三条 P1 修复（插件上下文并发/动作面/定时任务）。

- get_user_role 的身份查询失败标志不能跨并发调用共享。
- 四个同步群管理快捷方法在 ActionProxy 动作面上必须走 call(**params)。
- ctx.task 必须接受 partial / 可调用对象这些没有 __name__ 的 executor。
"""
import functools
import threading

from framework.ctx import PluginContext
from framework.ctx.events import PluginEventsMixin
from framework.ctx.messaging import PluginMessagingMixin
from framework.messaging.protocol import ActionProxy


class _FW:
    """PluginContext 所需的最小框架桩。"""

    def __init__(self, db):
        self.db = db
        self.services = None
        self._remote_routes = None


class _InterleavingDB:
    """用户 1001 的 super 查询抛异常，随后在 blacklist 查询处等待另一路跑完。"""

    def __init__(self):
        self.a_super_failed = False
        self.a_paused = threading.Event()
        self.b_done = threading.Event()

    def query_one(self, sql, params=None):
        uid = params[-1] if params else None
        if 'SELECT role FROM users' in sql and uid == 1001 and not self.a_super_failed:
            self.a_super_failed = True
            raise OSError('db connection lost')
        if 'SELECT is_blacklist FROM users' in sql and uid == 1001:
            self.a_paused.set()
            if not self.b_done.wait(timeout=5):
                raise RuntimeError('另一路未在限定时间内完成')


def test_get_user_role_failure_flag_is_isolated_between_concurrent_calls():
    """交错两路调用：DB 失败那路必须 fail-closed，正常那路不能被污染。"""
    db = _InterleavingDB()
    ctx = PluginContext('plugin-r26', _FW(db=db))
    roles = {}
    errors = {}

    def run(name, group_id, user_id):
        try:
            roles[name] = ctx.get_user_role(group_id, user_id)
        except BaseException as exc:  # 线程里不能静默丢异常
            errors[name] = exc

    ta = threading.Thread(target=run, args=('a', 2002, 1001))
    ta.start()
    try:
        assert db.a_paused.wait(timeout=5), '失败那路没有到达阻塞点'
        tb = threading.Thread(target=run, args=('b', 3003, 2002))
        tb.start()
        try:
            tb.join(timeout=5)
        finally:
            db.b_done.set()
        assert not tb.is_alive(), '正常那路超时'
    finally:
        db.b_done.set()
        ta.join(timeout=5)

    assert not ta.is_alive(), '失败那路超时'
    assert not errors, errors
    assert roles['a'] == 'blacklist', roles
    assert roles['b'] == 'member', roles


class _Caller:
    """只有 call/acall 的协议中立调用器。"""

    def __init__(self):
        self.calls = []

    def call(self, action, bot=None, **params):
        self.calls.append((action, bot, params))
        return {'ok': True}

    async def acall(self, action, bot=None, **params):
        self.calls.append((action, bot, params))
        return {'ok': True}


class _ActCtx(PluginMessagingMixin):
    """只提供 actions 的最小 ctx。"""

    def __init__(self, act):
        self._act = act

    @property
    def actions(self):
        return self._act


def test_sync_group_actions_forward_kwargs_through_action_proxy():
    """ActionProxy 的动态签名是 (bot=None, **params)，位置传参会与 bot= 冲突。"""
    caller = _Caller()
    ctx = _ActCtx(ActionProxy(caller, default_bot='bot-r26'))

    assert ctx.ban(111, 222, duration=60) == {'ok': True}
    assert ctx.kick(111, 222, reject_add_request=True) == {'ok': True}
    assert ctx.set_card(111, 222, 'nick') == {'ok': True}
    assert ctx.get_member_info(111, 222) == {'ok': True}

    assert caller.calls == [
        ('set_group_ban', 'bot-r26', {'group_id': 111, 'user_id': 222, 'duration': 60}),
        ('set_group_kick', 'bot-r26',
         {'group_id': 111, 'user_id': 222, 'reject_add_request': True}),
        ('set_group_card', 'bot-r26', {'group_id': 111, 'user_id': 222, 'card': 'nick'}),
        ('get_group_member_info', 'bot-r26', {'group_id': 111, 'user_id': 222}),
    ], caller.calls


def test_sync_group_actions_keep_positional_calls_on_typed_api():
    """类型化 onebot_api 有固定签名，分流后仍要按位置调用，参数落点不能变。"""

    class TypedApi:
        def __init__(self):
            self.calls = []

        def set_group_ban(self, group_id, user_id, duration=600, bot=None):
            self.calls.append(('set_group_ban', group_id, user_id, duration, bot))
            return {'ok': True}

        def set_group_kick(self, group_id, user_id, reject_add_request=False, bot=None):
            self.calls.append(('set_group_kick', group_id, user_id, reject_add_request, bot))
            return {'ok': True}

        def set_group_card(self, group_id, user_id, card, bot=None):
            self.calls.append(('set_group_card', group_id, user_id, card, bot))
            return {'ok': True}

        def get_group_member_info(self, group_id, user_id, bot=None):
            self.calls.append(('get_group_member_info', group_id, user_id, bot))
            return {'ok': True}

    api = TypedApi()
    ctx = _ActCtx(api)
    ctx.ban(111, 222, duration=60)
    ctx.kick(111, 222)
    ctx.set_card(111, 222, 'nick')
    ctx.get_member_info(111, 222)

    assert api.calls == [
        ('set_group_ban', 111, 222, 60, None),
        ('set_group_kick', 111, 222, False, None),
        ('set_group_card', 111, 222, 'nick', None),
        ('get_group_member_info', 111, 222, None),
    ], api.calls


class _TaskCtx(PluginEventsMixin):
    """只提供任务注册所需字段的最小 ctx。"""

    def __init__(self):
        self._plugin_name = 'plugin-r26'
        self._tasks = []
        self._register_journal = []
        self._journal_enabled = True


def test_task_accepts_partial_and_callable_object_executors():
    """partial 没有 __name__，可调用对象也可能没有；注册必须成功且留下可用名字。"""
    ctx = _TaskCtx()

    ctx.task('* * * * *', functools.partial(lambda: None))
    assert ctx._tasks[0]['handler_name'] == '<lambda>'

    class Job:
        def __call__(self):
            return None

    ctx.task('0 * * * *', Job())
    assert ctx._tasks[1]['handler_name'] == 'Job'
