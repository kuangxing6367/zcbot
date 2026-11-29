"""第 23 轮 P1 回归：提示去重表上限 / 本地路径来源校验 / 订阅者超时。"""
import asyncio

from framework.messaging.event_bus import EventBus
from framework.messaging.inbound_guard import InboundGuard
from framework.messaging.media_io import download


def test_notified_table_bounded_and_sweep_drops_expired():
    guard = InboundGuard({
        'dedup_window': 0,
        'rate_limit': {
            'enabled': True,
            'window': 60,
            'user_per_min': 1,
            'action': 'notify',
        },
    })
    for uid in range(6000):
        ev = {'post_type': 'message', 'user_id': f'u{uid}', 'message_type': 'private'}
        guard.check(ev)   # 占用窗口
        guard.check(ev)   # 触顶，写入一条提示去重键

    assert len(guard._notified) <= guard._NOTIFIED_CAP, (
        '提示去重表必须像 _hits 一样有固定上界，不能随用户数无限增长')

    for key in guard._notified:
        guard._notified[key] = 0.0   # 人为置为逻辑过期
    guard.sweep()
    assert guard._notified == {}, 'sweep() 必须清除已过期的提示去重项'


def test_message_local_path_is_rejected_by_default(tmp_path):
    victim = tmp_path / 'victim.txt'
    victim.write_bytes(b'secret-content')
    out = tmp_path / 'out'

    res = download({'type': 'file', 'data': {'path': str(victim)}}, dest_dir=str(out))
    assert res['status'] == 'rejected', res
    assert res['rejected_reason'] == 'LOCAL_PATH_NOT_TRUSTED'
    assert not list(out.iterdir()), '被拒绝后目标目录不应出现复制品'

    res_file_uri = download(
        {'type': 'file', 'data': {'file': victim.as_uri()}}, dest_dir=str(out))
    assert res_file_uri['status'] == 'rejected', res_file_uri
    assert not list(out.iterdir()), 'file:// 分支同样不得复制未授信的本地文件'


def test_trusted_local_path_still_downloads(tmp_path):
    trusted = tmp_path / 'trusted'
    trusted.mkdir()
    src = trusted / 'note.txt'
    src.write_bytes(b'allowed-bytes')
    out = tmp_path / 'out'

    res = download({'type': 'file', 'data': {'path': str(src)}},
                   dest_dir=str(out), trusted_dirs=[str(trusted)])
    assert res['status'] == 'ok', res
    with open(res['path'], 'rb') as f:
        assert f.read() == b'allowed-bytes'

    sibling = tmp_path / 'trusted-backup'
    sibling.mkdir()
    outside = sibling / 'secret.txt'
    outside.write_bytes(b'must-not-leak')
    denied = download({'type': 'file', 'data': {'path': str(outside)}},
                      dest_dir=str(out), trusted_dirs=[str(trusted)])
    assert denied['status'] == 'rejected', '仅前缀相同的兄弟目录不算可信'


async def test_blocking_subscriber_times_out_and_others_still_run():
    assert EventBus().handler_timeout == 30.0, '默认必须有超时兜底'
    bus = EventBus(handler_timeout=0.05)
    seen = []

    async def blocked(_payload):
        await asyncio.Event().wait()

    async def healthy(payload):
        seen.append(payload['n'])
        return True

    bus.subscribe('message', 'blocked', blocked)
    bus.subscribe('message', 'healthy', healthy)

    handled = await asyncio.wait_for(bus.aemit('message', {'n': 7}), timeout=2.0)
    assert handled is True, '超时订阅者不能改变其它订阅者的处理结果'
    assert seen == [7], '超时的订阅者不得阻断后续订阅者'
    timeouts = [d for d in bus.dead_letters() if d['reason'] == 'handler_timeout']
    assert len(timeouts) == 1 and timeouts[0]['plugin_name'] == 'blocked'
    assert bus.causal_stats()['total_handler_failures'] == 1
