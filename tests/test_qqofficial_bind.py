import base64

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from adapt.qqofficial.bind import _decrypt_secret, _map_result


def _encrypted(secret: str, key: bytes) -> str:
    nonce = b'0123456789ab'
    # QQ 返回格式：12 字节 nonce + ciphertext + 16 字节 tag
    return base64.b64encode(
        nonce + AESGCM(key).encrypt(nonce, secret.encode('utf-8'), None)
    ).decode('ascii')


def test_bind_secret_roundtrip():
    key = b'k' * 32
    bind_key = base64.b64encode(key).decode('ascii')
    secret = 'qq-app-secret-测试'
    assert _decrypt_secret(_encrypted(secret, key), bind_key) == secret


def test_bind_secret_rejects_bad_payload():
    bind_key = base64.b64encode(b'k' * 32).decode('ascii')
    with pytest.raises(RuntimeError):
        _decrypt_secret('not-base64!!', bind_key)
    with pytest.raises(RuntimeError):
        _decrypt_secret(base64.b64encode(b'short').decode('ascii'), bind_key)


def test_map_result_pending_expired_created():
    key = b'k' * 32
    bind_key = base64.b64encode(key).decode('ascii')

    assert _map_result({'data': {'status': 1}}, bind_key)['status'] == 'pending'
    assert _map_result({'data': {'status': 3}}, bind_key)['status'] == 'expired'

    created = _map_result(
        {
            'data': {
                'status': 2,
                'bot_appid': '123456789',
                'bot_encrypt_secret': _encrypted('abcdef', key),
            }
        },
        bind_key,
    )
    assert created == {
        'status': 'created',
        'qr_status': 2,
        'appid': '123456789',
        'secret': 'abcdef',
    }


def test_map_result_created_without_credentials_is_error():
    bind_key = base64.b64encode(b'k' * 32).decode('ascii')
    result = _map_result({'data': {'status': 2}}, bind_key)
    assert result['status'] == 'error'
    assert '凭证' in result['message']
