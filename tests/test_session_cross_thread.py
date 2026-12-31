"""多轮会话跨线程唤醒与 create_session 多轮投递回归。

on_raw_message 由框架在工作线程（asyncio.to_thread）调用；直接在工作线程对
主循环的 asyncio.Future 调 set_result() 不会唤醒事件循环，await 只能干等到
超时/熔断。同时 Session.wait() 每轮必须把新 future 注册回管理器，否则
create_session 的多轮 ask 永远等不到回复。
"""
import asyncio
import threading

import core_plugins.session.main as session_main


class _Event:
    group_id = 0
    is_group = False
    user_id = 1001


def test_wait_for_wakes_loop_from_worker_thread():
    mgr = session_main.SessionManager(object())

    async def scenario():
        task = asyncio.create_task(mgr.wait_for(None, _Event(), timeout=5))
        await asyncio.sleep(0)
        assert mgr.active_count() == 1
        raw = {'user_id': 1001, 'group_id': 0, 'message': '李四'}
        worker = threading.Thread(target=mgr.on_raw_message, args=(raw, 'bot'))
        worker.start()
        worker.join(5)
        assert not worker.is_alive()
        return await asyncio.wait_for(task, timeout=1.0)

    got = asyncio.run(scenario())
    assert got is not None and got['message'] == '李四'


def test_create_session_multi_round_wakes_across_threads():
    mgr = session_main.SessionManager(object())

    async def scenario():
        got = []
        async with mgr.session_context(None, _Event(), timeout=5) as sess:
            loop = asyncio.get_running_loop()
            for msg in ('张三', '18'):
                def deliver(n=msg):
                    raw = {'user_id': 1001, 'group_id': 0, 'message': n}
                    threading.Thread(
                        target=mgr.on_raw_message, args=(raw, 'bot')).start()
                loop.call_later(0.05, deliver)
                got.append(await asyncio.wait_for(sess.wait(timeout=2), timeout=1.0))
        return got

    results = asyncio.run(scenario())
    assert [r['message'] for r in results] == ['张三', '18']


def test_cleanup_wakes_waiter_from_other_thread():
    mgr = session_main.SessionManager(object())

    async def scenario():
        task = asyncio.create_task(mgr.wait_for(None, _Event(), timeout=5))
        await asyncio.sleep(0)
        with mgr._lock:
            for waiter in mgr._sessions.values():
                waiter['expires'] = 0
        worker = threading.Thread(target=mgr.cleanup)
        worker.start()
        worker.join(5)
        return await asyncio.wait_for(task, timeout=1.0)

    assert asyncio.run(scenario()) is None
