"""help 帮助菜单：/help 按已启用/未启用/动态注册三类展示命令。

回归点：此前 handle_help 无条件列出 commands 表全部 pattern，
不区分 is_active / 插件是否加载 / is_dynamic，导致 /ping 这类未启用
插件的命令被列出却不会响应。
"""
from core_plugins.help import main as help_mod


def _rows():
    return [
        {'plugin_name': 'echo', 'pattern': '/echo', 'description': '回显',
         'priority': 1, 'is_active': 1, 'is_dynamic': 0},
        {'plugin_name': 'echo', 'pattern': '/ping', 'description': '健康检查',
         'priority': 1, 'is_active': 1, 'is_dynamic': 0},
        {'plugin_name': '签到', 'pattern': '/签到', 'description': '每日签到',
         'priority': 50, 'is_active': 0, 'is_dynamic': 0},
        {'plugin_name': 'weather', 'pattern': '/天气', 'description': '查天气',
         'priority': 50, 'is_active': 1, 'is_dynamic': 0},
        {'plugin_name': 'menu', 'pattern': '/dyn', 'description': '动态命令',
         'priority': 50, 'is_active': 1, 'is_dynamic': 1},
    ]


def _dynamic_rows():
    return [
        {'keyword': '你好', 'plugin_name': 'system', 'is_active': 1},
        {'keyword': '已停用', 'plugin_name': 'system', 'is_active': 0},
    ]


def test_classify_splits_enabled_disabled_dynamic():
    """启用插件的启用命令进已启用；未加载插件/禁用命令进未启用；动态命令单列。"""
    loaded = {'echo', 'help'}
    enabled, disabled, dynamic = help_mod._classify(
        _rows(), _dynamic_rows(), loaded)

    assert enabled == {'echo': [('/echo', '回显'), ('/ping', '健康检查')]}
    assert disabled == {
        '签到': [('/签到', '每日签到')],
        'weather': [('/天气', '查天气')],
    }
    assert dynamic == {
        'menu': [('/dyn', '动态命令')],
        'system': [('你好', '动态关键词回复')],
    }


def test_classify_unloaded_plugin_not_in_enabled():
    """echo 未加载时 /ping 归入未启用，不再出现在可直接触发的清单里。"""
    enabled, disabled, _ = help_mod._classify(_rows(), [], {'help'})
    assert 'echo' not in enabled
    assert ('/ping', '健康检查') in disabled['echo']


def test_classify_loaded_none_falls_back_to_is_active():
    """无法判定已加载插件集合时，仅按 is_active / is_dynamic 分类。"""
    enabled, disabled, dynamic = help_mod._classify(_rows(), [], None)
    assert ('/echo', '回显') in enabled['echo']
    assert ('/ping', '健康检查') in enabled['echo']
    assert disabled == {'签到': [('/签到', '每日签到')]}
    assert dynamic == {'menu': [('/dyn', '动态命令')]}


def test_render_group_no_emoji_and_clear_labels():
    """渲染文本无 emoji，且三类标题含义清晰。"""
    enabled, disabled, dynamic = help_mod._classify(
        _rows(), _dynamic_rows(), {'echo', 'help'})
    lines = (['命令清单：', '']
             + help_mod._render_group('一、已启用命令（可直接触发）', enabled)
             + help_mod._render_group('二、未启用命令（当前不会响应）', disabled)
             + help_mod._render_group('三、动态注册（关键词/动态命令）', dynamic))
    text = "\n".join(lines)
    assert '已启用命令' in text
    assert '未启用命令' in text
    assert '动态注册' in text
    assert '已停用' not in text
    assert all(ord(ch) < 0x1F000 for ch in text)


def test_handle_help_sends_three_sections(monkeypatch):
    """handle_help 通过模块级 ctx 发消息，包含三段分类。"""
    class _Event:
        user_id = 1
        group_id = None

    sent = []
    fake_ctx = type('Ctx', (), {
        'db_query': lambda self, sql, params=None: (
            _rows() if 'FROM commands' in sql else _dynamic_rows()),
        'send_msg': lambda self, **kw: sent.append(kw),
        '_framework': type('Fw', (), {
            'plugin_loader': type('L', (), {
                'get_loaded_plugins': lambda self: {'echo': {}, 'help': {}},
            })(),
        })(),
    })()
    monkeypatch.setattr(help_mod, 'ctx', fake_ctx)

    help_mod.handle_help(_Event(), None)
    assert len(sent) == 1
    text = sent[0]['message']
    assert '命令清单' in text
    assert '一、已启用命令' in text
    assert '二、未启用命令' in text
    assert '三、动态注册' in text
    assert '/ping' in text
