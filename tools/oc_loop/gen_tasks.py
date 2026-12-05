"""生成 64 轮审计任务书：16 个模块 × 4 个视角。

用法：python tools/oc_loop/gen_tasks.py
"""
import os

HERE = os.path.dirname(os.path.abspath(__file__))
TASKS = os.path.join(HERE, 'tasks')

# 模块按风险排序，越靠前越早跑
MODULES = [
    ('framework/database', '数据库层：连接池、事务、迁移、备份、SQL 方言'),
    ('framework/core', '核心运行时：启动装配、事件分发、缓冲、统计写库、看门狗'),
    ('framework/api', 'HTTP API 层：鉴权、限流、配置、备份、可观测、蜜罐、WebUI 接口'),
    ('framework/loader', '插件加载与生命周期：导入、依赖、热重载、模块清理'),
    ('framework/hooks.py framework/scheduler.py framework/config.py',
     '顶层核心：扩展点注册表、定时任务、配置解析与校验'),
    ('framework/messaging', '消息层：路由、适配器协议、消息构造与发送'),
    ('framework/ctx', '插件上下文：ctx API、事件绑定、多钩子注册、日志适配'),
    ('framework/security', '安全：密钥箱、token 哈希、TLS、网络校验'),
    ('framework/perm framework/dual_auth.py', '权限与双请求认证：角色、作用域、nonce、封禁'),
    ('framework/workflow', '工作流：状态机、持久化、恢复'),
    ('framework/terminal', '终端与控制台：命令解析、面板、本地控制通道'),
    ('framework/cli', 'CLI 与子命令：参数、退出码、幂等'),
    ('framework/ipc', '进程间通信：协议、序列化、超时、重连'),
    ('framework/bootstrap', '引导层：入口分发、环境准备、角色选择'),
    ('framework/control framework/deps framework/migration',
     '控制通道、依赖自检、数据目录迁移'),
    ('core_plugins', '内置插件：aiwriter、webui、session、scheduler、各适配器'),
]

LENSES = [
    ('A', '错误处理与异常路径',
     ('专找被吞掉的异常、错误的分类、失败的可见性。重点看 `except Exception` 后只打日志的分支、'
     '返回 None/False 表示失败的函数、失败后仍继续执行的流程。')),
    ('B', '并发与状态一致性',
     ('专找竞态、非原子更新、锁的粒度与重入、跨线程共享可变状态、await 之间的状态被改写、'
     '先检查后执行之间的窗口。')),
    ('C', '边界与资源上限',
     ('专找无界增长（字典/列表/set/队列）、超大输入、超时缺失、连接与句柄泄漏、'
     'SQL 拼接与注入面、路径穿越、untrusted 输入直接进 SQL 或文件路径。')),
    ('D', '跨框架对照',
     ('读其他主流框架的对应实现，找 zcbot 缺失的机制。对照源码在 `C:\\zc-repos\\_refs\\`：'
     '`nonebot2/src/nonebot`、`astrbot/astrbot`、`hoshino/hoshino`、`yunzai/lib`、`koishi/packages/core/src`。'
     '只挑与本轮模块职责对应的部分读，用 `sed -n` 取片段。结论必须落到 zcbot 的具体文件，'
     '并明确写出「哪些做法在 zcbot 规模下是负资产，不学」。')),
]

TEMPLATE = """# 第 {idx} 轮审计：{mod_desc}

先读 `tools/oc_loop/BRIEF.md`，按它的规则执行。本轮只审这些路径：

```
{mod_paths}
```

## 本轮视角：{lens_code} {lens_name}

{lens_desc}

## 执行要求

1. 先 `ls` 和 `wc -l` 摸清文件规模，超过 300 行的文件只读你需要的片段。
2. 逐个文件找缺陷，每条要能说出触发条件和可观察症状。说不清触发条件的，不要写进报告。
3. 最多产出 8 条。宁可少而准。
4. 本轮**只审计，不改代码**。产出写到 `tools/oc_loop/out/round_{idx:02d}.findings.md`。
5. 如果本轮路径下确实没有 P0/P1，就写「未发现 P0/P1 缺陷」并列出你验证过的文件与关键路径。
"""


def main():
    os.makedirs(TASKS, exist_ok=True)
    idx = 0
    for mod_paths, mod_desc in MODULES:
        for code, name, desc in LENSES:
            idx += 1
            body = TEMPLATE.format(
                idx=idx,
                mod_desc=mod_desc,
                mod_paths='\n'.join(mod_paths.split(' ')),
                lens_code=code,
                lens_name=name,
                lens_desc=desc,
            )
            with open(os.path.join(TASKS, f'round_{idx:02d}.md'), 'w', encoding='utf-8') as fh:
                fh.write(body)
    print(f'generated {idx} task files -> {TASKS}')


if __name__ == '__main__':
    main()
