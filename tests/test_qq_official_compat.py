"""qq_official 兼容性修复的回归测试（频道接口 / 多媒体拆分 / 入站 @ / ark）。

对应四处历史缺陷：
  1. 频道会话被当成群发到 /v2/groups/（应为 /channels/{id}/messages）
  2. 一条消息多个媒体时只发第一个，其余静默丢弃
  3. content 里的 @ 标记不解析，插件判断不了是否被 @
  4. ark / embed 只定义常量、没有发送分支，被当文本降级

全部离线，不触网。
"""
import asyncio

from core_plugins.qq_official.main import (
    _MSG_TYPE_ARK,
    _MSG_TYPE_EMBED,
    QQOfficialAdapter,
    _fanout_messages,
    _split_content_mentions,
    normalize_event,
)
from framework.messaging.event import Event


def _adapter(**kw):
    return QQOfficialAdapter(None, app_id='appid', app_secret='secret', **kw)


# ── 1. 多富媒体拆分 ─────────────────────────────────────────────


def test_fanout_keeps_all_media():
    msg = [
        {'type': 'text', 'data': {'text': '看这两张'}},
        {'type': 'image', 'data': {'url': 'https://a/1.png'}},
        {'type': 'image', 'data': {'url': 'https://a/2.png'}},
    ]
    parts = _fanout_messages(msg)
    assert len(parts) == 2
    # 文本挂在第一条，且第一条只带一个媒体
    assert parts[0][0] == {'type': 'text', 'data': {'text': '看这两张'}}
    assert [s['data']['url'] for s in parts[0] if s['type'] == 'image'] == [
        'https://a/1.png']
    assert parts[1] == [{'type': 'image', 'data': {'url': 'https://a/2.png'}}]


def test_fanout_noop_for_single_media():
    msg = [{'type': 'image', 'data': {'url': 'https://a/1.png'}}]
    assert _fanout_messages(msg) == [msg]


def test_fanout_handles_plain_text():
    assert _fanout_messages('hello') == ['hello']


# ── 2. 入站 @ 结构化 ───────────────────────────────────────────


def test_split_mentions_preserves_order():
    segs, ids = _split_content_mentions(
        '你好 <qqbot-at-user id="U1" /> 在吗 <qqbot-at-everyone /> 结束')
    assert ids == ['U1']
    assert [s['type'] for s in segs] == ['text', 'at', 'text', 'at', 'text']
    assert segs[1]['data']['qq'] == 'U1'
    assert segs[3]['data']['everyone'] is True


def test_split_mentions_old_style():
    segs, ids = _split_content_mentions('<@!123456> 来')
    assert ids == ['123456']
    assert segs[0] == {'type': 'at', 'data': {'qq': '123456'}}


def test_normalize_event_sets_self_id_on_at_event():
    raw = {
        '_t': 'GROUP_AT_MESSAGE_CREATE',
        'id': 'm1',
        'group_openid': 'G1',
        'content': '<qqbot-at-user id="BOTOPENID" /> 帮助',
        'author': {'member_openid': 'U1', 'username': '张三'},
    }
    ev = normalize_event(raw, 'qq_official')
    # @ 事件里第一个 mention 就是机器人自身
    assert ev['self_id'] == 'BOTOPENID'
    assert ev['message']['mentions'] == ['BOTOPENID']


def test_normalize_event_no_self_id_for_plain_group_message():
    raw = {
        '_t': 'GROUP_MESSAGE_CREATE',
        'id': 'm2',
        'group_openid': 'G1',
        'content': '<qqbot-at-user id="U2" /> 你看',
        'author': {'member_openid': 'U1'},
    }
    ev = normalize_event(raw, 'qq_official')
    assert ev['self_id'] == ''


def test_normalize_incoming_builds_at_segments():
    segs = _adapter().normalize_incoming(
        {'content': '<qqbot-at-user id="U9" /> 在吗'})
    assert [s['type'] for s in segs] == ['at', 'text']
    assert segs[0]['data']['qq'] == 'U9'


def test_event_at_list_keeps_hex_openid():
    """QQ 官方 32 位 hex openid 不能被 int() 静默吞掉，应原样保留在 at_list。"""
    openid = 'a1b2c3d4e5f60718293a4b5c6d7e8f90'
    segs, _ = _split_content_mentions(
        f'你好 <qqbot-at-user id="{openid}" /> 在吗 <qqbot-at-everyone />')
    ev = Event({'message': segs, 'self_id': 'BOTOPENID'})
    assert ev.at_list == [openid]
    assert ev.at_all is True


def test_event_at_list_mixed_onebot_int_and_openid():
    """OneBot 数字 QQ 号仍转 int，开放平台 openid 保留 str，@全体不入列。"""
    segs = [
        {'type': 'at', 'data': {'qq': '10001'}},
        {'type': 'at', 'data': {'qq': 'AABBCCDDEEFF00112233445566778899'}},
        {'type': 'at', 'data': {'qq': 'all'}},
        {'type': 'text', 'data': {'text': '来'}},
    ]
    ev = Event({'message': segs})
    assert ev.at_list == [10001, 'AABBCCDDEEFF00112233445566778899']
    assert ev.at_all is True


# ── 3. 频道走独立接口 ─────────────────────────────────────────


def test_channel_send_uses_channels_endpoint():
    ad = _adapter()
    ad._channel_convs['CH1'] = 1
    calls = {}

    def fake_api(method, path, **kw):
        calls['method'] = method
        calls['path'] = path
        calls['body'] = kw.get('json_body')
        return {'id': 'x'}

    ad._api_request = fake_api
    r = asyncio.run(ad._send_group('CH1', [
        {'type': 'text', 'data': {'text': 'hi'}},
        {'type': 'image', 'data': {'url': 'https://a/1.png'}},
    ]))
    assert r['status'] == 'ok'
    assert calls['path'] == '/channels/CH1/messages'
    body = calls['body']
    # 频道接口不接受 msg_type，图片走 image 字段
    assert 'msg_type' not in body
    assert body['image'] == 'https://a/1.png'
    assert body['content'] == 'hi'


def test_group_send_still_uses_v2_groups():
    ad = _adapter()
    calls = {}

    def fake_api(method, path, **kw):
        calls['path'] = path
        return {'id': 'x'}

    ad._api_request = fake_api
    asyncio.run(ad._send_group('G1', 'hi'))
    assert calls['path'] == '/v2/groups/G1/messages'


def test_channel_rejects_local_image():
    ad = _adapter()
    ad._channel_convs['CH1'] = 1
    ad._api_request = lambda *a, **k: {'id': 'x'}
    r = asyncio.run(ad._send_group(
        'CH1', [{'type': 'image', 'data': {'file': 'C:/tmp/a.png'}}]))
    assert r['status'] == 'failed'
    assert 'http' in r['msg']


# ── 4. ark / embed 分支 ────────────────────────────────────────


def test_build_body_ark():
    ad = _adapter()
    body, err = asyncio.run(ad._build_body(
        'G1', [{'type': 'ark', 'data': {'template_id': 37, 'kv': []}}],
        '', is_group=True))
    assert err == ''
    assert body['msg_type'] == _MSG_TYPE_ARK
    assert body['ark']['template_id'] == 37


def test_build_body_embed():
    ad = _adapter()
    body, err = asyncio.run(ad._build_body(
        'G1', [{'type': 'embed', 'data': {'title': 't'}}], '', is_group=True))
    assert err == ''
    assert body['msg_type'] == _MSG_TYPE_EMBED
    assert body['embed']['title'] == 't'
