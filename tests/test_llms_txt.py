"""仓库根 llms.txt 的最小索引质量测试。"""
import re
import unicodedata
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
LLMS_TXT = REPO_ROOT / 'llms.txt'


def test_llms_txt_exists_and_is_short():
    assert LLMS_TXT.is_file()
    lines = LLMS_TXT.read_text(encoding='utf-8').splitlines()
    assert 0 < len(lines) <= 80, len(lines)


def test_all_documented_doc_paths_exist():
    text = LLMS_TXT.read_text(encoding='utf-8')
    paths = re.findall(r'docs/[^\s`]+\.md', text)
    assert paths, '索引里至少要有一条 docs 路径'
    for relative in paths:
        assert (REPO_ROOT / relative).is_file(), relative


def test_no_emoji():
    text = LLMS_TXT.read_text(encoding='utf-8')
    emoji = [ch for ch in text if unicodedata.category(ch) == 'So']
    assert emoji == [], emoji
