"""零依赖的 ``plugin.yaml`` 清单校验器（JSON Schema draft-07 子集）。

只实现仓库 ``plugin.schema.json`` 实际用到的 keyword：``type`` / ``required`` /
``properties`` / ``additionalProperties``（bool 形式）/ ``enum`` / ``pattern`` /
``items`` / ``minLength`` / ``maxLength`` / ``minimum`` / ``maximum`` /
``oneOf`` / ``anyOf``。遇到未支持的 keyword 一律显式报错，绝不静默放过——
否则 schema 会退化成装饰品。

公开 API::

    from framework.plugin_dev.schema_check import validate_plugin_yaml, load_schema

    errors = validate_plugin_yaml({'id': 'Bad'})   # 人话列表，空列表表示合规
    schema = load_schema()                          # 仓库根的 plugin.schema.json
"""
from __future__ import annotations

import json
import re
from pathlib import Path

__all__ = ['load_schema', 'validate_plugin_yaml']

_SCHEMA_FILE = Path(__file__).resolve().parents[2] / 'plugin.schema.json'

# 元数据 keyword：允许出现但不参与校验。
_METADATA_KEYWORDS = frozenset({'$schema', '$id', 'title', 'description', 'default', 'examples'})

# 参与校验的 keyword；出现集合之外的 keyword 必须报错。
_VALIDATOR_KEYWORDS = frozenset({
    'type', 'required', 'properties', 'additionalProperties', 'enum',
    'pattern', 'items', 'minLength', 'maxLength', 'minimum', 'maximum',
    'oneOf', 'anyOf',
})

_JSON_TYPES = {
    'object': dict,
    'array': list,
    'string': str,
    'integer': int,
    'number': (int, float),
    'boolean': bool,
    'null': type(None),
}


def load_schema(path=None) -> dict:
    """读取 JSON Schema；``path=None`` 时读仓库根的 ``plugin.schema.json``。"""
    target = Path(path) if path is not None else _SCHEMA_FILE
    with open(target, 'r', encoding='utf-8') as f:
        schema = json.load(f)
    if not isinstance(schema, dict):
        raise ValueError('schema 顶层必须是对象: %s' % target)
    return schema


def _is_json_type(value, name):
    expected = _JSON_TYPES.get(name)
    if expected is None:
        return False
    if name in ('integer', 'number') and isinstance(value, bool):
        # Python 的 bool 是 int 子类，但 JSON 里 true/false 不是数字。
        return False
    if name == 'integer' and isinstance(value, float):
        # draft-07 里 50.0 也算 integer（整数值），与 jsonschema 保持一致。
        return value.is_integer()
    return isinstance(value, expected)


def _type_name(value):
    if isinstance(value, bool):
        return 'boolean'
    if isinstance(value, dict):
        return 'object'
    if isinstance(value, list):
        return 'array'
    if isinstance(value, str):
        return 'string'
    if isinstance(value, (int, float)):
        return 'number'
    if value is None:
        return 'null'
    return type(value).__name__


def _check_schema(schema, path):
    """校验 schema 自身的 keyword 集合，不支持的显式报错。"""
    if not isinstance(schema, dict):
        raise ValueError('%s: schema 必须是对象，实际为 %s' % (path, _type_name(schema)))

    supported = ', '.join(sorted(_VALIDATOR_KEYWORDS))
    for key, value in schema.items():
        if key in _METADATA_KEYWORDS:
            continue
        if key not in _VALIDATOR_KEYWORDS:
            raise ValueError(
                '不支持的 schema keyword %r（位置 %s）；支持的 keyword: %s'
                % (key, path, supported)
            )

        if key == 'type':
            names = [value] if isinstance(value, str) else value
            if not isinstance(names, list) or not all(
                isinstance(name, str) and name in _JSON_TYPES for name in names
            ):
                raise ValueError('%s.type: 必须是已知的 JSON 类型名' % path)
        elif key == 'required':
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise ValueError('%s.required: 必须是字符串数组' % path)
        elif key == 'properties':
            if not isinstance(value, dict):
                raise ValueError('%s.properties: 必须是对象' % path)
            for name, sub in value.items():
                _check_schema(sub, '%s.properties.%s' % (path, name))
        elif key == 'additionalProperties':
            if not isinstance(value, bool):
                raise ValueError(
                    '%s.additionalProperties: 只支持 bool 形式（位置 %s）' % (path, path)
                )
        elif key == 'enum':
            if not isinstance(value, list):
                raise ValueError('%s.enum: 必须是数组' % path)
        elif key == 'pattern':
            if not isinstance(value, str):
                raise ValueError('%s.pattern: 必须是字符串' % path)
            try:
                re.compile(value)
            except re.error as exc:
                raise ValueError('%s.pattern: 非法正则 %r (%s)' % (path, value, exc)) from exc
        elif key == 'items':
            _check_schema(value, '%s.items' % path)
        elif key in ('minLength', 'maxLength'):
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError('%s.%s: 必须是非负整数' % (path, key))
        elif key in ('minimum', 'maximum'):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError('%s.%s: 必须是数字' % (path, key))
        elif key in ('oneOf', 'anyOf'):
            if not isinstance(value, list) or not value:
                raise ValueError('%s.%s: 必须是非空数组' % (path, key))
            for index, sub in enumerate(value):
                _check_schema(sub, '%s.%s[%d]' % (path, key, index))


def _validate(value, schema, path, errors):
    """按 draft-07 子集校验一个值，把人话违规项追加到 ``errors``。"""
    expected = schema.get('type')
    if expected is not None:
        names = [expected] if isinstance(expected, str) else expected
        if not any(_is_json_type(value, name) for name in names):
            errors.append('%s: 类型应为 %s，实际为 %s'
                          % (path, ' 或 '.join(names), _type_name(value)))
            # 类型都不对时后续 keyword 只会产生误导性的次级报错。
            return

    if 'enum' in schema and value not in schema['enum']:
        errors.append('%s: 取值必须是 %s，实际为 %r' % (path, schema['enum'], value))

    if isinstance(value, dict):
        properties = schema.get('properties', {})
        for name in schema.get('required', []):
            if name not in value:
                errors.append('%s: 缺少必填字段 %r' % (path, name))
        for name, sub in properties.items():
            if name in value:
                _validate(value[name], sub, '%s.%s' % (path, name), errors)
        if schema.get('additionalProperties') is False:
            allowed = ', '.join(sorted(properties)) or '（无）'
            for name in value:
                if name not in properties:
                    errors.append('%s: 出现未声明字段 %r（允许的字段: %s）'
                                  % (path, name, allowed))

    if isinstance(value, str):
        if 'minLength' in schema and len(value) < schema['minLength']:
            errors.append('%s: 长度不能小于 %d，实际为 %d'
                          % (path, schema['minLength'], len(value)))
        if 'maxLength' in schema and len(value) > schema['maxLength']:
            errors.append('%s: 长度不能大于 %d，实际为 %d'
                          % (path, schema['maxLength'], len(value)))
        if 'pattern' in schema and re.search(schema['pattern'], value) is None:
            errors.append('%s: 不匹配规则 %s（实际为 %r）'
                          % (path, schema['pattern'], value))

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if 'minimum' in schema and value < schema['minimum']:
            errors.append('%s: 不能小于 %s，实际为 %s' % (path, schema['minimum'], value))
        if 'maximum' in schema and value > schema['maximum']:
            errors.append('%s: 不能大于 %s，实际为 %s' % (path, schema['maximum'], value))

    if isinstance(value, list) and 'items' in schema:
        for index, item in enumerate(value):
            _validate(item, schema['items'], '%s[%d]' % (path, index), errors)

    for keyword in ('oneOf', 'anyOf'):
        if keyword not in schema:
            continue
        matched = 0
        for sub in schema[keyword]:
            branch_errors = []
            _validate(value, sub, path, branch_errors)
            if not branch_errors:
                matched += 1
        if keyword == 'oneOf' and matched != 1:
            errors.append('%s: 必须恰好满足 oneOf 的一个方案，实际满足 %d 个' % (path, matched))
        elif keyword == 'anyOf' and matched == 0:
            errors.append('%s: 必须满足 anyOf 的至少一个方案' % path)


def validate_plugin_yaml(data: dict, schema: dict | None = None) -> list[str]:
    """返回违规项的人话列表，空列表表示合规。

    遇到 schema 自身使用了未支持的 keyword（例如 ``$ref``）时抛 ``ValueError``，
    而不是把该 keyword 当成通过。
    """
    active = load_schema() if schema is None else schema
    _check_schema(active, 'schema')
    errors: list[str] = []
    _validate(data, active, 'plugin.yaml', errors)
    return errors
