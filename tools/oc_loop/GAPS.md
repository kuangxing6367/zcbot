# 64 轮审计覆盖面缺口清单

> 基于 `tools/oc_loop/tasks/round_01..64.md` 的任务书定义、`state/done_*`、
> `out/rounds.log` 与 git log 的实际执行记录核对。
> 上次更新：2026-12-08（53–64 全部执行完毕）。

## 一、执行结果总览

64 轮全部执行过，无「从未执行」轮次。按最终结果分类（以 git log 与
`out/round_*.findings.md` 为准，`rounds_status.tsv` 有滞后）：

| 类别 | 轮次 | 数量 |
| --- | --- | --- |
| 已提交修复 | 2-15,17,18,20-24,26-29,31-36,38-43,46,47,49-53,57,64 | 47 |
| 无 P0/P1 | 25,30,37,44,45,48,54,55,56,59,60,61,62,63 | 14 |
| 早期真红回滚，修复未落地 | 1,16,19 | 3 |

其中 58 命中 P0/P1 但修复未过门禁（agent 生成的测试有 import 排序与
多余 f-string，ruff 4 处错误），已回滚；findings 保留在
`out/round_58.findings.md`，**这一轮需要重做**。

## 二、53–64 轮的执行情况（2026-12-07 至 12-08）

| 轮次 | 结果 | 说明 |
| --- | --- | --- |
| 53 | 已修复 `17042d0` | bootstrap：依赖自检异常隔离 / attach 读配置失败静默回退 |
| 54 | 无 P0/P1 | 实例锁窗口 / 并发 pip / PID 复用等 4 条 P1 未复现为可执行缺陷 |
| 57 | 已修复 `be12353` | P0 控制通道 RPC 异常被吞；P1 pip_install_all 无返回值 |
| 58 | 门禁红，回滚 | framework/control/deps/migration 并发一致性；**需重做** |
| 59 | 无 P0/P1 | — |
| 60 | 无 P0/P1 | — |
| 61 | 无 P0/P1 | 插件层视角 A：6 条 P2，无 P0/P1 |
| 62 | 无 P0/P1 | 插件层视角 B：并发与状态一致性，无 P0/P1 |
| 63 | 无 P0/P1 | 插件层视角 C：含 http_api SQL f-string 插值（P2） |
| 64 | 部分修复 `d0607a6` | 插件层视角 D：3 条 P1 中 1 条真实（aiwriter 配置写入静默失败），另 2 条核对后为误报 |

### 插件层首次执行结论

插件层 61–64 终于跑成，覆盖 `core_plugins` 的 aiwriter / webui / session /
scheduler / 各适配器，四个视角 A/B/C/D 各一轮：

- 共发现 3 条 P1（64 轮），其中 1 条真实并已修，2 条经核对为误报
- 若干 P2：http_api SQL f-string 插值（63 轮）与 session `_MAX_SESSIONS`
  上限失效（64 轮）已在 `6abbc65` 修复；剩余 aiwriter `_EDITABLE_KEYS`
  不全、scheduler 僵尸任务行等
- `call_when_ready` 那条 P1 是误报：实现语义是「已就绪立即执行，未就绪挂起
  直到 register」，不存在报告所称「错过窗口永不触发」
- WebServerStub 那条 P1 也是误报：stub 只持有 framework 引用与标量，
  不持有文件句柄或网络连接

## 三、执行过程中的流程问题（已修）

### 1. last_green.txt 被误提交进 git

v1.28.22 把整个 `tools/oc_loop/`（含 `state/`、`out/`）提交进仓库，其中
`state/last_green.txt` 记录了基线 commit。循环每轮开头 `git reset --hard
$(cat last_green)` 会把它恢复成仓库里的旧值 `d896f45`，导致下一轮把上一轮的
修复提交回滚（53 的 `84f3523` 就是这样丢的，57 的「通过门禁」显示的还是
旧提交号）。

修法（`7d71ff6`）：`git rm --cached tools/oc_loop/{state,out,fix,fetch_refs.log}`，
并在 `.gitignore` 排除这些运行时状态与报告。磁盘文件保留不动。
现在循环基线由本地磁盘文件决定，不再被 reset 覆盖。

### 2. 测试白名单误判（历史问题，已修）

`tests/test_task2_arch_split.py` 的 docstring 说「只允许标准库」，白名单却
硬编码成 `{'asyncio','logging'}`，agent 用了 `from collections import deque`
被误判为非法依赖，连续 3 轮红。已改为 `sys.stdlib_module_names` 判定（`ab8c809`）。

## 四、仍然存在的缺口

### 1. 设计层面：插件层只占 4/64 轮

64 轮定义为「16 个模块 × 4 个视角」。15 个模块是 `framework/` 内核，
只有 1 个是插件层。内核细到单个配置文件（hooks.py、dual_auth.py）就占 4 轮，
而十几个官方适配器、几十个插件只占 4 轮。颗粒度失衡。

### 2. 四个视角只覆盖「找 bug」，不覆盖「找槽点」

A 错误路径 / B 并发一致性 / C 边界上限 / D 跨框架对照，全是按「缺陷」定义的。
用户关心的另一类问题——**实现与文档/参数语义不一致、明明支持却在实现里限制、
调用者容易踩的坑**——没有对应视角。

MP3 问题（qq_official 里代码写着支持 mp3、`_mime_for` 却无条件返回 audio/silk）
正属于这一类：不是崩溃、越权、竞态，而是「能力被无谓地限制」。
64 轮里没有任何一个视角专门找这种问题，所以它由用户发现而非审计发现。

### 3. 只审代码，不审「怎么写」

没有一轮站在插件作者视角审「SDK 好不好用、API 有没有陷阱、文档与实现是否一致」。
`ctx.command()` 同 handler 多 pattern 静默覆盖的问题，也是用户指出后才发现，
`framework/ctx` 审了 4 轮（25–28）都没覆盖到。

### 4. 3 轮早期真红回滚仍未落地

- round 01：数据库层账本读取失败被当成首次接管（P0）
- round 16：插件卸载生命周期锁 / requires 校验 / schema 兜底
- round 19：trigger_async 阻塞事件循环 / guard 超时不取消 / YAML 自引用递归

findings 均在 `out/round_*.findings.md`，修复代码未落地，需单独重做。

## 五、补缺口建议

1. **重做 round 58**：findings 在，修 import 排序与多余 f-string 后重跑门禁。
2. **重做 3 轮早期回滚**（1/16/19），P0 优先。
3. **新增视角 E**：「能力限制 / 文档与实现一致性 / 调用坑」，专门找 MP3 那类
   「明明支持却限制」「参数语义与行为相反」「静默失效」问题。
4. **插件层专项审计**：按适配器逐个审（qq_official、onebot_adapter、telegram、
   discord、kook、matrix），不沿用只审内核的任务书。
5. **P2 清理**：63 轮 http_api SQL f-string 插值与 64 轮 `_MAX_SESSIONS`
   上限失效均已在 `6abbc65` 修复并加回归测试。剩余：`_EDITABLE_KEYS` 不全、
   scheduler 僵尸任务行、session 重复就绪覆盖、aiwriter 多源配置冲突。
