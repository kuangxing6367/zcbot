"""回归：qq_official 语音段不再无条件写死 audio/silk。

_mime_for 曾对 record/voice 直接返回 audio/silk，后面的 mp3/wav 扩展名
分支永远不可达，导致明明支持 mp3 却被按 silk 上传。现在按文件名后缀 →
文件头嗅探 → silk 回落的顺序判定，上传文件名后缀同步跟随 mime。
"""
import pytest

from core_plugins.qq_official.main import _media_name, _mime_for, _sniff_audio_mime


def test_mp3_by_extension():
    assert _mime_for('voice', b'', 'clip.mp3') == 'audio/mpeg'
    assert _mime_for('record', b'', '/tmp/a.MP3') == 'audio/mpeg'


@pytest.mark.parametrize('seg', ['voice', 'record'])
def test_mp3_by_content_without_filename(seg):
    """base64 语音没有文件名，必须靠文件头识别。"""
    id3 = b'ID3\x03\x00\x00\x00\x00\x00\x00' + b'\x00' * 8
    frame = b'\xff\xfb\x90\x00' + b'\x00' * 12
    assert _mime_for(seg, id3) == 'audio/mpeg'
    assert _mime_for(seg, frame) == 'audio/mpeg'


@pytest.mark.parametrize(
    ('head', 'expected'),
    [
        (b'RIFF\x00\x00\x00\x00WAVE' + b'\x00' * 4, 'audio/wav'),
        (b'OggS' + b'\x00' * 12, 'audio/ogg'),
        (b'fLaC' + b'\x00' * 12, 'audio/flac'),
        (b'#!AMR\n' + b'\x00' * 10, 'audio/amr'),
    ],
)
def test_other_audio_formats(head, expected):
    assert _sniff_audio_mime(head) == expected
    assert _mime_for('voice', head) == expected


def test_silk_fallback():
    """认不出的语音内容仍按 silk，保持旧插件兼容。"""
    assert _mime_for('voice', b'\x00\x01\x02unknown') == 'audio/silk'
    assert _mime_for('record', b'') == 'audio/silk'


def test_unknown_non_audio_still_octet_stream():
    assert _mime_for('file', b'hello') == 'application/octet-stream'


def test_media_name_suffix_follows_mime():
    assert _media_name('voice', 'audio/mpeg') == 'file.mp3'
    assert _media_name('record', 'audio/wav') == 'file.wav'
    assert _media_name('voice', 'audio/silk') == 'file.silk'


def test_media_name_keeps_explicit_filename():
    assert _media_name('voice', 'audio/mpeg', '我的语音.mp3') == '我的语音.mp3'
