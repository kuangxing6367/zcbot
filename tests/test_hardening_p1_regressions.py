"""第 29 轮 P1 回归：日志文本孤立代理项 / chunked 请求体静默丢失。"""
import io
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def test_token_ok_raises_when_expected_is_empty():
    """当 expected 为 None 或空字符串时，token_ok 必须抛出 InputRejected，不得 silently 返回 True。"""
    from framework.security.hardening import InputRejected, token_ok

    # expected=None 必须抛出，不得返回 True
    with pytest.raises(InputRejected):
        token_ok("anything", expected=None)  # type: ignore

    # expected="" 必须抛出，不得返回 True
    with pytest.raises(InputRejected):
        token_ok("anything", expected="")  # type: ignore


def test_sanitize_log_text_neutralizes_lone_surrogate():
    """孤立代理项必须转成可见标记，否则 SSE 的 utf-8 strict 编码会中断整条流。"""
    from framework.security.hardening import sanitize_log_text

    for cp in (0xD800, 0xDC00, 0xDFFF):
        safe = sanitize_log_text(chr(cp))
        assert chr(cp) not in safe
        assert '<U+%04X>' % cp in safe
        # framework/api/logs.py 用 ensure_ascii=False 序列化后交给 Werkzeug 编码
        json.dumps({'message': safe}, ensure_ascii=False).encode('utf-8')


class _Headers:
    """模拟 email.message.Message：get / get_all 大小写不敏感。"""

    def __init__(self, pairs):
        self._pairs = pairs

    def get(self, key, default=None):
        for k, v in self._pairs:
            if k.lower() == key.lower():
                return v
        return default

    def get_all(self, key, default=None):
        values = [v for k, v in self._pairs if k.lower() == key.lower()]
        return values if values else ([] if default is None else default)


class _Handler:
    def __init__(self, pairs, body=b''):
        self.headers = _Headers(pairs)
        self.rfile = io.BytesIO(body)


def test_read_request_body_rejects_transfer_encoded_body():
    """chunked 且无 Content-Length 时必须报错，不能当空 body 回 200 确认。"""
    from framework.security.hardening import InputRejected, read_request_body

    handler = _Handler([('Transfer-Encoding', 'chunked')],
                       b'5\r\nhello\r\n0\r\n\r\n')
    with pytest.raises(InputRejected) as exc:
        read_request_body(handler)
    assert exc.value.code == 400
    assert 'transfer-encoded' in str(exc.value)
    assert handler.rfile.tell() == 0, '拒绝时不得读走 socket 上的 payload'

    # 对照：普通带 Content-Length 的请求仍按原样读取
    ok = _Handler([('Content-Length', '5')], b'hello')
    assert read_request_body(ok) == b'hello'
