"""MySQL 跨 IP 连接的实际 TLS 协商状态必须写入日志。"""
import logging
from types import SimpleNamespace

from framework.database.db_conn import DatabaseConnMixin, _is_local_mysql_host


def test_local_mysql_host_detection():
    for host in ('localhost', '127.0.0.1', '127.0.0.2', '::1', '0.0.0.0'):
        assert _is_local_mysql_host(host), host
    for host in ('192.168.0.105', 'db.internal', ''):
        assert not _is_local_mysql_host(host), host


class _Cursor:
    def __init__(self, cipher):
        self.cipher = cipher

    def execute(self, sql):
        assert 'Ssl_cipher' in sql

    def fetchone(self):
        return {'Variable_name': 'Ssl_cipher', 'Value': self.cipher}

    def close(self):
        pass


class _Conn:
    def __init__(self, cipher):
        self.cipher = cipher

    def cursor(self):
        return _Cursor(self.cipher)


def _call(cipher):
    fake_self = SimpleNamespace(
        _mysql_conn_params={'host': '192.168.0.105', 'user': 'zcbot'})
    DatabaseConnMixin._log_mysql_tls_status_once(fake_self, _Conn(cipher))
    return fake_self


def test_logs_encrypted_cipher(caplog):
    with caplog.at_level(logging.INFO, logger='zcbot'):
        _call('TLS_AES_256_GCM_SHA384')
    assert 'MySQL 传输已加密' in caplog.text
    assert 'TLS_AES_256_GCM_SHA384' in caplog.text


def test_logs_plaintext_when_no_cipher(caplog):
    with caplog.at_level(logging.WARNING, logger='zcbot'):
        _call('')
    assert 'MySQL 传输未加密（明文）' in caplog.text


def test_only_logs_once(caplog):
    fake_self = _call('TLS_AES_128_GCM_SHA256')
    marker = 'MySQL 传输已加密'
    with caplog.at_level(logging.INFO, logger='zcbot'):
        before = sum(1 for r in caplog.records if marker in r.getMessage())
        DatabaseConnMixin._log_mysql_tls_status_once(
            fake_self, _Conn('TLS_AES_128_GCM_SHA256'))
        after = sum(1 for r in caplog.records if marker in r.getMessage())
    assert after == before
