"""
QQ 官方机器人接入端（qq_official）

走 QQ 开放平台官方 OpenAPI + WSS 网关（不依赖 botpy，仅用 websockets + requests）：
  1. getAppAccessToken 获取 access_token（7200s，自动刷新）
  2. GET /gateway/bot 取 WSS 地址，Hello → Identify → 心跳 → Dispatch
  3. 群/单聊事件归一化为内部事件 dict；出站 send_msg 翻回 OpenAPI

消息约定（内部）：
  - 群：message_type=group，group_id=group_openid，user_id=member_openid
  - 单聊：message_type=private，user_id=user_openid
  - 出站图片：base64:// / file:// / http(s) / 本地路径 → 群文件上传 → msg_type=7

配置（core_plugins.yaml → qq_official，默认 enabled: false）：
  app_id / app_secret / bot_name / intents / reconnect_interval

官方文档自相矛盾之处（2026-11 实核，bot.q.qq.com）：
  - 发送消息的 msg_type，接口页写 0=文本 / 2=Markdown / 7=富媒体 / 8=图文卡片(card)，
    而「消息类型总览」页（2026-07-23 更新）还停在「只有 0/2/3/7」。
    接口页才是新的：8 是 2026-10-28 新增的图文卡片，3/4 已不再支持发送。
    本端以接口页为准。
  - 图文卡片 card.type=tuwen 的 content 是硬约束：title 1-50、description 1-200、
    url/pic_url 必须 https 且 ≤1024，超一项整条 400，所以本地先做预检。
  - <qqbot-at-everyone /> 是 2026-10-26 新增，只对文本/markdown 生效，
    要求机器人是群管理员，且每个群每天只能发 1 次。
  - 域名自 2026-08-10 统一为 api.bot.qq.com；旧的 sandbox.api.sgroup.qq.com 已废。
"""
import asyncio
import base64
import hashlib
import itertools
import json
import logging
import platform
import re
import threading
import time
from collections import OrderedDict

import requests
import websockets

from framework.messaging.backoff import Backoff
from framework.messaging.backoff import now as _mono
from framework.messaging.protocol import ProtocolAdapter
from framework.security.hardening import sanitize_adapter_event

logger = logging.getLogger('zcbot')

# msg_seq：QQ 官方要求同一 msg_id 下 seq 不重复；秒级取模会同秒碰撞，用进程内计数器
_msg_seq_counter = itertools.count(1)


def _next_msg_seq() -> int:
    return (next(_msg_seq_counter) - 1) % 9999 + 1

__plugin_meta__ = {
    "name": "qq_official",
    "version": "1.1.0",
    "author": "ZCBOT",
    "desc": "QQ 官方机器人接入端：WSS 网关 + OpenAPI 收发",
    "priority": 5,
    "official": True,
    "process": "core",
}

# 官方接入域名（依据官方 changelog 20260810 与「接口调用与鉴权」页）：
#   2026-08-10 起所有接口调用域名统一为 api.bot.qq.com，
#   独立的沙箱域名 sandbox.api.sgroup.qq.com 已废弃，api.sgroup.qq.com 不再作为调用入口。
# 两者不是「主用 + 备用」关系：sgroup 是已下线域名，只在用户配置里显式指定时才会用到。
_API_BASE = 'https://api.bot.qq.com'
# 仅当用户把 api_base 配成旧域名时作为回退；默认路径永远不会请求它
_API_BASE_LEGACY = 'https://api.sgroup.qq.com'
_TOKEN_URL = f'{_API_BASE}/app/getAppAccessToken'
# 取令牌另有一个长期存在的入口（官方文档两处写法不一致，社区实现两者都在用）
_TOKEN_URL_ALT = 'https://bots.qq.com/app/getAppAccessToken'
_GATEWAY_URL = f'{_API_BASE}/gateway/bot'

# GROUP_AND_C2C_EVENT(1<<25)：群 @/全量 + 单聊 + 群/好友生命周期
# INTERACTION(1<<26)：互动事件（按钮回调、快捷菜单、消息反馈等）
# 两者都订阅才能既收消息又收按钮回调；只想收消息就把 intents 改回 33554432
_DEFAULT_INTENTS = (1 << 25) | (1 << 26)

# 需要 ACK 的互动类型：11=消息按钮回调，12=单聊快捷菜单回调。
# 其余（13 消息反馈 / 14 清空会话 / 18-20 授权等）官方明确无需回应，
# 回了反而报"已回应过"，所以不在自动 ACK 范围内。
_ACK_INTERACTION_TYPES = (11, 12)

# ── 出站消息类型（QQ 开放平台 msg_type）────────────────────────
_MSG_TYPE_TEXT = 0        # 纯文本
_MSG_TYPE_MARKDOWN = 2    # markdown（可带 keyboard / 模板）
_MSG_TYPE_ARK = 3         # ark 模板
_MSG_TYPE_EMBED = 4       # embed
_MSG_TYPE_MEDIA = 7       # 富媒体（图片/语音/视频/文件）
_MSG_TYPE_CARD = 8        # 卡片消息（card: {type, content}）

# ── 官方错误码（HTTP 200 也可能包业务错误，必须看 body 的 code/err_code）────
_ERR_TOKEN_EXPIRED = 11244        # token 失效 → 强制刷新后重试一次
_ERR_GROUP_REMOVED = 11255        # 机器人已被移出群（私域无群权限也会报）
_ERR_GROUP_LEFT = 40011026        # 机器人已退群/群已解散
_ERR_RATE_LIMITED = 40023001      # 接口频率限制
_ERR_VIOLATION = 40034006         # 消息内容违规被拦截

# 富媒体整体读内存的上限 = 官方硬限制 200MB（图片/视频/语音/文件同）
_MAX_MEDIA_BYTES = 200 * 1024 * 1024
# 直接上传二进制的官方上限：file_data 超过 5MB 必须改 URL 上传或分片上传
_MEDIA_DIRECT_MAX = 5 * 1024 * 1024
# 分片秒传判断用的前 N 字节（官方写明 10002432 字节 ≈ 9.54MB）
_MD5_10M_BYTES = 10002432

# 消息段类型 → 上传 file_type（1图 2视频 3语音 4文件）
_FILE_TYPE = {'image': 1, 'video': 2, 'record': 3, 'voice': 3, 'file': 4}
_MEDIA_SEGS = ('image', 'record', 'voice', 'video', 'file')


def _human_size(n: int) -> str:
    """字节数 → 可读尺寸。

    不用首数取整的 ``n // 1024 // 1024``：上限被压小（测试或用户配置）时
    会算出「超过 0MB 上限」这种没法看的提示。
    """
    n = int(n or 0)
    for unit, base in (('GB', 1024 ** 3), ('MB', 1024 ** 2), ('KB', 1024)):
        if n >= base:
            val = n / base
            return (f'{int(val)} {unit}' if val == int(val)
                    else f'{val:.1f} {unit}')
    return f'{n} 字节'
# 段类型 → 上传文件后缀（用于 multipart 文件名，服务端按后缀识别）
_MEDIA_EXT = {'image': 'png', 'video': 'mp4', 'record': 'silk',
              'voice': 'silk', 'file': 'bin'}

# ── 入站事件分类 ──────────────────────────────────────────────
# 注意：DIRECT_MESSAGE_CREATE / MESSAGE_CREATE 不在默认 intents
# （1<<25|1<<26）里，需在配置里追加 1<<12（私域频道私信）/ 1<<9（私域频道）
# 并申请对应权限才会真的推送；GROUP_MESSAGE_CREATE 官方无此事件名，保留仅容错。
_MESSAGE_EVENTS = frozenset({
    'GROUP_AT_MESSAGE_CREATE', 'GROUP_MESSAGE_CREATE',
    'C2C_MESSAGE_CREATE', 'DIRECT_MESSAGE_CREATE', 'MESSAGE_CREATE',
})
_INTERACTION_EVENT = 'INTERACTION_CREATE'
# 生命周期类：机器人进/出群、好友、群成员增减、消息拒绝/接收、订阅状态
_LIFECYCLE_EVENTS = {
    'GROUP_ADD_ROBOT': 'group_add_robot',
    'GROUP_DEL_ROBOT': 'group_del_robot',
    'GROUP_MSG_REJECT': 'group_msg_reject',
    'GROUP_MSG_RECEIVE': 'group_msg_receive',
    'C2C_MSG_REJECT': 'c2c_msg_reject',
    'C2C_MSG_RECEIVE': 'c2c_msg_receive',
    'GROUP_MEMBER_ADD': 'group_increase',
    'GROUP_MEMBER_REMOVE': 'group_decrease',
    'FRIEND_ADD': 'friend_add',
    'FRIEND_DEL': 'friend_del',
    'GROUP_JOIN_REQUEST': 'group_join_request',
    'SUBSCRIBE_MESSAGE_STATUS': 'subscribe_status',
}

_B64_RE = re.compile(r'^base64://([A-Za-z0-9+/=\s]+)$', re.DOTALL)
_CQ_IMAGE_RE = re.compile(
    r'\[CQ:image,file=([^\],]+)(?:,([^\]]*))?\]', re.IGNORECASE)


def _extract_b64(data: str) -> str | None:
    if not isinstance(data, str):
        return None
    m = _B64_RE.match(data.strip())
    if m:
        return re.sub(r'\s+', '', m.group(1))
    s = re.sub(r'\s+', '', data)
    if len(s) >= 16 and len(s) % 4 == 0 and re.fullmatch(r'[A-Za-z0-9+/=]+', s):
        try:
            base64.b64decode(s, validate=True)
            return s
        except Exception as _exc:
            logger.debug('[_extract_b64] 捕获异常后按降级路径继续: %s', _exc)
            return None
    return None


def _b64_to_bytes(b64: str) -> bytes | None:
    try:
        return base64.b64decode(re.sub(r'\s+', '', b64))
    except Exception as _exc:
        logger.debug('[_b64_to_bytes] 捕获异常后按降级路径继续: %s', _exc)
        return None


def _read_file_bytes(path: str) -> bytes | None:
    """线程池内读文件（async 路径避免阻塞事件循环）"""
    try:
        with open(path, 'rb') as f:
            return f.read()
    except Exception as _exc:
        logger.debug('[_read_file_bytes] 捕获异常后按降级路径继续: %s', _exc)
        return None


def _sniff_image_mime(data: bytes) -> str:
    if data[:8] == b'\x89PNG\r\n\x1a\n':
        return 'image/png'
    if data[:2] == b'\xff\xd8':
        return 'image/jpeg'
    if data[:6] in (b'GIF87a', b'GIF89a'):
        return 'image/gif'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    return 'image/png'


_IMG_EXT = {'image/png': 'png', 'image/jpeg': 'jpg',
            'image/gif': 'gif', 'image/webp': 'webp'}


def _image_filename(mime: str) -> str:
    """按嗅探到的 mime 定上传文件名扩展名（群/单聊上传统一用，不再硬编码 .png）"""
    return f'image.{_IMG_EXT.get(mime, "png")}'


class _ApiError(RuntimeError):
    """官方 API 业务错误：携带 body 里的 code / err_code 供调用方分类处理。"""

    def __init__(self, method: str, path: str, body):
        self.body = body if isinstance(body, dict) else {}
        code = self.body.get('code', self.body.get('err_code', ''))
        err_code = self.body.get('err_code', code)
        message = self.body.get('message', '') or str(body)
        super().__init__(f'{method} {path} -> code={code} err_code={err_code}: '
                         f'{message[:300]}')
        self.code = str(code)
        self.err_code = str(err_code)


def _resp_error_code(body) -> str:
    """取官方错误响应里的业务码（code 与 err_code 都可能是数字或字符串）。"""
    if not isinstance(body, dict):
        return ''
    code = body.get('code', body.get('err_code', ''))
    return '' if code in (None, 0, '0') else str(code)


def normalize_message(message):
    """出站消息归一化：CQ 码 / 消息段里的 base64 图片统一抽出。"""
    if isinstance(message, list):
        out = []
        for seg in message:
            if not isinstance(seg, dict):
                out.append(seg)
                continue
            seg = dict(seg)
            data = dict(seg.get('data') or {})
            if seg.get('type') == 'image':
                file = data.get('file') or data.get('url') or ''
                b64 = _extract_b64(str(file))
                if b64:
                    data['file'] = f'base64://{b64}'
                    data['base64'] = b64
                    data.pop('url', None)
            out.append({'type': seg.get('type', 'text'), 'data': data})
        return out

    if not isinstance(message, str):
        return message

    if 'base64://' not in message and not _CQ_IMAGE_RE.search(message):
        return message

    stripped = message.strip()
    if stripped.startswith('base64://'):
        b64 = _extract_b64(stripped)
        if b64:
            return [{'type': 'image',
                     'data': {'file': f'base64://{b64}', 'base64': b64}}]

    parts = []
    last = 0
    for m in _CQ_IMAGE_RE.finditer(message):
        head = message[last:m.start()]
        if head:
            parts.append({'type': 'text', 'data': {'text': head}})
        file = m.group(1)
        b64 = _extract_b64(file)
        img = {'file': f'base64://{b64}', 'base64': b64} if b64 else {'file': file}
        if not b64 and m.group(2):
            for kv in m.group(2).split(','):
                if '=' in kv:
                    k, v = kv.split('=', 1)
                    img.setdefault(k.strip(), v.strip())
        parts.append({'type': 'image', 'data': img})
        last = m.end()
    tail = message[last:]
    if tail:
        parts.append({'type': 'text', 'data': {'text': tail}})
    return parts or message


def _message_to_text(message) -> str:
    """把出站 message 压成纯文本（QQ 富媒体另走 media）。"""
    if message is None:
        return ''
    if isinstance(message, str):
        return message
    if isinstance(message, list):
        texts = []
        for seg in message:
            if not isinstance(seg, dict):
                texts.append(str(seg))
                continue
            if seg.get('type') in ('text', 'at', 'node'):
                data = seg.get('data') or {}
                t = data.get('text') or data.get('name') or ''
                if t:
                    texts.append(str(t))
        return ''.join(texts)
    return str(message)


def _first_image(message) -> dict | None:
    """取出第一个 image 段（含 CQ 码转段后的）。"""
    if isinstance(message, str):
        message = normalize_message(message)
    if not isinstance(message, list):
        return None
    for seg in message:
        if isinstance(seg, dict) and seg.get('type') == 'image':
            return seg.get('data') or {}
    return None


def _first_media(message):
    """取出第一个富媒体段（图/语音/视频/文件），没有则返回 None。

    返回 (seg_type, data_dict)。文本段之外的段按 _MEDIA_SEGS 顺序优先取第一个。
    """
    if isinstance(message, str):
        message = normalize_message(message)
    if not isinstance(message, list):
        return None
    for seg in message:
        if isinstance(seg, dict) and seg.get('type') in _MEDIA_SEGS:
            return seg.get('type'), dict(seg.get('data') or {})
    return None


def _split_outgoing(message):
    """把出站消息拆成 (文本, 富媒体段, markdown文本, 按钮行, 卡片, 提示键盘)。

    这一段存在的理由：QQ 官方一条消息只能带一种主体（文本 / markdown /
    媒体 / 卡片），所以插件塞进来的混合内容必须先拆干净，再决定 msg_type。
    优先级：markdown > 卡片 > 富媒体 > 文本（按钮/提示键盘作为附属字段）。
    """
    if isinstance(message, str):
        message = normalize_message(message)
    if not isinstance(message, list):
        message = [{'type': 'text', 'data': {'text': _message_to_text(message)}}] \
            if message is not None else []

    texts, markdown, buttons, media = [], None, None, None
    card = None
    prompt_buttons = None
    for seg in message:
        if not isinstance(seg, dict):
            texts.append(str(seg))
            continue
        seg_type = seg.get('type') or 'text'
        data = dict(seg.get('data') or {})
        if seg_type == 'text':
            texts.append(str(data.get('text') or ''))
        elif seg_type == 'at':
            # 官方群/单聊不支持 CQ:at 语法，只有 @全体 有专门标签：
            # 2026-10-26 起文本/markdown 支持 <qqbot-at-everyone />，
            # 条件是机器人是群管理员、且每群每天只能发 1 次。
            if data.get('everyone') or str(data.get('qq') or '') == 'all' \
                    or str(data.get('name') or '') in ('全体成员', '所有人'):
                texts.append('<qqbot-at-everyone />')
            else:
                # 单个用户没有官方语法，退化成 @昵称 文本，避免整条消息被吞
                texts.append('@' + str(data.get('name') or data.get('qq') or ''))
        elif seg_type == 'markdown':
            markdown = str(data.get('content') or data.get('text') or '')
        elif seg_type == 'card':
            card = data
        elif seg_type in ('keyboard', 'buttons'):
            buttons = data.get('buttons') or data.get('rows') or []
        elif seg_type in ('prompt_keyboard', 'prompt_buttons'):
            prompt_buttons = data.get('buttons') or data.get('rows') or []
        elif seg_type in _MEDIA_SEGS and media is None:
            media = (seg_type, data)
    return (''.join(texts).strip(), media, markdown, buttons,
            card, prompt_buttons)


def _fanout_messages(message):
    """按「一条消息只能带一个富媒体」把出站消息拆成多条。

    QQ 官方群/单聊一条消息只接受一个 media，频道也只接受一个 image。
    原实现 `_split_outgoing` 只取第一个媒体、其余**静默丢弃**——插件发
    「图1 + 图2」实际只出去一张，日志里还看不出来。这里把多余媒体各自
    拆成独立消息依次发送，文本/按钮/卡片等仍挂在第一条上。
    """
    if isinstance(message, str):
        message = normalize_message(message)
    if not isinstance(message, list):
        return [message]
    media_idx = [i for i, seg in enumerate(message)
                 if isinstance(seg, dict)
                 and (seg.get('type') or '') in _MEDIA_SEGS]
    if len(media_idx) <= 1:
        return [message]
    keep = [seg for i, seg in enumerate(message) if i not in set(media_idx)]
    parts = [[*keep, message[media_idx[0]]]]
    parts += [[message[i]] for i in media_idx[1:]]
    return parts


def _pick_ark_embed(message):
    """取出 ark / embed 段（QQ 官方 msg_type=3/4 的独立主体）。

    这两个类型此前只定义了常量（_MSG_TYPE_ARK / _MSG_TYPE_EMBED），
    `_build_body` 没有对应分支，插件写 ark 段会被当普通文本降级——调用成功
    但内容走样，是最难查的一类失败。
    """
    ark = embed = None
    if not isinstance(message, list):
        return None, None
    for seg in message:
        if not isinstance(seg, dict):
            continue
        stype = seg.get('type') or ''
        data = seg.get('data') or {}
        if stype == 'ark' and ark is None:
            ark = data.get('ark') or data.get('template') or data
        elif stype == 'embed' and embed is None:
            embed = data.get('embed') or data
    return ark, embed


def _check_tuwen_card(content: dict) -> str:
    """图文卡片（msg_type=8, card.type=tuwen）的本地预检。

    官方对四个字段都是硬约束，超一个字符就整条 400，且错误信息只有业务码；
    这里提前拦下来，把「哪里不对、限制多少」直接说清楚。
    """
    if not isinstance(content, dict):
        return '图文卡片 content 必须是对象（含 title/description/url/pic_url）'
    checks = (('title', 50, '标题'), ('description', 200, '描述'),
              ('url', 1024, '链接'), ('pic_url', 1024, '图片地址'))
    for key, limit, label in checks:
        val = content.get(key)
        if not isinstance(val, str) or not val.strip():
            return f'图文卡片缺少 {label}（{key}）'
        if len(val) > limit:
            return f'图文卡片 {label}（{key}）超过 {limit} 字符（当前 {len(val)}）'
        if key in ('url', 'pic_url') and not val.lower().startswith('https://'):
            return f'图文卡片 {label}（{key}）必须是 https 链接'
    return ''


def build_keyboard(buttons) -> dict | None:
    """把简洁按钮定义翻成 QQ InlineKeyboard 结构。

    入参形态（两种都收）：
      1. 扁平列表：[{'text':'点我', 'data':'do_thing'}, ...]      → 一行
      2. 分行列表：[[{...}, {...}], [{...}]]                     → 多行
    按钮字段：text(文案) / data(回调数据) / link(跳转，优先) /
              style(0灰1蓝2红) / show(点击后文案) / id(可选)
    """
    if not buttons:
        return None
    if isinstance(buttons, dict):
        rows = buttons.get('rows') or buttons.get('buttons') or []
    elif isinstance(buttons, list):
        # 元素全是 dict → 扁平列表，视作单行；否则按"每行一个 list"处理
        dicts = [b for b in buttons if isinstance(b, dict)]
        flat = bool(dicts) and len(dicts) == len(buttons)
        rows = [buttons] if flat else buttons
    else:
        return None

    built_rows, next_id = [], 0
    for row in rows:
        if isinstance(row, dict):
            row = row.get('buttons') or row.get('btns') or [row]
        if not isinstance(row, (list, tuple)):
            continue
        items = []
        for btn in row:
            if not isinstance(btn, dict):
                continue
            action = {'type': 2, 'data': str(btn.get('data') or '')}
            if btn.get('link'):
                action = {'type': 0, 'data': str(btn['link'])}
            if btn.get('enter') is True and action['type'] == 2:
                action['type'] = 1        # 回车即发送
            render = {
                'label': str(btn.get('text') or btn.get('label') or '按钮'),
                'style': int(btn.get('style', 1) or 0),
            }
            if btn.get('show'):
                render['visited_label'] = str(btn['show'])
            item = {
                'id': str(btn.get('id') if btn.get('id') not in (None, '')
                          else next_id),
                'render_data': render,
                'action': action,
            }
            if btn.get('reply') is True:
                action['reply'] = True
            if btn.get('group_id') is not None:
                item['group_id'] = btn['group_id']
            next_id += 1
            items.append(item)
        if items:
            built_rows.append({'buttons': items})
    if not built_rows:
        return None
    return {'content': {'rows': built_rows}}


_AUDIO_EXTS = ('mp3', 'wav', 'ogg', 'flac', 'm4a', 'amr')


def _sniff_audio_mime(raw: bytes) -> str:
    """按文件头嗅探常见音频格式；识别不了返回空串由调用方回落。"""
    if not raw:
        return ''
    head = raw[:16]
    # MP3：ID3 容器头，或 MPEG 音频帧同步（11 位全 1 + 版本/层位合法）
    if head.startswith(b'ID3'):
        return 'audio/mpeg'
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        return 'audio/mpeg'
    if head.startswith(b'RIFF') and raw[8:12] == b'WAVE':
        return 'audio/wav'
    if head.startswith(b'OggS'):
        return 'audio/ogg'
    if head.startswith(b'fLaC'):
        return 'audio/flac'
    # AMR 窄带/宽带
    if head.startswith(b'#!AMR'):
        return 'audio/amr'
    return ''


def _mime_for(seg_type: str, raw: bytes, filename: str = '') -> str:
    """按段类型与真实内容定上传 mime。

    语音段不再无条件写死 audio/silk：QQ 官方侧同样接受 mp3 / wav / ogg 等，
    内容真是这些格式时必须如实标注，否则服务端按 silk 解码会失败。
    文件名后缀优先（最可靠），其次嗅探文件头，都认不出才回落 silk
    （保持旧行为：OneBot 的 record 默认就是 silk）。
    """
    if seg_type == 'image':
        return _sniff_image_mime(raw)
    if seg_type == 'video':
        return 'video/mp4'
    ext = (filename.rsplit('.', 1)[-1] if '.' in filename else '').lower()
    if ext in _AUDIO_EXTS:
        # mp3 的规范 mime 是 audio/mpeg；其余沿用 audio/<ext>
        return 'audio/mpeg' if ext == 'mp3' else f'audio/{ext}'
    sniffed = _sniff_audio_mime(raw)
    if sniffed:
        # mp3 的 mime 官方用 audio/mpeg，不是 audio/mp3
        return sniffed
    if seg_type in ('record', 'voice'):
        return 'audio/silk'
    return 'application/octet-stream'


def _media_name(seg_type: str, mime: str, filename: str = '') -> str:
    """上传时的 multipart 文件名（必须带正确后缀，QQ 侧按后缀判定类型）"""
    if filename:
        return filename
    if seg_type == 'image':
        return _image_filename(mime)
    # 语音后缀必须与 mime 一致：服务端按后缀判定类型，
    # audio/mpeg 配 file.silk 会让 mp3 被当 silk 解码。
    if seg_type in ('record', 'voice') and mime.startswith('audio/'):
        subtype = mime.split('/', 1)[1]
        # audio/mpeg → mp3，其余子类型直接作后缀
        ext = 'mp3' if subtype == 'mpeg' else subtype
        return f'file.{ext}'
    return f'file.{_MEDIA_EXT.get(seg_type, "bin")}'


def normalize_interaction(raw: dict, bot_name: str) -> dict | None:
    """INTERACTION_CREATE（按钮回调等）→ 内部 notice 事件 dict。

    回调体：d.id 为 interaction_id（同时是被动回复用的 event_id），
    d.data.resolved.button_data 是按钮携带的数据，d.chat_type/scene 区分群与单聊。
    """
    if not isinstance(raw, dict):
        return None
    d = raw.get('d') if isinstance(raw.get('d'), dict) else raw
    data = d.get('data') if isinstance(d.get('data'), dict) else {}
    resolved = data.get('resolved') if isinstance(data.get('resolved'), dict) else {}
    group_openid = d.get('group_openid') or d.get('group_id') or ''
    user_id = (d.get('group_member_openid') or d.get('user_openid')
               or ((d.get('author') or {}) or {}).get('id') or '')
    is_group = bool(group_openid) or str(d.get('chat_type')) == '1' \
        or d.get('scene') == 'group'
    return {
        'type': 'notice',
        'notice_type': 'interaction',
        'bot_name': bot_name,
        'user_id': user_id,
        'group_id': group_openid or None,
        'message_id': d.get('id') or '',
        'interaction_id': d.get('id') or '',
        'interaction_type': int(d.get('type') or 0),
        'button_data': str(resolved.get('button_data') or ''),
        'button_id': str(resolved.get('button_id') or ''),
        'feature_id': str(resolved.get('feature_id') or ''),
        'scene': d.get('scene') or ('group' if is_group else 'c2c'),
        'timestamp': d.get('timestamp') or '',
        'message_type': 'group' if is_group else 'private',
        'adapter': 'qq_official',
        'qq_event': _INTERACTION_EVENT,
        'raw': d,
    }


def normalize_notice(raw: dict, bot_name: str, notice_type: str,
                     event_t: str) -> dict | None:
    """QQ 生命周期事件 → 内部 notice 事件 dict（走框架的 notice.* 事件总线）。"""
    if not isinstance(raw, dict):
        return None
    d = raw.get('d') if isinstance(raw.get('d'), dict) else raw
    group_openid = d.get('group_openid') or d.get('group_id') or ''
    op = d.get('op_member_openid') or d.get('op_user_openid') or ''
    target = (d.get('target_openid') or d.get('user_openid')
              or d.get('member_openid') or d.get('group_member_openid') or '')
    return {
        'type': 'notice',
        'notice_type': notice_type,
        'bot_name': bot_name,
        'user_id': target or op,
        'operator_id': op,
        'group_id': group_openid or None,
        'sub_type': notice_type,
        'timestamp': d.get('timestamp') or '',
        'adapter': 'qq_official',
        'qq_event': event_t,
        'raw': d,
    }


# 入站 @ 标记：群/频道用 <qqbot-at-user id="OPENID" />，@全体 是
# <qqbot-at-everyone />，频道另有老式 <@!123>。
_AT_ANY_RE = re.compile(
    r'<qqbot-at-user\s+id="([^"]*)"\s*/?>'
    r'|<qqbot-at-everyone\s*/?>'
    r'|<@!?(\d+)>',
    re.IGNORECASE)

# 这些事件本身就代表「@了机器人」（群/频道 @ 事件、频道私信），
# 私聊与群普通消息则不是。
_AT_BOT_EVENTS = frozenset({
    'GROUP_AT_MESSAGE_CREATE', 'AT_MESSAGE_CREATE', 'DIRECT_MESSAGE_CREATE',
})


def _split_content_mentions(content):
    """把 content 里的 @ 标记按出现顺序切成 text / at 段。

    QQ 官方不把 @ 放在结构化字段里，而是编进 content 文本：
      · `<qqbot-at-user id="OPENID" />` —— 被 @ 的人（openid）
      · `<qqbot-at-everyone />`        —— @全体
      · `<@!123>`                      —— 频道老式写法
    原实现把整段 content 当一个 text 段，插件只能靠字符串匹配猜「有没有 @ 我」，
    昵称一改就失效。这里切成规范 at 段，`ev.at_list` / `ev.has_at` 直接可用。

    :return: (segments, mention_ids)；mention_ids 按出现顺序，供判定 self_id
    """
    text = content or ''
    segs, ids = [], []
    pos = 0
    for m in _AT_ANY_RE.finditer(text):
        if m.start() > pos:
            segs.append({'type': 'text',
                         'data': {'text': text[pos:m.start()]}})
        if m.group(1) is not None:
            ids.append(m.group(1))
            segs.append({'type': 'at', 'data': {'qq': m.group(1)}})
        elif m.group(2) is not None:
            ids.append(m.group(2))
            segs.append({'type': 'at', 'data': {'qq': m.group(2)}})
        else:
            segs.append({'type': 'at',
                         'data': {'qq': 'all', 'everyone': True}})
        pos = m.end()
    if pos < len(text):
        segs.append({'type': 'text', 'data': {'text': text[pos:]}})
    return segs, ids


def normalize_event(raw: dict, bot_name: str) -> dict | None:
    """QQ 官方 Dispatch d → 框架内部事件 dict。"""
    if not isinstance(raw, dict):
        return None
    # 上层传入的可能是完整 payload 或已拆出的 d
    event_t = raw.get('_t') or raw.get('t')
    d = raw.get('d') if isinstance(raw.get('d'), dict) else raw
    if event_t in (None, '', 'READY', 'RESUMED'):
        if event_t in ('READY', 'RESUMED'):
            return None
        # 纯 d 且无事件名：尝试按消息字段识别
        if not (d.get('group_openid') or d.get('content') is not None
                or (d.get('author') or {}).get('id')):
            return None

    author = d.get('author') or {}
    content = d.get('content') or ''
    # @ 标记在 content 文本里，先切出来：既用于段列表，也用于判定 self_id
    _content_segs, _mention_ids = _split_content_mentions(content)
    # 「@了机器人」的事件类型里，第一个 mention 就是机器人自身（QQ 把触发
    # 的那次 @ 排在最前），据此给出 self_id，让 ev.has_at_bot 真正可用。
    _self_id = (_mention_ids[0]
                if (event_t in _AT_BOT_EVENTS and _mention_ids) else '')
    attachments = d.get('attachments') or []
    msg_id = d.get('id') or ''
    group_openid = d.get('group_openid') or ''
    user_openid = author.get('user_openid') or author.get('id') or ''
    member_openid = author.get('member_openid') or author.get('id') or ''

    # 附件 URL 清单（仅用于 raw_message 可读提示；结构化透传走 message dict）
    urls = []
    for att in attachments or []:
        if isinstance(att, dict) and att.get('url'):
            urls.append(att['url'])

    # 频道消息：channel_id 当群
    channel_id = d.get('channel_id') or ''
    guild_id = d.get('guild_id') or ''

    if group_openid or channel_id:
        message_type = 'group'
        group_id = group_openid or channel_id
        user_id = member_openid or user_openid
    else:
        message_type = 'private'
        group_id = None
        user_id = user_openid or member_openid

    event = {
        'type': 'message',
        'message_type': message_type,
        'sub_type': '',
        'bot_name': bot_name,
        'user_id': user_id,
        'group_id': group_id,
        'message_id': msg_id,
        # 带附件/带 @ 时 message 用 dict 透传原始结构，让 contract 走
        # adapter.normalize_incoming(dict) 翻成规范媒体段（此前把 URL 拼进
        # 文本字符串，段转换成了永远走不到的死路径）
        'message': {'content': content, 'attachments': attachments,
                    'mentions': _mention_ids}
                   if (attachments or _mention_ids) else content,
        # 机器人自身标识：@ 事件取第一个 mention，让 has_at_bot 可判定
        'self_id': _self_id,
        # raw_message 保持纯文本可读口径：附件 URL 以换行缀在正文后
        'raw_message': (content + '\n' + '\n'.join(urls)) if urls else content,
        'sender': {
            'user_id': user_id,
            'nickname': author.get('username') or str(user_id),
            'role': author.get('member_role') or '',
        },
        'adapter': 'qq_official',
        # 供被动回复：原消息 id / 事件 id
        'reply_msg_id': msg_id,
        'event_id': raw.get('id') or d.get('event_id') or '',
        'guild_id': guild_id,
        # 附件结构化透传（content 仍是纯文本，插件可另读 attachments）
        'attachments': attachments,
        'raw': d,
    }
    if event_t:
        event['qq_event'] = event_t
    return event


class QQOfficialAdapter(ProtocolAdapter):
    """QQ 官方机器人：WSS 收事件 + OpenAPI 发消息"""

    adapter_id = 'qq_official'

    # 互动回调是否自动 ACK（关掉则由插件自行调用 ack_interaction）
    auto_ack_interaction = True
    # 生命周期事件（进/出群、好友、成员增减）是否转成 notice 分发
    enable_notice_events = True

    def __init__(self, framework, app_id: str, app_secret: str,
                 bot_name: str = 'qq_official', intents: int = None,
                 reconnect_interval: int = 5, api_base: str = _API_BASE):
        self.framework = framework
        self.app_id = str(app_id or '').strip()
        self.app_secret = str(app_secret or '').strip()
        self.bot_name = bot_name or 'qq_official'
        self.intents = int(intents) if intents else _DEFAULT_INTENTS
        self.reconnect_interval = max(1, int(reconnect_interval or 5))
        self._backoff = Backoff(base=self.reconnect_interval, maximum=60)
        self.api_base = (api_base or _API_BASE).rstrip('/')
        self._token_url = _TOKEN_URL
        # 只有用户显式配了旧域名时，才把统一域名当回退。
        # 反过来（默认走新域名、失败再试 sgroup）在今天是纯浪费：sgroup 已不是调用入口，
        # 每条请求先撞一次失效域名再重试，发送延迟直接翻倍。
        self.api_base_fallback = (_API_BASE
                                  if self.api_base != _API_BASE else '')
        if self.api_base == _API_BASE_LEGACY:
            logger.warning(
                'qq_official.api_base 指向旧域名 api.sgroup.qq.com，'
                '官方自 2026-08-10 起已统一为 api.bot.qq.com，建议清掉该配置')

        self._access_token = ''
        self._token_expire_at = 0.0
        self._ws = None
        self._connected = False
        self._closing = False
        self._supervisor = None
        self._heartbeat_task = None
        self._seq = None
        self._session_id = ''
        self._heartbeat_interval_ms = 41250
        # 被动回复缓存：{会话key: [(msg_id, ts, kind, author), ...]}
        # 一个会话保留多条：群里多人几乎同时发言时不能只有一个槽位，
        # 否则后来者会把前一条覆盖掉（引用错人 / 名额被同一个 msg_id 吃光）。
        self._pending_reply = {}
        self._reply_seq = {}            # {msg_id: 已回复次数}，官方按条计名额
        self._interaction_ids = OrderedDict()  # 互动回调 id：被动回复要走 event_id 字段
        self._seen_events = OrderedDict()   # event_id 幂等去重（Resume 重放/服务重发）
        # 频道会话集合：频道与群是两套接口（/channels/… vs /v2/groups/…），
        # 入站时记下哪些会话是频道，出站据此分支。用 OrderedDict 当有界集合。
        self._channel_convs = OrderedDict()
        self._boot_waiting = False
        self._token_lock = threading.Lock()  # 双路径刷新共用（async / to_thread 同步）
        self._loop = None
        self._http = requests.Session()

    # ── 连接自描述 ──────────────────────────────────────────────

    def get_connection_info(self) -> dict:
        hint = f"wss://…/websocket/（app_id: {self.app_id or '未配置'}）"
        return {
            'id': 'qq_official',
            'name': 'QQ 官方机器人',
            'config_section': 'qq_official',
            'fields': [
                {'key': 'app_id', 'label': 'AppID', 'type': 'string'},
                {'key': 'app_secret', 'label': 'AppSecret', 'type': 'password'},
                {'key': 'bot_name', 'label': 'Bot 名', 'type': 'string'},
                {'key': 'intents', 'label': 'Intents', 'type': 'number'},
                {'key': 'reconnect_interval', 'label': '重连间隔(秒)', 'type': 'number'},
            ],
            'restart_keys': ['app_id', 'app_secret', 'bot_name', 'intents'],
            'endpoint_hint': hint,
            'guide': 'QQ 开放平台创建机器人后填写 AppID/AppSecret；'
                     '本端经 getAppAccessToken + /gateway/bot 建立 WSS，'
                     '群消息走 group_openid、单聊走 user_openid。'
                     '出站图片支持 base64://（先传群文件再 msg_type=7）。',
            'status_extra': {
                'connected': self._connected,
                'app_id': self.app_id,
                'intents': self.intents,
                'token_valid': bool(self._access_token and
                                    time.time() < self._token_expire_at),
            },
        }

    # ── token / gateway ────────────────────────────────────────

    _TOKEN_REFRESH_MARGIN = 60   # 统一的提前刷新阈值（原 async 60s / sync 30s 不一致）

    def _refresh_token_sync(self) -> str:
        """同步刷新 access_token（线程内执行；带锁防 async/to_thread 双路径并发重复刷）"""
        with self._token_lock:
            now = time.time()
            if self._access_token and now < self._token_expire_at - self._TOKEN_REFRESH_MARGIN:
                return self._access_token     # 拿锁后复查，已被并发线程刷过
            # 官方「接口调用与鉴权」页写的取令牌地址是 api.bot.qq.com，
            # 另一页与多数社区实现（remilia / ErisPulse）用 bots.qq.com。
            # 两个都保留，主用统一域名，失败再试另一个。
            token_urls = [self._token_url]
            for alt in (_TOKEN_URL_ALT, f'{_API_BASE_LEGACY}/app/getAppAccessToken'):
                if alt not in token_urls:
                    token_urls.append(alt)
            body = {}
            resp = None
            for tok_url in token_urls:
                resp = self._http.post(tok_url, json={
                    'appId': self.app_id, 'clientSecret': self.app_secret,
                }, timeout=15)
                body = resp.json() if resp.content else {}
                if body.get('access_token') or body.get('accessToken'):
                    break
            token = body.get('access_token') or body.get('accessToken') or ''
            if not token:
                code = resp.status_code if resp is not None else 'N/A'
                raise RuntimeError(f'获取 access_token 失败: HTTP {code} {body}')
            expires = int(body.get('expires_in') or body.get('expiresIn') or 7200)
            self._access_token = token
            self._token_expire_at = time.time() + max(60, expires)
            logger.info('qq_official access_token 已刷新，有效期 %ss', expires)
            return token

    def _refresh_token_if_stale(self) -> str:
        """已持有未过期 token 直接用，否则同步刷新（供 to_thread 线程内调用）"""
        if self._access_token and time.time() < self._token_expire_at - self._TOKEN_REFRESH_MARGIN:
            return self._access_token
        return self._refresh_token_sync()

    async def _ensure_token(self) -> str:
        if self._access_token and time.time() < self._token_expire_at - self._TOKEN_REFRESH_MARGIN:
            return self._access_token
        return await asyncio.to_thread(self._refresh_token_sync)

    async def _fetch_gateway(self) -> str:
        token = await self._ensure_token()
        headers = {'Authorization': f'QQBot {token}'}
        base = self.api_base
        fb = getattr(self, 'api_base_fallback', '')
        hosts = [base, fb] if fb else [base]
        last_exc = None
        for host in hosts:
            url = f'{host}/gateway/bot'
            try:
                resp = await asyncio.to_thread(
                    self._http.get, url, headers=headers, timeout=15)
            except Exception as e:
                logger.debug('[_fetch_gateway] 捕获异常后按降级路径继续: %s', e)
                last_exc = e
                continue
            data = resp.json() if resp.content else {}
            if resp.status_code >= 400:
                last_exc = RuntimeError(
                    f'HTTP {resp.status_code} {data}') if data else \
                    RuntimeError(f'HTTP {resp.status_code}')
                continue
            ws_url = data.get('url') or data.get('wss') or ''
            if not ws_url:
                last_exc = RuntimeError(f'响应无 url: {data}')
                continue
            if '://' not in ws_url:
                ws_url = f'wss://{ws_url}'
            if not ws_url.startswith(('ws://', 'wss://')):
                ws_url = 'wss://' + ws_url.lstrip('/')
            # 去掉可能的 http(s) 前缀统一成 wss
            if ws_url.startswith('https://'):
                ws_url = 'wss://' + ws_url[8:]
            elif ws_url.startswith('http://'):
                ws_url = 'ws://' + ws_url[7:]
            return ws_url
        raise RuntimeError(f'获取 gateway 失败: {last_exc}')

    # ── 消息契约 ────────────────────────────────────────────────

    def capabilities(self):
        from framework.messaging.contract import (
            CAP_AT,
            CAP_FILE,
            CAP_GROUP_ADMIN,
            CAP_IMAGE,
            CAP_KEYBOARD,
            CAP_MARKDOWN,
            CAP_NOTICE,
            CAP_RECALL,
            CAP_REPLY,
            CAP_REQUEST,
            CAP_TEXT,
            CAP_VIDEO,
            CAP_VOICE,
            Capabilities,
        )
        return Capabilities(
            # 入站 @ 已结构化：content 里的 <qqbot-at-user> 会切成 at 段，
            # @ 事件另给 self_id，ev.has_at / ev.has_at_bot 均可用。
            inbound=[CAP_TEXT, CAP_IMAGE, CAP_VOICE, CAP_VIDEO, CAP_FILE,
                     CAP_AT, CAP_REPLY, CAP_NOTICE, CAP_REQUEST],
            outbound=[CAP_TEXT, CAP_IMAGE, CAP_VOICE, CAP_VIDEO, CAP_FILE,
                      CAP_AT, CAP_REPLY, CAP_MARKDOWN, CAP_KEYBOARD],
            actions=[CAP_RECALL, CAP_GROUP_ADMIN],
        )

    def normalize_incoming(self, raw_message) -> list:
        """
        QQ 官方事件 → 规范消息段。

        入站是 content 文本 + attachments[]（QQ 官方把图片/语音/视频放在
        attachments 里），这里按 attachment 的 content_type 翻成规范段。
        """
        from framework.messaging.segments import normalize_message
        if isinstance(raw_message, list):
            return normalize_message(raw_message)
        if isinstance(raw_message, str):
            return normalize_message(raw_message)
        if not isinstance(raw_message, dict):
            return []

        segs = []
        content = raw_message.get('content') or raw_message.get('text') or ''
        if content:
            # content 里的 @ 标记切成结构化 at 段（原来是整段当一个 text）
            _csegs, _ = _split_content_mentions(content)
            segs.extend(_csegs)
        for att in raw_message.get('attachments') or []:
            if not isinstance(att, dict):
                continue
            ctype = str(att.get('content_type') or '')
            url = att.get('url') or ''
            if ctype.startswith('image/') or att.get('file_type') == 1:
                stype = 'image'
            elif ctype.startswith('video/') or att.get('file_type') == 2:
                stype = 'video'
            elif ctype.startswith('audio/') or att.get('file_type') == 3:
                stype = 'voice'
            else:
                stype = 'file'
            segs.append({'type': stype, 'data': {
                'url': url, 'file_info': att.get('file_info') or '',
                'name': att.get('filename') or '', 'mime': ctype,
                'size': att.get('size'), 'duration': att.get('duration'),
                'width': att.get('width'), 'height': att.get('height'),
            }})
        return segs or [{'type': 'text', 'data': {'text': ''}}]

    def to_native(self, segments: list):
        """
        规范段 → QQ 官方发送结构。

        QQ 官方的 msg_type 互斥：文本=0、markdown=2、富媒体=7；按钮只能挂在
        markdown 上。这里按段组合自动选型，插件不用关心这个限制。
        """
        from framework.messaging.segments import (
            canonical_type,
            media_ref,
            segments_to_text,
        )
        text = segments_to_text(segments)
        media = None
        media_type = None
        for s in segments or []:
            if not isinstance(s, dict):
                continue
            stype = canonical_type(s.get('type'))
            if stype in ('image', 'voice', 'video', 'file') and media is None:
                if not media_ref(s):
                    continue
                media = s
                media_type = stype
        keyboard = None
        for s in segments or []:
            if isinstance(s, dict) and canonical_type(s.get('type')) == 'keyboard':
                keyboard = s.get('data') or {}
                break
        if media is not None:
            return {'msg_type': 7, 'media': media, 'media_type': media_type,
                    'content': text, 'keyboard': keyboard}
        if keyboard is not None:
            return {'msg_type': 2, 'markdown': {'content': text},
                    'keyboard': keyboard}
        return {'msg_type': 0, 'content': text, 'keyboard': None}

    # ── 生命周期 ────────────────────────────────────────────────

    def start(self):
        self._closing = False
        self._schedule_connect()

    def _schedule_connect(self):
        loop = getattr(self.framework, 'loop', None)
        if loop is not None and loop.is_running():
            if self._supervisor is None or self._supervisor.done():
                self._supervisor = loop.create_task(self._supervise())
            return
        # loop 未就绪：起守护线程等就绪后线程安全地调度。旧的
        # get_event_loop().call_soon 路径在 3.10+ 会静默失效，适配器可能永不启动
        if self._boot_waiting:
            return
        self._boot_waiting = True

        def _wait():
            for _ in range(120):
                lp = getattr(self.framework, 'loop', None)
                if lp is not None and lp.is_running():
                    self._boot_waiting = False
                    lp.call_soon_threadsafe(self._schedule_connect)
                    return
                time.sleep(0.5)
            self._boot_waiting = False
            logger.error('qq_official 等待框架事件循环超时（60s），连接未启动')

        threading.Thread(target=_wait, daemon=True,
                         name='qq_official-boot-wait').start()

    async def _supervise(self):
        # 断线重连走统一退避（framework.messaging.backoff）：故障期 5s→10s→…
        # 封顶 60s 并加抖动，避免多实例同频撞网关；连接存活足够久才清零。
        while not self._closing:
            started = _mono()
            try:
                await self._connect_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning('qq_official 连接异常: %s', e)
            finally:
                self._connected = False
                self._ws = None
                await self._cancel_heartbeat()
            if self._closing:
                break
            await asyncio.sleep(self._backoff.next_delay(_mono() - started))

    async def _cancel_heartbeat(self):
        t = self._heartbeat_task
        self._heartbeat_task = None
        if t is not None and not t.done():
            t.cancel()
            try:
                await t
            except (asyncio.CancelledError, Exception) as _exc:
                logger.debug('[_cancel_heartbeat] 捕获异常后按降级路径继续: %s', _exc)

    async def _connect_once(self):
        if not self.app_id or not self.app_secret:
            raise RuntimeError('未配置 app_id / app_secret')
        url = await self._fetch_gateway()
        token = self._access_token
        identify_token = f'QQBot {token}'
        async with websockets.connect(
            url, max_size=8 * 1024 * 1024, ping_interval=20, ping_timeout=20,
        ) as ws:
            self._ws = ws
            # Hello (op 10)
            raw = await asyncio.wait_for(ws.recv(), timeout=20)
            hello = json.loads(raw)
            interval = 41250
            if isinstance(hello, dict) and hello.get('op') == 10:
                d = hello.get('d') or {}
                interval = int(d.get('heartbeat_interval') or interval)
            self._heartbeat_interval_ms = max(1000, interval)

            # Identify (op 2) — 有 session 则 Resume (op 6)
            if self._session_id and self._seq is not None:
                identify = {
                    'op': 6,
                    'd': {
                        'token': identify_token,
                        'session_id': self._session_id,
                        'seq': self._seq,
                    },
                }
            else:
                identify = {
                    'op': 2,
                    'd': {
                        'token': identify_token,
                        'intents': self.intents,
                        'shard': [0, 1],
                        'properties': {
                            '$os': platform.system().lower() or 'unknown',
                            '$browser': 'zcbot',
                            '$device': 'zcbot',
                        },
                    },
                }
            await ws.send(json.dumps(identify, ensure_ascii=False))

            self._connected = True
            self._heartbeat_task = asyncio.create_task(self._heartbeat_loop(ws))
            logger.info('qq_official 已连接: %s (intents=%s)',
                        url, self.intents)
            await self._recv_loop(ws)

    async def _heartbeat_loop(self, ws):
        # 首跳按规范 jitter（半周期）
        await asyncio.sleep(self._heartbeat_interval_ms / 2000.0)
        while self._connected and not self._closing:
            try:
                await ws.send(json.dumps({'op': 1, 'd': self._seq}))
            except Exception as _exc:
                logger.debug('[_heartbeat_loop] 捕获异常后按降级路径继续: %s', _exc)
                return
            await asyncio.sleep(self._heartbeat_interval_ms / 1000.0)

    async def _recv_loop(self, ws):
        async for message in ws:
            if self._closing:
                break
            try:
                text = message.decode('utf-8', errors='replace') \
                    if isinstance(message, (bytes, bytearray)) else message
                payload = json.loads(text)
            except Exception as _exc:
                logger.debug('[_recv_loop] 捕获异常后按降级路径继续: %s', _exc)
                continue
            if not isinstance(payload, dict):
                continue
            op = payload.get('op')
            if op == 11:  # heartbeat ack
                continue
            if op == 1:   # server heartbeat
                try:
                    await ws.send(json.dumps({'op': 1, 'd': self._seq}))
                except Exception as _exc:
                    logger.debug('[_recv_loop] 捕获异常后按降级路径继续: %s', _exc)
                continue
            if op == 7:   # reconnect
                logger.info('qq_official 网关要求重连')
                break
            if op == 9:   # invalid session
                logger.warning('qq_official session 失效，将重新 Identify')
                self._session_id = ''
                self._seq = None
                break
            if op != 0:
                continue
            seq = payload.get('s')
            if seq is not None:
                self._seq = seq
            event_t = payload.get('t') or ''
            d = payload.get('d')
            if event_t == 'READY' and isinstance(d, dict):
                self._session_id = d.get('session_id') or ''
                user = d.get('user') or {}
                logger.info('qq_official READY: %s',
                            user.get('username') or user.get('id'))
                continue
            if event_t == 'RESUMED':
                logger.info('qq_official RESUMED (seq=%s)', self._seq)
                continue
            if not isinstance(d, dict):
                continue
            # 互动事件（按钮回调等）→ notice 事件并自动 ACK
            if event_t == _INTERACTION_EVENT:
                await self._on_interaction(d)
                continue
            # 生命周期事件（进群/退群/好友/成员增减…）→ notice 事件
            if event_t in _LIFECYCLE_EVENTS:
                await self._on_lifecycle(event_t, d)
                continue
            # 其余非消息事件一律忽略
            if event_t not in _MESSAGE_EVENTS:
                continue
            wrapped = dict(d)
            wrapped['_t'] = event_t
            wrapped['id'] = d.get('id') or payload.get('id') or ''
            # 幂等去重：Resume 重放 / 服务端重发时同一事件只进一次 dispatch
            eid = wrapped['id'] or d.get('event_id') or ''
            if eid:
                if eid in self._seen_events:
                    logger.debug('qq_official 重复事件已去重: %s', eid)
                    continue
                self._seen_events[eid] = 1
                if len(self._seen_events) > 1024:
                    self._seen_events.popitem(last=False)
            # 被动回复缓存（kind 决定各自的被动窗口时长）
            is_group = bool(d.get('group_openid') or d.get('channel_id'))
            # 频道消息走另一套接口，入站时登记场景，供 _send_group 分支
            _chan = str(d.get('channel_id') or '')
            if _chan:
                self._channel_convs[_chan] = 1
                if len(self._channel_convs) > 512:
                    self._channel_convs.popitem(last=False)
            _author = d.get('author') or {}
            key = d.get('group_openid') or d.get('channel_id') \
                or _author.get('user_openid') or ''
            if key and d.get('id'):
                # 记下发信人：群里多人交错发言时，回复要引用「那个人」的消息，
                # 不能拿会话里最新一条顶替（会引用错人）。
                _sender = (_author.get('member_openid') or _author.get('id')
                           or _author.get('user_openid') or '')
                self._remember_pending(
                    key, d['id'], 'group' if is_group else 'private', _sender)
            event = normalize_event(wrapped, self.bot_name)
            if event is None:
                continue
            # 入站统一净化：剥顶层注入字段、强制归属为当前接入端。
            event = sanitize_adapter_event(event, self.bot_name)
            try:
                await self.framework.dispatch_event(event)
            except Exception as e:
                logger.error('qq_official 事件分发失败: %s', e)

    # ── 互动事件与生命周期事件 ─────────────────────────────────

    async def _on_interaction(self, d: dict):
        """按钮回调：去重 → 记录被动回复 id → ACK → 分发 notice 事件。"""
        iid = str(d.get('id') or d.get('event_id') or '')
        if iid:
            if iid in self._seen_events:
                logger.debug('qq_official 重复互动事件已去重: %s', iid)
                return
            self._seen_events[iid] = 1
            if len(self._seen_events) > 1024:
                self._seen_events.popitem(last=False)
            # 互动回调的 event_id 就是被动回复入口，窗口与群一致（5 分钟）。
            # 注意：它走请求体的 event_id 字段，不是 msg_id（见 _build_body）。
            key = d.get('group_openid') or d.get('user_openid') or ''
            if key:
                self._remember_pending(
                    key, iid, 'group' if d.get('group_openid') else 'private',
                    '', is_interaction=True)

        # 只有按钮(11)/菜单(12)回调需要 ACK，其它互动类型回了会报"已回应"
        if self.auto_ack_interaction and int(d.get('type') or 0) in _ACK_INTERACTION_TYPES:
            await self.ack_interaction(iid)

        event = normalize_interaction({'d': d}, self.bot_name)
        if event is None:
            return
        # 入站统一净化：互动事件同样来自不可信网关。
        event = sanitize_adapter_event(event, self.bot_name)
        try:
            await self.framework.dispatch_event(event)
        except Exception as e:
            logger.error('qq_official 互动事件分发失败: %s', e)

    async def _on_lifecycle(self, event_t: str, d: dict):
        """机器人进/出群、好友增删、成员增减等 → notice 事件。"""
        if not self.enable_notice_events:
            return
        eid = str(d.get('id') or d.get('event_id') or '')
        if eid:
            if eid in self._seen_events:
                return
            self._seen_events[eid] = 1
            if len(self._seen_events) > 1024:
                self._seen_events.popitem(last=False)
        event = normalize_notice({'d': d}, self.bot_name,
                                 _LIFECYCLE_EVENTS[event_t], event_t)
        if event is None:
            return
        # 入站统一净化：生命周期事件同样来自不可信网关。
        event = sanitize_adapter_event(event, self.bot_name)
        logger.info('qq_official 生命周期事件: %s (%s)',
                    event_t, event.get('group_id') or event.get('user_id'))
        try:
            await self.framework.dispatch_event(event)
        except Exception as e:
            logger.error('qq_official 生命周期事件分发失败: %s', e)

    async def ack_interaction(self, interaction_id: str, code: int = 0) -> dict:
        """确认互动回调（不 ACK 官方会判定回调失败并重试）。"""
        iid = str(interaction_id or '')
        if not iid:
            return self._wrap({'error': '缺少 interaction_id'}, ok=False)
        try:
            await asyncio.to_thread(
                self._api_request, 'PUT', f'/interactions/{iid}',
                json_body={'code': int(code)})
            return self._wrap({'id': iid}, ok=True)
        except Exception as e:
            logger.warning('qq_official 互动回调 ACK 失败: %s', e)
            return self._wrap({'error': str(e)}, ok=False)

    async def stop(self):
        self._closing = True
        ws, self._ws = self._ws, None
        self._connected = False
        if ws is not None:
            try:
                await ws.close()
            except Exception as _exc:
                logger.debug('[stop] 捕获异常后按降级路径继续: %s', _exc)
        await self._cancel_heartbeat()
        if self._supervisor is not None and not self._supervisor.done():
            self._supervisor.cancel()
            try:
                await self._supervisor
            except (asyncio.CancelledError, Exception) as _exc:
                logger.debug('[stop] 捕获异常后按降级路径继续: %s', _exc)
        self._supervisor = None
        try:
            self._http.close()
        except Exception as _exc:
            logger.debug('[stop] 捕获异常后按降级路径继续: %s', _exc)

    # ── OpenAPI 出站 ───────────────────────────────────────────

    _REPLY_WINDOW = {'group': 300, 'private': 3600}   # 群 5 分钟 / 单聊 60 分钟（按各自窗口清理）
    _PENDING_PER_CONV = 8        # 每个会话保留最近几条待回复消息（群聊连发不互相覆盖）
    _PENDING_MAX_CONV = 512      # 会话上限，防长期运行无限增长
    _REPLY_CAP = {'group': 5, 'private': 4}   # 官方：群聊一条消息最多回 5 次 / 单聊 4 次
    _REPLY_SEQ_MAX_KEYS = 2048   # 序号表上限

    def _remember_pending(self, conv, msg_id, kind, author='', is_interaction=False):
        """记下一条待回复的消息（同一会话可留多条）。

        原来一个会话只有一个槽位，群里 A 说完 B 再说，B 会把 A 的位置顶掉：
        回复 A 时引用的其实是 B 的消息（引用错人），同一个 msg_id 还被反复
        消耗被动回复名额（官方：群聊 5 次 / 单聊 4 次，用光即发送失败）。
        """
        if not conv or not msg_id:
            return
        if is_interaction:
            self._interaction_ids[msg_id] = time.time()
            while len(self._interaction_ids) > self._REPLY_SEQ_MAX_KEYS:
                self._interaction_ids.popitem(last=False)
        bucket = self._pending_reply.setdefault(conv, [])
        # Resume 重放 / 服务端重发：同一条消息不重复入列
        bucket[:] = [e for e in bucket if e[0] != msg_id]
        bucket.append((msg_id, time.time(), kind, str(author or '')))
        if len(bucket) > self._PENDING_PER_CONV:
            del bucket[:len(bucket) - self._PENDING_PER_CONV]
        while len(self._pending_reply) > self._PENDING_MAX_CONV:
            self._pending_reply.pop(next(iter(self._pending_reply)), None)

    def _expire_pending(self):
        now = time.time()
        for conv, bucket in list(self._pending_reply.items()):
            keep = [e for e in bucket
                    if now - e[1] <= self._REPLY_WINDOW.get(e[2], 300)]
            if keep:
                self._pending_reply[conv] = keep
            else:
                del self._pending_reply[conv]

    def _reply_msg_id(self, group_id=None, user_id=None) -> str:
        """挑一条可引用的消息 id（空串 = 拿不到，按主动消息发）。

        优先级：本次要回复的那个人 → 还没被引用过的消息 → 最新的消息。
        挑完不打标记：真正用掉名额是在 _build_body 算 msg_seq 时，发送失败
        不会白吃一次配额。
        """
        self._expire_pending()
        conv = str(group_id or user_id or '')
        if not conv:
            return ''
        cands = list(self._pending_reply.get(conv) or ())
        if not cands:
            return ''
        if user_id:
            mine = [e for e in cands if e[3] and e[3] == str(user_id)]
            if mine:
                cands = mine
        # 互动回调的 id 走 event_id，不占 msg_id 名额
        alive = [e for e in cands
                 if e[0] in self._interaction_ids or self._reply_left(e[0], e[2])]
        if not alive:
            return ''
        fresh = [e for e in alive if self._reply_seq.get(e[0], 0) == 0]
        pool = fresh or alive
        # 回最新的那条：burst 时先回最近发言，剩下的留给后续几轮
        pool.sort(key=lambda e: e[1])
        return pool[-1][0]

    def _reply_left(self, msg_id: str, kind: str) -> bool:
        """该 msg_id 还有没有被动回复名额。"""
        return self._reply_seq.get(msg_id, 0) < self._REPLY_CAP.get(kind, 5)

    def _next_reply_seq(self, msg_id: str, kind: str):
        """按 msg_id 递增 msg_seq（官方要求：相同 msg_id + msg_seq 重复即失败）。

        名额用光返回 None，调用方改按主动消息发，别硬塞一个注定被拒的 seq。
        """
        used = self._reply_seq.get(msg_id, 0)
        cap = self._REPLY_CAP.get(kind, 5)
        if used >= cap:
            logger.debug('qq_official 被动回复名额已用完（%s 次）: %s', cap, msg_id)
            return None
        self._reply_seq[msg_id] = used + 1
        while len(self._reply_seq) > self._REPLY_SEQ_MAX_KEYS:
            self._reply_seq.pop(next(iter(self._reply_seq)), None)
        return used + 1

    def _api_request(self, method: str, path: str, *,
                     json_body: dict = None, files=None, data=None,
                     timeout: int = 20) -> dict:
        """同步 HTTP（在 to_thread 里调用）。

        错误模型（对照官方文档 / ElainaBot 参考实现）：
          1. 非 2xx 抛 _ApiError——调用方据此区分成败；
          2. HTTP 200 也可能包业务错误（body 的 code/err_code 非零且带
             message），同样抛 _ApiError，最典型的是 11244 token 失效；
          3. 11244 强制刷新 token 后重试一次；
          4. 超时/连接类异常重试最多 2 次（带 msg_seq 的发送平台会按 seq
             去重，重试不会重复投递；读接口天然幂等）。

        域名兼容：默认走官方统一域名 api.bot.qq.com（2026-08-10 起唯一入口）。
        只有用户把 api_base 显式配成旧域名时才有多主机回退；
        默认配置下 hosts 只有一个，不会为已下线的 sgroup 白跑一趟。
        """
        headers = {'Authorization': f'QQBot {self._refresh_token_if_stale()}'}
        base = self.api_base
        fb = getattr(self, 'api_base_fallback', '')
        hosts = [base, fb] if fb else [base]
        last_exc = None
        last_resp = None
        token_retried = False
        net_retries = 0
        for host in hosts:
            url = f'{host}{path}'
            while True:
                try:
                    if files is not None:
                        resp = self._http.request(
                            method, url, headers=headers, files=files,
                            data=data, timeout=timeout)
                    else:
                        if json_body is not None:
                            headers['Content-Type'] = \
                                'application/json; charset=utf-8'
                        resp = self._http.request(
                            method, url, headers=headers, json=json_body,
                            data=data, timeout=timeout)
                except Exception as e:
                    # 超时/连接类异常：小退避后重试（上限 2 次），其余直接抛
                    logger.debug('[_api_request] 捕获异常后按降级路径继续: %s', e)
                    lowered = f'{type(e).__name__} {e}'.lower()
                    retryable = (('timeout' in lowered or 'connect' in lowered
                                  or 'connection' in lowered)
                                 and 'pooltimeout' not in lowered)
                    # 只有「平台能去重」或「天然幂等」的请求才允许内部重试。
                    # 主动消息 / 定时任务发送不带 msg_id+msg_seq（docstring 的
                    # 去重保证仅对被动回复成立），首次 POST 超时但服务端已建消息时
                    # 用同一 body 再 POST 会真的发 2~3 遍。这类请求改为交给上层
                    # 按错误码决定，不在此处盲目重试。
                    safe_to_retry = (
                        str(method).upper() == 'GET'
                        or (isinstance(json_body, dict)
                            and ('msg_seq' in json_body or 'msg_id' in json_body))
                    )
                    if retryable and safe_to_retry and net_retries < 2:
                        net_retries += 1
                        time.sleep(0.5 * net_retries)
                        continue
                    last_exc = e
                    break
                last_resp = resp
                body = None
                if resp.content:
                    try:
                        body = json.loads(resp.content)
                    except Exception as _exc:
                        logger.debug('[_api_request] 捕获异常后按降级路径继续: %s', _exc)
                        body = None
                if resp.status_code < 400:
                    # HTTP 200 但 body 是业务错误（如 11244 token 失效）。
                    # 判据只取业务码：官方写明了失败时 HTTP 仍是 200，且
                    # 「message 仅用于人工排查，内容可能随时调整」。早先这里
                    # 还要求 body 带 message 才算失败，官方一改文案，失败就会被
                    # 当成成功返回空 dict，插件看到的是「发了但没发出去」。
                    err_code = _resp_error_code(body)
                    if err_code:
                        if err_code == str(_ERR_TOKEN_EXPIRED) \
                                and not token_retried:
                            token_retried = True
                            with self._token_lock:
                                self._token_expire_at = 0.0
                            headers['Authorization'] = \
                                f'QQBot {self._refresh_token_if_stale()}'
                            continue
                        raise _ApiError(method, path, body)
                    return body or {}
                # 4xx（非 404）业务错误不换域名重试，直接抛
                if resp.status_code < 500 and resp.status_code != 404:
                    raise _ApiError(method, path, body) \
                        if _resp_error_code(body) else \
                        RuntimeError(
                            f'{method} {path} -> HTTP {resp.status_code}: '
                            f'{(resp.text or "")[:300]}')
                # 404/5xx：换域名再试一次
                break
        if last_resp is not None:
            raise RuntimeError(
                f'{method} {path} -> HTTP {last_resp.status_code}: '
                f'{(last_resp.text or "")[:300]}')
        raise RuntimeError(f'{method} {path} 请求失败: {last_exc}')

    def _put_part(self, url: str, raw: bytes, timeout: int = 300) -> None:
        """把一片 PUT 到预签名 URL。

        必须用不带 Authorization 的裸请求：预签名 URL 的签名是给对象存储的，
        多带一个 QQ 的 Bot token 头，存储侧会按「带鉴权头的请求」校验签名而拒绝。
        """
        resp = requests.put(url, data=raw, timeout=timeout)
        if resp.status_code >= 400:
            raise RuntimeError(
                f'分片 PUT 失败 HTTP {resp.status_code}: '
                f'{(resp.text or "")[:200]}')

    def _upload_chunked(self, scope: str, openid: str, file_type: int,
                        raw: bytes, name: str) -> dict:
        """官方推荐路径：预上传 → 逐片 PUT → 分片完成 → 带 upload_id 合并。

        依据（/wiki/develop/api-v2 群聊富媒体预上传、群聊分片上传完成）：
          POST /v2/{scope}/{id}/upload_prepare   file_type/file_size/file_name/
                                                md5/sha1/md5_10m → upload_id+parts
          PUT  presigned_url                     每片二进制
          POST /v2/{scope}/{id}/upload_part_finish  upload_id/part_index/
                                                block_size/md5
          POST /v2/{scope}/{id}/files            带 upload_id 完成合并 → file_info
        """
        base = f'/v2/{scope}/{openid}'
        prep = self._api_request('POST', base + '/upload_prepare', json_body={
            'file_type': file_type,
            'file_size': str(len(raw)),
            'file_name': name,
            'md5': hashlib.md5(raw, usedforsecurity=False).hexdigest(),
            'sha1': hashlib.sha1(raw, usedforsecurity=False).hexdigest(),
            'md5_10m': hashlib.md5(raw[:_MD5_10M_BYTES], usedforsecurity=False).hexdigest(),
        }, timeout=60)
        upload_id = prep.get('upload_id')
        parts = prep.get('parts') or []
        if not upload_id or not parts:
            raise RuntimeError(f'预上传响应缺少 upload_id/parts: {prep}')
        default_block = int(prep.get('block_size') or 0)
        offset = 0
        for part in parts:
            size = int(part.get('block_size') or default_block or 0)
            chunk = raw[offset:offset + size] if size > 0 else raw[offset:]
            if not chunk:
                break
            offset += len(chunk)
            self._put_part(str(part.get('presigned_url') or ''), chunk)
            self._api_request('POST', base + '/upload_part_finish', json_body={
                'upload_id': upload_id,
                'part_index': int(part.get('index') or 0),
                'block_size': str(len(chunk)),
                'md5': hashlib.md5(chunk, usedforsecurity=False).hexdigest(),
            }, timeout=60)
        if offset != len(raw):
            # 分片覆盖不满整个文件时必须停手：带 upload_id 合并会得到一个截断
            # 的文件，比直接失败更难排查
            raise RuntimeError(
                f'分片覆盖不完整：已上传 {offset} / {len(raw)} 字节，'
                f'parts={len(parts)} block_size={default_block}')
        return self._api_request('POST', base + '/files', json_body={
            'file_type': file_type, 'upload_id': upload_id,
            'file_name': name, 'srv_send_msg': False,
        }, timeout=120)

    def _upload_binary(self, scope: str, openid: str, file_type: int,
                       raw: bytes, name: str, mime: str = '') -> dict:
        """二进制上传：≤5MB 走 file_data(base64)，更大走分片上传。

        官方请求体只列了 file_data / url / upload_id 三种载体，没有 multipart
        的说明；file_data 若被拒（老服务端与文档不一致），再退回 multipart。
        """
        if not raw:
            raise ValueError('上传内容为空')
        if len(raw) > _MAX_MEDIA_BYTES:
            raise ValueError(
                f'超过上传上限 {_human_size(_MAX_MEDIA_BYTES)}: '
                f'{_human_size(len(raw))}')
        path = f'/v2/{scope}/{openid}/files'
        if len(raw) > _MEDIA_DIRECT_MAX:
            return self._upload_chunked(scope, openid, file_type, raw, name)
        try:
            return self._api_request('POST', path, json_body={
                'file_type': file_type,
                'file_data': base64.b64encode(raw).decode(),
                'file_name': name,
                'srv_send_msg': False,
            }, timeout=120)
        except _ApiError as e:
            logger.warning('qq_official file_data 上传被拒，退回 multipart: %s', e)
        return self._api_request(
            'POST', path,
            files={'file': (name, raw, mime or 'application/octet-stream')},
            data={'file_type': str(file_type), 'srv_send_msg': 'false'},
            timeout=120)

    async def _upload_media(self, openid: str, seg_type: str,
                            media_data: dict, is_group: bool = True) -> dict:
        """上传任意富媒体（图 / 语音 / 视频 / 文件）并返回 media dict。

        seg_type 决定 file_type：1 图 / 2 视频 / 3 语音 / 4 文件。
        数据来源三选一：base64://、http(s) 直传 url、本地路径（含 file://）。
        失败一律抛异常，由发送侧感知，不静默降级成"发送成功"。
        """
        file_type = _FILE_TYPE.get(seg_type, 4)
        scope = 'groups' if is_group else 'users'
        path = f'/v2/{scope}/{openid}/files'
        label = {'image': '图片', 'video': '视频', 'record': '语音',
                 'voice': '语音', 'file': '文件'}.get(seg_type, '媒体')
        file = str(media_data.get('file') or media_data.get('url') or '')
        b64 = media_data.get('base64') or _extract_b64(file)
        try:
            if b64:
                raw = _b64_to_bytes(b64)
                if not raw:
                    raise ValueError(f'{label} base64 解码失败: {b64[:64]}...')
                mime = _mime_for(seg_type, raw)
                data = await asyncio.to_thread(
                    self._upload_binary, scope, openid, file_type, raw,
                    _media_name(seg_type, mime), mime)
            elif file.startswith(('http://', 'https://')):
                # 平台代下转存：省一次上行，且不受本地 5MB/分片限制
                data = await asyncio.to_thread(
                    self._api_request, 'POST', path,
                    json_body={'file_type': file_type, 'url': file,
                               'srv_send_msg': False}, timeout=120)
            else:
                local = file.removeprefix('file://')
                raw = await asyncio.to_thread(_read_file_bytes, local)
                if not raw:
                    raise FileNotFoundError(f'读取本地{label}失败: {local}')
                mime = _mime_for(seg_type, raw, local)
                name = _media_name(seg_type, mime,
                                   local.rsplit('/', 1)[-1].rsplit('\\', 1)[-1])
                data = await asyncio.to_thread(
                    self._upload_binary, scope, openid, file_type, raw,
                    name, mime)
        except Exception as e:
            logger.warning('qq_official %s上传失败: %s', label, e)
            raise
        if not isinstance(data, dict) or not data.get('file_info'):
            raise RuntimeError(f'qq_official 上传响应无 file_info: {data}')
        return {'file_info': data['file_info']}

    async def _upload_group_image(self, group_openid: str,
                                  image_data: dict) -> dict:
        """上传图片到群，返回 media dict（_upload_media 的图片特化入口）。"""
        return await self._upload_media(group_openid, 'image', image_data,
                                        is_group=True)

    async def _build_body(self, openid: str, message, reply_msg_id: str,
                          is_group: bool):
        """出站消息 → OpenAPI 请求体。

        官方一条消息只能有一种主体：媒体(msg_type 7) / markdown(2) /
        卡片(8) / 文本(0)，keyboard 只能挂在 markdown 上——所以这里做唯一
        的"选型"决策，其余地方不再各自判断。prompt_keyboard 是独立附属
        字段（提示键盘），可与任意主体共存。

        :return: (body, err)；err 非空即失败原因（已是可直接回给调用方的中文）
        """
        text, media, markdown, buttons, card, prompt_buttons = \
            _split_outgoing(message)
        body: dict = {}
        if reply_msg_id:
            if reply_msg_id in self._interaction_ids:
                # 互动回调（按钮/菜单）的被动回复走 event_id 字段，
                # 塞进 msg_id 会被平台判为「消息不存在」。
                body['event_id'] = reply_msg_id
            else:
                _seq = self._next_reply_seq(
                    reply_msg_id, 'group' if is_group else 'private')
                if _seq is not None:
                    body['msg_id'] = reply_msg_id
                    body['msg_seq'] = _seq
                # 名额用光：不带 msg_id 按主动消息发（带上去也一定会被拒）

        pk = build_keyboard(prompt_buttons) if prompt_buttons else None

        # ark / embed 是独立主体（msg_type 3/4），优先于卡片与文本
        ark, embed = _pick_ark_embed(message)
        if ark is not None:
            body['msg_type'] = _MSG_TYPE_ARK
            body['ark'] = ark
            if text:
                body['content'] = text
            if pk:
                body['prompt_keyboard'] = pk
            return body, ''
        if embed is not None:
            body['msg_type'] = _MSG_TYPE_EMBED
            body['embed'] = embed
            if text:
                body['content'] = text
            if pk:
                body['prompt_keyboard'] = pk
            return body, ''

        if card is not None:
            # msg_type=8 图文卡片：card = {type: 'tuwen', content: {...}}。
            # 官方约束：title 1-50、description 1-200、url/pic_url 必须 https 且 ≤1024
            card_type = str(card.get('card_type') or card.get('type') or 'tuwen')
            card_content = card.get('content') or {}
            if card_type == 'tuwen':
                _err = _check_tuwen_card(card_content)
                if _err:
                    return None, _err
            body['msg_type'] = _MSG_TYPE_CARD
            body['card'] = {'type': card_type, 'content': card_content}
            if text:
                body['content'] = text
            if pk:
                body['prompt_keyboard'] = pk
            return body, ''

        if media is not None:
            seg_type, seg_data = media
            try:
                uploaded = await self._upload_media(
                    openid, seg_type, seg_data, is_group)
            except Exception as e:
                logger.debug('[_build_body] 捕获异常后按降级路径继续: %s', e)
                return None, f'{seg_type} 上传失败: {e}'
            body['msg_type'] = _MSG_TYPE_MEDIA
            body['media'] = uploaded
            if text:
                body['content'] = text
            if pk:
                body['prompt_keyboard'] = pk
            return body, ''

        keyboard = build_keyboard(buttons)
        if markdown is not None:
            md: dict = {}
            if markdown:
                md['content'] = markdown
            # 模板 markdown：段里带 template_id / params 时优先用模板形态
            tpl_id = ''
            tpl_params = None
            if isinstance(message, list):
                for seg in message:
                    if isinstance(seg, dict) and seg.get('type') == 'markdown':
                        data = seg.get('data') or {}
                        tpl_id = data.get('template_id') or \
                            data.get('custom_template_id') or ''
                        tpl_params = data.get('params')
            if tpl_id:
                md['custom_template_id'] = tpl_id
                if tpl_params:
                    md['params'] = tpl_params
            if not md:
                md['content'] = text
            body['msg_type'] = _MSG_TYPE_MARKDOWN
            body['markdown'] = md
            if keyboard:
                body['keyboard'] = keyboard
            if pk:
                body['prompt_keyboard'] = pk
            return body, ''

        if keyboard:
            # 按钮必须配 markdown：没有就退化成"文本包一层 markdown"
            body['msg_type'] = _MSG_TYPE_MARKDOWN
            body['markdown'] = {'content': text}
            body['keyboard'] = keyboard
            if pk:
                body['prompt_keyboard'] = pk
            return body, ''

        body['msg_type'] = _MSG_TYPE_TEXT
        body['content'] = text
        if pk:
            body['prompt_keyboard'] = pk
        return body, ''

    @staticmethod
    def _group_error_hint(e: Exception) -> str:
        """把群相关的代表性错误码翻成可直接展示的提示。"""
        if isinstance(e, _ApiError):
            if e.err_code == str(_ERR_GROUP_REMOVED) or \
                    e.code == str(_ERR_GROUP_REMOVED):
                return '机器人已被移出该群 (11255)'
            if e.err_code == str(_ERR_GROUP_LEFT) or \
                    e.code == str(_ERR_GROUP_LEFT):
                return '机器人已退群或群已解散 (40011026)'
            if e.err_code == str(_ERR_RATE_LIMITED) or \
                    e.code == str(_ERR_RATE_LIMITED):
                return '触发平台频率限制 (40023001)，请稍后重试'
            if e.err_code == str(_ERR_VIOLATION) or \
                    e.code == str(_ERR_VIOLATION):
                return '消息内容违规被平台拦截 (40034006)'
        return str(e)

    def _forget_pending_reply(self, group_id=None, user_id=None):
        """群状态失效（被移出/退群）时清掉对应被动回复缓存。"""
        for key in (group_id, user_id):
            if key:
                for entry in self._pending_reply.pop(str(key), ()):
                    self._reply_seq.pop(entry[0], None)
                    self._interaction_ids.pop(entry[0], None)

    async def _send_multi(self, parts: list, send_one, reply_msg_id: str = ''):
        """依次发送拆分后的多条消息。

        只有第一条占用被动回复名额：官方按 msg_id 计 5 次名额，后续若还带
        msg_id 会继续吃配额，且连发时容易撞「msg_seq 重复」被拒。
        """
        last = None
        for idx, part in enumerate(parts):
            last = await send_one(part, reply_msg_id if idx == 0 else '')
            if last.get('status') != 'ok':
                logger.warning('qq_official 拆分发送第 %d/%d 条失败: %s',
                               idx + 1, len(parts), last.get('msg'))
                return last
        return last

    async def _send_group(self, group_openid: str, message,
                          reply_msg_id: str = '') -> dict:
        # 多富媒体先拆成多条：一条消息只能带一个 media，多余的不能丢
        parts = _fanout_messages(message)
        if len(parts) > 1:
            return await self._send_multi(
                parts,
                lambda m, rid: self._send_group(group_openid, m, rid),
                reply_msg_id)
        # 频道会话走 /channels/…：那套接口不接受 msg_type、富媒体只有 image 字段，
        # 混用群接口会直接被平台拒（频道 id 传给 /v2/groups/ 是 404/参数错）。
        # getattr 兜底：部分路径（含单测/手动构造实例）不经过 __init__ 的字段初始化
        if group_openid in getattr(self, '_channel_convs', {}):
            return await self._send_channel(group_openid, message, reply_msg_id)
        body, err = await self._build_body(
            group_openid, message, reply_msg_id, is_group=True)
        if err:
            logger.warning('qq_official 群消息构造失败: %s', err)
            return self._wrap({'error': err}, ok=False)
        path = f'/v2/groups/{group_openid}/messages'
        try:
            data = await asyncio.to_thread(
                self._api_request, 'POST', path, json_body=body)
        except Exception as e:
            hint = self._group_error_hint(e)
            logger.warning('qq_official 群消息发送失败: %s', hint)
            if isinstance(e, _ApiError) and (
                    e.err_code == str(_ERR_GROUP_REMOVED)
                    or e.code == str(_ERR_GROUP_REMOVED)
                    or e.err_code == str(_ERR_GROUP_LEFT)
                    or e.code == str(_ERR_GROUP_LEFT)):
                # 已不在群里：被动回复缓存作废，避免后续继续拿它当 msg_id
                self._forget_pending_reply(group_id=group_openid)
            return self._wrap({'error': hint}, ok=False)
        # _api_request 只在 2xx 且无业务错误码时返回——到此处即为成功
        return self._wrap(data, ok=True)

    async def _send_channel(self, channel_id: str, message,
                            reply_msg_id: str = '') -> dict:
        """频道（guild）消息：POST /channels/{channel_id}/messages。

        频道与群/C2C 是**两套接口**，不是同一个端点的不同参数：
          · 频道请求体不接受 msg_type / msg_seq / keyboard / markdown
          · 富媒体只有 `image` 字段，且必须是 http(s) URL（频道侧没有上传接口）
          · 被动回复只带 msg_id，没有「同一 msg_id 最多 5 次」的名额概念
        所以这里不复用 _build_body，单独构造请求体，能力外的段明确报错而不是静默丢弃。
        """
        text, media, markdown, buttons, card, _pk = _split_outgoing(message)
        if markdown is not None:
            # 频道没有 markdown 消息类型，按纯文本发（保留原文，不丢内容）
            text = markdown or text
        if buttons or card:
            logger.debug('qq_official 频道消息忽略 keyboard/card（频道接口不支持）')

        body: dict = {}
        if reply_msg_id:
            body['msg_id'] = reply_msg_id
        if media is not None:
            seg_type, seg_data = media
            if seg_type != 'image':
                return self._wrap(
                    {'error': f'频道不支持发送 {seg_type}（频道接口仅支持图片 URL）'},
                    ok=False)
            url = str(seg_data.get('url') or seg_data.get('file') or '')
            if not url.startswith(('http://', 'https://')):
                return self._wrap(
                    {'error': '频道图片必须是 http(s) URL（频道侧无文件上传接口，'
                              '本地上传请改用群/私聊）'}, ok=False)
            body['image'] = url
        if text:
            body['content'] = text
        if not body.get('content') and not body.get('image'):
            return self._wrap({'error': '频道消息内容为空'}, ok=False)

        path = f'/channels/{channel_id}/messages'
        try:
            data = await asyncio.to_thread(
                self._api_request, 'POST', path, json_body=body)
        except Exception as e:
            logger.warning('qq_official 频道消息发送失败: %s', e)
            return self._wrap({'error': f'频道消息发送失败: {e}'}, ok=False)
        return self._wrap(data, ok=True)

    async def _send_c2c(self, user_openid: str, message,
                        reply_msg_id: str = '') -> dict:
        # 单聊同样一条只能带一个媒体，多余的拆成多条
        parts = _fanout_messages(message)
        if len(parts) > 1:
            return await self._send_multi(
                parts,
                lambda m, rid: self._send_c2c(user_openid, m, rid),
                reply_msg_id)
        body, err = await self._build_body(
            user_openid, message, reply_msg_id, is_group=False)
        if err:
            logger.warning('qq_official 单聊消息构造失败: %s', err)
            return self._wrap({'error': err}, ok=False)
        path = f'/v2/users/{user_openid}/messages'
        try:
            data = await asyncio.to_thread(
                self._api_request, 'POST', path, json_body=body)
        except Exception as e:
            hint = self._group_error_hint(e)
            logger.warning('qq_official 单聊消息发送失败: %s', hint)
            return self._wrap({'error': hint}, ok=False)
        return self._wrap(data, ok=True)

    async def _send_stream(self, user_openid: str, content: str, *,
                           msg_id: str = '', event_id: str = '',
                           msg_seq: int = None, index: int = 0,
                           input_mode: str = 'replace',
                           input_state: int = 10,
                           stream_msg_id: str = '') -> dict:
        """C2C 流式消息（POST /v2/users/{openid}/stream_messages）。

        input_mode: replace=全量覆盖 / append=追加；input_state 官方约定
        1=进行中、10=结束。index 从 0 递增；续传时带上一响的 stream_msg_id。
        msg_id/event_id 至少一个用于被动窗口（主动流式可不带，受频率限制）。
        """
        if not user_openid:
            return {'status': 'failed', 'retcode': -1,
                    'msg': 'send_stream 需要 user_id'}
        body = {
            'input_mode': str(input_mode or 'replace'),
            'input_state': int(input_state),
            'index': int(index),
            'content_type': 'text',
            'content_raw': str(content or ''),
            'msg_seq': int(msg_seq) if msg_seq else _next_msg_seq(),
        }
        if stream_msg_id:
            body['stream_msg_id'] = str(stream_msg_id)
        if msg_id:
            body['msg_id'] = str(msg_id)
        elif event_id:
            body['event_id'] = str(event_id)
        path = f'/v2/users/{user_openid}/stream_messages'
        try:
            data = await asyncio.to_thread(
                self._api_request, 'POST', path, json_body=body)
        except Exception as e:
            hint = self._group_error_hint(e)
            logger.warning('qq_official 流式消息发送失败: %s', hint)
            return self._wrap({'error': hint}, ok=False)
        return self._wrap(data, ok=True)

    async def _group_request(self, group_id: str, endpoint: str,
                             payload: dict = None, params: dict = None) -> dict:
        """群管理统一入口：GET /v2/groups/{gid}/{endpoint}（带 payload 则 POST）。"""
        if not group_id:
            return {'status': 'failed', 'retcode': -1,
                    'msg': '缺少 group_id'}
        path = f'/v2/groups/{group_id}/{endpoint}'
        method = 'POST' if payload is not None else 'GET'
        kwargs = {}
        if payload is not None:
            kwargs['json_body'] = payload
        elif params:
            kwargs['data'] = params
        try:
            data = await asyncio.to_thread(
                self._api_request, method, path, **kwargs)
        except Exception as e:
            hint = self._group_error_hint(e)
            logger.warning('qq_official 群接口 %s 失败: %s', endpoint, hint)
            return self._wrap({'error': hint}, ok=False)
        return self._wrap(data, ok=True)

    async def _wakeup(self, user_openid: str, content: str,
                      buttons=None) -> dict:
        """唤醒消息（is_wakeup: true，可召回 30 天内互动过的用户）。"""
        body = {'msg_type': _MSG_TYPE_TEXT, 'content': str(content or ''),
                'msg_seq': _next_msg_seq(), 'is_wakeup': True}
        kb = build_keyboard(buttons) if buttons else None
        if kb:
            body['keyboard'] = kb
        try:
            data = await asyncio.to_thread(
                self._api_request, 'POST', f'/v2/users/{user_openid}/messages',
                json_body=body)
        except Exception as e:
            hint = self._group_error_hint(e)
            logger.warning('qq_official 唤醒消息发送失败: %s', hint)
            return self._wrap({'error': hint}, ok=False)
        return self._wrap(data, ok=True)

    async def _upload_c2c_image(self, user_openid: str,
                                image_data: dict) -> dict:
        """上传单聊图片，返回 media dict（_upload_media 的图片特化入口）。"""
        return await self._upload_media(user_openid, 'image', image_data,
                                        is_group=False)

    def _wrap(self, data, ok: bool = True) -> dict:
        if ok and isinstance(data, dict):
            return {'status': 'ok', 'retcode': 0, 'data': data}
        return {'status': 'failed', 'retcode': -1,
                'msg': f'qq_official 调用失败: {data}'}

    # ── ProtocolAdapter 契约 ────────────────────────────────────

    async def handle_event(self, raw_event: dict, bot_name: str) -> dict | None:
        return normalize_event(raw_event, bot_name or self.bot_name)

    async def call_api(self, action, bot=None, **params) -> dict:
        action = (action or '').strip()
        if action in ('send_msg', 'send_group_msg', 'send_private_msg',
                      'send_text'):
            message = params.get('message', params.get('text', ''))
            message = normalize_message(message)
            # 快捷参数：markdown / markdown_template_id / buttons 直接拼进消息段，
            # 插件不用自己拼 dict，走 OneBot 风格的段也能得到一样的效果
            if params.get('markdown') is not None:
                md = {'content': str(params['markdown'])}
                if params.get('markdown_template_id'):
                    md['template_id'] = str(params['markdown_template_id'])
                if params.get('markdown_params'):
                    md['params'] = params['markdown_params']
                seg = [{'type': 'markdown', 'data': md}]
                message = seg + (message if isinstance(message, list)
                                 else [{'type': 'text', 'data': {'text': str(message)}}])
            if params.get('buttons'):
                kb = [{'type': 'keyboard',
                       'data': {'buttons': params['buttons']}}]
                message = (message if isinstance(message, list)
                           else [{'type': 'text', 'data': {'text': str(message)}}]) + kb
            if params.get('prompt_buttons') or params.get('prompt_keyboard'):
                pk = params.get('prompt_buttons') or params.get('prompt_keyboard')
                seg = [{'type': 'prompt_keyboard', 'data': {'buttons': pk}}]
                message = (message if isinstance(message, list)
                           else [{'type': 'text', 'data': {'text': str(message)}}]) + seg
            if params.get('card') is not None:
                card = params['card']
                data_ = card if isinstance(card, dict) else {'content': card}
                seg = [{'type': 'card', 'data': data_}]
                message = seg + (message if isinstance(message, list)
                                 else [{'type': 'text', 'data': {'text': str(message)}}])
            group_id = params.get('group_id')
            user_id = params.get('user_id')
            if params.get('active'):
                # 显式 active=True：不挂 msg_id，按主动消息发送（默认仍自动补被动 id）
                reply = ''
            else:
                reply = params.get('reply_msg_id') or params.get('msg_id') \
                    or self._reply_msg_id(group_id, user_id)
            if action == 'send_group_msg':
                user_id = None
            elif action == 'send_private_msg':
                group_id = None
            if group_id:
                return await self._send_group(str(group_id), message, reply)
            if user_id:
                return await self._send_c2c(str(user_id), message, reply)
            return {'status': 'failed', 'retcode': -1,
                    'msg': 'send_msg 需要 group_id 或 user_id'}

        if action in ('delete_msg', 'recall_msg'):
            # 撤回：群走 /v2/groups/{gid}/messages/{mid}，单聊走 /v2/users/{uid}/…
            group_id = params.get('group_id')
            user_id = params.get('user_id')
            msg_id = params.get('message_id') or params.get('msg_id') or ''
            if not msg_id:
                return {'status': 'failed', 'retcode': -1,
                        'msg': 'delete_msg 需要 message_id'}
            if group_id:
                path = f'/v2/groups/{group_id}/messages/{msg_id}'
            elif user_id:
                path = f'/v2/users/{user_id}/messages/{msg_id}'
            else:
                return {'status': 'failed', 'retcode': -1,
                        'msg': 'delete_msg 需要 group_id 或 user_id'}
            try:
                await asyncio.to_thread(
                    self._api_request, 'DELETE', path,
                    json_body={'hidetip': bool(params.get('hidetip', False))})
                return self._wrap({'message_id': msg_id}, ok=True)
            except Exception as e:
                logger.warning('qq_official 撤回失败: %s', e)
                return self._wrap({'error': str(e)}, ok=False)

        if action == 'ack_interaction':
            return await self.ack_interaction(
                params.get('interaction_id') or params.get('event_id') or '',
                params.get('code', 0))

        # ── 流式消息（仅 C2C）────────────────────────────────────
        if action in ('send_stream_message', 'send_stream'):
            return await self._send_stream(
                str(params.get('user_id') or ''),
                str(params.get('content') or params.get('text') or ''),
                msg_id=params.get('msg_id') or params.get('reply_msg_id') or '',
                event_id=params.get('event_id') or '',
                msg_seq=params.get('msg_seq'),
                index=params.get('index', 0),
                input_mode=params.get('input_mode', 'replace'),
                input_state=params.get('input_state', 10),
                stream_msg_id=params.get('stream_msg_id') or '')

        # ── 唤醒消息 ────────────────────────────────────────────
        if action == 'send_wakeup':
            return await self._wakeup(
                str(params.get('user_id') or ''),
                str(params.get('content') or params.get('text') or ''),
                buttons=params.get('buttons'))

        # ── URL Link ────────────────────────────────────────────
        if action == 'generate_url_link':
            callback = str(params.get('callback_data') or '')
            if not callback:
                return {'status': 'failed', 'retcode': -1,
                        'msg': 'generate_url_link 需要 callback_data'}
            try:
                data = await asyncio.to_thread(
                    self._api_request, 'POST', '/v2/generate_url_link',
                    json_body={'callbackData': callback})
            except Exception as e:
                return self._wrap({'error': self._group_error_hint(e)}, ok=False)
            return self._wrap(data, ok=True)

        # ── 全局自定义菜单 ──────────────────────────────────────
        if action == 'get_global_menu':
            try:
                data = await asyncio.to_thread(self._api_request, 'GET', '/v2/menu')
            except Exception as e:
                return self._wrap({'error': self._group_error_hint(e)}, ok=False)
            return self._wrap(data, ok=True)
        if action in ('set_global_menu', 'update_global_menu'):
            menu = params.get('menu')
            if not isinstance(menu, dict):
                return {'status': 'failed', 'retcode': -1,
                        'msg': 'set_global_menu 需要 menu 字典'}
            try:
                data = await asyncio.to_thread(
                    self._api_request, 'PUT', '/v2/menu', json_body={'menu': menu})
            except Exception as e:
                return self._wrap({'error': self._group_error_hint(e)}, ok=False)
            return self._wrap(data, ok=True)

        # ── 指令面板 /v2/panels ─────────────────────────────────
        if action == 'get_panels':
            qp = {}
            if params.get('cursor'):
                qp['cursor'] = str(params['cursor'])
            qp['limit'] = max(1, min(int(params.get('limit', 20) or 20), 50))
            try:
                data = await asyncio.to_thread(
                    self._api_request, 'GET', '/v2/panels', data=qp)
            except Exception as e:
                return self._wrap({'error': self._group_error_hint(e)}, ok=False)
            return self._wrap(data, ok=True)
        if action == 'get_panel':
            pid = str(params.get('panel_id') or '')
            if not pid:
                return {'status': 'failed', 'retcode': -1,
                        'msg': 'get_panel 需要 panel_id'}
            try:
                data = await asyncio.to_thread(
                    self._api_request, 'GET', f'/v2/panels/{pid}')
            except Exception as e:
                return self._wrap({'error': self._group_error_hint(e)}, ok=False)
            return self._wrap(data, ok=True)
        if action == 'create_panel':
            panel = params.get('panel')
            scope = str(params.get('scope') or '')
            if not isinstance(panel, dict) or scope not in \
                    ('c2c', 'group', 'channel', 'dm'):
                return {'status': 'failed', 'retcode': -1,
                        'msg': 'create_panel 需要 scope(c2c/group/channel/dm) '
                               '和 panel 字典'}
            payload = {'scope': scope,
                       'target_type': str(params.get('target_type') or 'all'),
                       'panel': panel}
            if params.get('user_openids'):
                payload['user_openids'] = params['user_openids']
            if params.get('group_openids'):
                payload['group_openids'] = params['group_openids']
            try:
                data = await asyncio.to_thread(
                    self._api_request, 'POST', '/v2/panels', json_body=payload)
            except Exception as e:
                return self._wrap({'error': self._group_error_hint(e)}, ok=False)
            return self._wrap(data, ok=True)
        if action == 'update_panel':
            pid = str(params.get('panel_id') or '')
            panel = params.get('panel')
            if not pid or not isinstance(panel, dict):
                return {'status': 'failed', 'retcode': -1,
                        'msg': 'update_panel 需要 panel_id 和 panel 字典'}
            try:
                data = await asyncio.to_thread(
                    self._api_request, 'PUT', f'/v2/panels/{pid}',
                    json_body={'panel': panel})
            except Exception as e:
                return self._wrap({'error': self._group_error_hint(e)}, ok=False)
            return self._wrap(data, ok=True)
        if action == 'delete_panel':
            pid = str(params.get('panel_id') or '')
            if not pid:
                return {'status': 'failed', 'retcode': -1,
                        'msg': 'delete_panel 需要 panel_id'}
            try:
                await asyncio.to_thread(
                    self._api_request, 'DELETE', f'/v2/panels/{pid}')
                return self._wrap({'panel_id': pid}, ok=True)
            except Exception as e:
                return self._wrap({'error': self._group_error_hint(e)}, ok=False)
        if action == 'update_panel_targets':
            pid = str(params.get('panel_id') or '')
            op = str(params.get('op') or '')
            if not pid or op not in ('add', 'del'):
                return {'status': 'failed', 'retcode': -1,
                        'msg': 'update_panel_targets 需要 panel_id 和 op(add/del)'}
            payload = {'op': op}
            if params.get('user_openids'):
                payload['user_openids'] = params['user_openids']
            if params.get('group_openids'):
                payload['group_openids'] = params['group_openids']
            try:
                data = await asyncio.to_thread(
                    self._api_request, 'PUT', f'/v2/panels/{pid}/target',
                    json_body=payload)
            except Exception as e:
                return self._wrap({'error': self._group_error_hint(e)}, ok=False)
            return self._wrap(data, ok=True)

        # ── 群管理 /v2/groups/{gid}/... ─────────────────────────
        if action == 'get_group_info':
            return await self._group_request(str(params.get('group_id') or ''),
                                             'info')
        if action == 'get_group_bot_state':
            return await self._group_request(str(params.get('group_id') or ''),
                                             'bot_state')
        if action in ('get_group_members', 'get_group_member_list'):
            qp = {'cursor': str(params.get('cursor') or '')} \
                if params.get('cursor') else {'cursor': ''}
            return await self._group_request(str(params.get('group_id') or ''),
                                             'members', params=qp)
        if action in ('get_group_member', 'get_group_member_info'):
            gid = str(params.get('group_id') or '')
            mid = str(params.get('member_id') or params.get('member_openid')
                      or params.get('user_id') or '')
            if not gid or not mid:
                return {'status': 'failed', 'retcode': -1,
                        'msg': 'get_group_member 需要 group_id 和 member_id'}
            return await self._group_request(gid, f'members/{mid}')
        if action in ('batch_remove_group_members', 'remove_group_members'):
            payload = {'member_openids': params.get('member_openids') or []}
            if params.get('add_to_member_blacklist'):
                payload['add_to_member_blacklist'] = True
            return await self._group_request(str(params.get('group_id') or ''),
                                             'batch_remove_members',
                                             payload=payload)
        if action in ('get_group_member_blacklist', 'get_group_blacklist'):
            qp = {'cursor': str(params.get('cursor') or '')} \
                if params.get('cursor') else {'cursor': ''}
            qp['limit'] = max(1, min(int(params.get('limit', 20) or 20), 100))
            return await self._group_request(str(params.get('group_id') or ''),
                                             'member_blacklist', params=qp)
        if action in ('update_group_member_blacklist',
                      'operate_group_member_blacklist'):
            op = str(params.get('op') or '')
            if op not in ('add', 'del'):
                return {'status': 'failed', 'retcode': -1,
                        'msg': '群黑名单 op 只能为 add 或 del'}
            payload = {'op': op,
                       'member_openids': params.get('member_openids') or []}
            return await self._group_request(str(params.get('group_id') or ''),
                                             'member_blacklist',
                                             payload=payload)
        if action in ('get_group_join_requests', 'get_group_join_request_list'):
            qp = {'cursor': str(params.get('cursor') or '')} \
                if params.get('cursor') else {'cursor': ''}
            qp['limit'] = max(1, min(int(params.get('limit', 20) or 20), 50))
            return await self._group_request(str(params.get('group_id') or ''),
                                             'join_request_list', params=qp)
        if action in ('review_group_join_request', 'approve_group_join_request',
                      'decline_group_join_request'):
            gid = str(params.get('group_id') or '')
            mid = str(params.get('member_openid') or params.get('user_id') or '')
            op = str(params.get('op') or '')
            if action.startswith('approve'):
                op = 'approve'
            elif action.startswith('decline'):
                op = 'decline'
            if not gid or not mid or op not in ('approve', 'decline'):
                return {'status': 'failed', 'retcode': -1,
                        'msg': '入群审批需要 group_id、member_openid 和 '
                               'op(approve/decline)'}
            payload = {'op': op}
            if params.get('join_request_id'):
                payload['join_request_id'] = str(params['join_request_id'])
            if op == 'decline':
                if params.get('reject_reason'):
                    payload['reject_reason'] = str(params['reject_reason'])
                if params.get('add_to_member_blacklist'):
                    payload['add_to_member_blacklist'] = True
            return await self._group_request(
                gid, f'approval_join_request/{mid}', payload=payload)
        if action == 'get_group_restrict_chat_setting':
            return await self._group_request(str(params.get('group_id') or ''),
                                             'restrict_chat_setting')
        if action in ('set_group_member_mute', 'update_group_member_mute'):
            members = params.get('members')
            if not isinstance(members, list) or not members:
                return {'status': 'failed', 'retcode': -1,
                        'msg': 'set_group_member_mute 需要 members 列表'
                               '（单次最多 20 人）'}
            return await self._group_request(str(params.get('group_id') or ''),
                                             'restrict_chat_setting',
                                             payload={'members': members})

        if action in ('get_status', 'get_login_info', 'get_online_clients'):
            return {
                'status': 'ok', 'retcode': 0,
                'data': {
                    'online': self._connected,
                    'self_id': self.app_id,
                    'nickname': self.bot_name,
                    'app_id': self.app_id,
                    'intents': self.intents,
                },
            }

        return {'status': 'failed', 'retcode': -10,
                'msg': f'qq_official 不支持动作 {action}'}

    async def send_text(self, text, *, user_id=None, group_id=None,
                        source=None) -> dict:
        return await self.call_api(
            'send_msg', bot=source, user_id=user_id, group_id=group_id,
            message=text)

    def get_connected_bots(self) -> list:
        return [self.bot_name] if self._connected else []


# ── 注册入口 ──────────────────────────────────────────────────

_adapter_instance = None


def register(ctx):
    global _adapter_instance
    # 扫码绑定接口与适配器启停解耦：未启用时也要能先扫码拿到凭证。
    from adapt.qqofficial.bind import register_bind_api

    register_bind_api(ctx)
    fw = ctx._framework
    cfg = fw.config.get('qq_official', {})
    if isinstance(cfg, bool):
        if cfg is not True:
            ctx.log('QQ 官方接入端已禁用')
            return
        cfg = {}
    if cfg.get('enabled') is not True:
        ctx.log('QQ 官方接入端已禁用 (qq_official.enabled: true 才开启)')
        return
    app_id = str(cfg.get('app_id') or '').strip()
    app_secret = str(cfg.get('app_secret') or '').strip()
    _adapter_instance = QQOfficialAdapter(
        fw,
        app_id=app_id,
        app_secret=app_secret,
        bot_name=cfg.get('bot_name') or 'qq_official',
        intents=cfg.get('intents'),
        reconnect_interval=cfg.get('reconnect_interval') or 5,
        api_base=cfg.get('api_base') or _API_BASE,
    )
    # 互动回调默认自动 ACK、生命周期事件默认转 notice；可按需关掉
    _adapter_instance.auto_ack_interaction = \
        cfg.get('auto_ack_interaction', True) is not False
    _adapter_instance.enable_notice_events = \
        cfg.get('enable_notice_events', True) is not False
    fw.services.register('protocol_adapter', _adapter_instance)
    fw.services.register('api_caller', _adapter_instance)
    if app_id and app_secret:
        _adapter_instance.start()
        ctx.log(f'QQ 官方接入端已启动 (app_id={app_id})')
    else:
        ctx.log('QQ 官方接入端已注册，待配置 app_id / app_secret 后重启生效')


def unregister():
    global _adapter_instance
    inst, _adapter_instance = _adapter_instance, None
    if inst is None:
        return
    loop = getattr(inst.framework, 'loop', None)
    if loop is not None and loop.is_running():
        loop.call_soon_threadsafe(loop.create_task, inst.stop())
    else:
        # loop 不可用（卸载时序早于循环/已停）：同步尽力收尾，防连接与线程残留
        inst._closing = True
        inst._connected = False
        try:
            inst._http.close()
        except Exception as _exc:
            logger.debug('[unregister] 捕获异常后按降级路径继续: %s', _exc)

def create(framework, config):
    """AdapterManager 工厂：config dict → 构造参数（与 register 一致）。"""
    cfg = dict(config or {})
    return QQOfficialAdapter(
        framework,
        app_id=str(cfg.get('app_id') or '').strip(),
        app_secret=str(cfg.get('app_secret') or '').strip(),
        bot_name=cfg.get('bot_name') or 'qq_official',
        intents=cfg.get('intents'),
        reconnect_interval=cfg.get('reconnect_interval') or 5,
        api_base=cfg.get('api_base') or _API_BASE,
    )
