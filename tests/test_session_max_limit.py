"""会话数硬上限：清理后仍满必须拒绝新建（round 64 P2）。

此前达到 _MAX_SESSIONS 时只清理一次过期会话，若剩余全是未过期会话，
新会话仍会被接纳，上限形同虚设。返回 None 与 wait_for 超时语义一致。
"""
import asyncio

import core_plugins.session.main as session_main


def test_wait_for_rejects_when_still_full_after_cleanup(monkeypatch):
    mgr = session_main.SessionManager.__new__(session_main.SessionManager)
    import threading

    mgr._lock = threading.Lock()
    mgr._sessions = {f'k{i}': {'expires': 9999999999.0} for i in range(3)}
    monkeypatch.setattr(session_main, '_MAX_SESSIONS', 3)

    class _Event:
        group_id = 1
        is_group = True

    async def _run():
        return await mgr.wait_for(None, _Event(), timeout=1)

    assert asyncio.run(_run()) is None
    assert len(mgr._sessions) == 3
