"""plugin.schema.json 与零依赖校验器的行为测试。

覆盖：schema 自身、仓库内现有清单、job 02 生成的骨架、四类违规、未支持 keyword
显式报错，以及（若安装了 jsonschema）与 Draft7Validator 的交叉结论一致性。
"""
import json
import os
from pathlib import Path

import pytest
import yaml

from framework.cli import main as cli_main
from framework.plugin_dev.schema_check import load_schema, validate_plugin_yaml

REPO_ROOT = Path(__file__).resolve().parents[1]


def _valid_data():
    """等于 job 02 生成的骨架清单，作为所有违规用例的基线。"""
    return {
        'id': 'hello_demo',
        'name': 'Hello Demo',
        'version': '0.1.0',
        'description': 'Hello Demo 插件',
        'author': 'your-name',
        'entry': 'main.py',
    }


def test_schema_is_parseable_draft07():
    schema = load_schema()
    assert schema['$schema'] == 'http://json-schema.org/draft-07/schema#'
    # 走一次文件路径，确认 json.loads 能直接解析仓库根的文件。
    with open(REPO_ROOT / 'plugin.schema.json', encoding='utf-8') as f:
        assert json.loads(f.read()) == schema
    assert schema['type'] == 'object'
    assert schema['additionalProperties'] is False
    assert schema['properties']['id']['pattern'] == '^[a-z0-9_]+$'


def test_existing_plugin_manifests_validate():
    found = []
    for root in ('core_plugins', 'plugins'):
        for path in sorted((REPO_ROOT / root).glob('*/plugin.yaml')):
            with open(path, encoding='utf-8') as f:
                data = yaml.safe_load(f) or {}
            assert validate_plugin_yaml(data) == [], str(path)
            found.append(path)
    # 当前仓库没有清单时空集合通过（任务书允许），有则必须全部合规。
    assert all(os.path.isfile(str(p)) for p in found)


def test_scaffold_manifest_from_real_cli_validates(tmp_path):
    plugin_dir = os.path.join(str(tmp_path), 'scaffold', 'hello_demo')
    assert cli_main(['create', 'plugin', 'hello_demo', '--dir', plugin_dir]) == 0

    with open(os.path.join(plugin_dir, 'plugin.yaml'), encoding='utf-8') as f:
        data = yaml.safe_load(f)
    assert validate_plugin_yaml(data) == []


@pytest.mark.parametrize('mutate,keyword', [
    (lambda d: d.pop('id'), '必填'),
    (lambda d: d.__setitem__('id', 'HelloDemo'), '规则'),
    (lambda d: d.__setitem__('bogus', 1), '未声明字段'),
    (lambda d: d.__setitem__('version', 1), '类型'),
])
def test_violations_are_human_readable(mutate, keyword):
    data = _valid_data()
    mutate(data)
    errors = validate_plugin_yaml(data)
    assert errors
    assert any(keyword in e for e in errors), errors


def test_unsupported_keyword_is_reported_not_ignored():
    schema = {'type': 'object', '$ref': '#/definitions/whatever'}
    with pytest.raises(ValueError, match='不支持的 schema keyword'):
        validate_plugin_yaml(_valid_data(), schema)


def test_additional_properties_schema_form_is_rejected():
    schema = {'type': 'object', 'additionalProperties': {'type': 'string'}}
    with pytest.raises(ValueError, match='additionalProperties'):
        validate_plugin_yaml({}, schema)


@pytest.mark.parametrize('schema,data,keyword', [
    ({'type': 'string', 'minLength': 3}, 'ab', '长度不能小于'),
    ({'type': 'string', 'maxLength': 2}, 'abcd', '长度不能大于'),
    ({'type': 'integer', 'minimum': 1}, 0, '不能小于'),
    ({'type': 'integer', 'maximum': 2}, 3, '不能大于'),
    ({'type': 'string', 'enum': ['a', 'b']}, 'c', '取值必须是'),
    ({'type': 'array', 'items': {'type': 'integer'}}, [1, 'x'], '类型应为'),
    ({'type': 'object', 'additionalProperties': True}, {'whatever': 1}, None),
    ({'oneOf': [{'type': 'integer'}, {'type': 'string'}]}, True, 'oneOf'),
    ({'anyOf': [{'type': 'integer'}, {'type': 'string'}]}, [], 'anyOf'),
])
def test_supported_keyword_subset(schema, data, keyword):
    errors = validate_plugin_yaml(data, schema)
    if keyword is None:
        assert errors == []
    else:
        assert any(keyword in e for e in errors), errors


def test_cross_check_with_jsonschema_if_installed():
    jsonschema = pytest.importorskip('jsonschema')
    schema = load_schema()
    validator = jsonschema.Draft7Validator(schema)
    validator.check_schema(schema)

    invalid = []
    for mutation, _ in [
        (lambda d: d.pop('id'), '必填'),
        (lambda d: d.__setitem__('id', 'Upper'), 'id'),
        (lambda d: d.__setitem__('bogus', 1), '额外'),
        (lambda d: d.__setitem__('version', 7), '版本'),
        (lambda d: d.__setitem__('priority', -1), '优先级'),
    ]:
        data = _valid_data()
        mutation(data)
        invalid.append(data)

    for data in [_valid_data(), *invalid]:
        ours = bool(validate_plugin_yaml(data))
        theirs = not validator.is_valid(data)
        assert ours == theirs, data


def _plugin_dir(tmp_path, name='manifest_demo', manifest=None):
    d = tmp_path / name
    d.mkdir()
    (d / 'main.py').write_text('def register(ctx):\n    pass\n', encoding='utf-8')
    if manifest is not None:
        (d / 'plugin.yaml').write_text(manifest, encoding='utf-8')
    return str(d)


def test_check_plugin_manifest_violations_go_to_errors(tmp_path):
    d = _plugin_dir(tmp_path, manifest='id: "BadId"\nversion: 7\n')

    from framework.plugin_dev.harness import check_plugin
    result = check_plugin(d)

    assert result.ok is False
    assert result.errors
    assert result.schema_violations
    assert all(v in result.errors for v in result.schema_violations)
    assert not any('plugin.yaml' in w for w in result.warnings)
    assert result.to_dict()['schema_violations'] == result.schema_violations


def test_check_plugin_without_manifest_warns_only(tmp_path):
    d = _plugin_dir(tmp_path, name='no_manifest')

    from framework.plugin_dev.harness import check_plugin
    result = check_plugin(d)

    assert result.ok is True
    assert result.errors == []
    assert result.schema_violations == []
    assert any('plugin.yaml' in w for w in result.warnings)


def test_packaged_schema_copy_matches_repo_copy():
    """包内副本必须和仓库根一致：pip 安装态读包内那份，源码态读仓库根那份。"""
    from framework.plugin_dev import schema_check

    pkg = Path(schema_check.__file__).parent / 'plugin.schema.json'
    assert pkg.is_file(), '包内缺少 plugin.schema.json，pip 安装后校验器会 FileNotFoundError'
    # 文本比较：Windows autocrlf 会把其中一份 checkout 成 CRLF，与另一份不同
    assert pkg.read_text(encoding='utf-8') == (REPO_ROOT / 'plugin.schema.json').read_text(encoding='utf-8')


def test_load_schema_works_without_repo_root(monkeypatch):
    """模拟 pip 安装：仓库根不存在 schema 时仍能从包内读到。"""
    from framework.plugin_dev import schema_check

    monkeypatch.setattr(schema_check, '_PKG_SCHEMA_FILE',
                        Path(schema_check.__file__).parent / 'plugin.schema.json')
    monkeypatch.setattr(schema_check, '_REPO_SCHEMA_FILE',
                        Path('/__nonexistent__/plugin.schema.json'))
    schema = schema_check.load_schema()
    assert schema['type'] == 'object'
