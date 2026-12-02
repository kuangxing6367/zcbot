# 第 06 轮：汇总报告

## 一句话结论

zcbot 该补的不是 LangBot 的 Stage 链、插件 Runtime 或租户作用域，而是五处能落到具体文件的边界：`framework/api/webapp.py:606-650` 的 XFF 信任锚点、`framework/core/base.py:663-688` 的假就绪、`framework/database/migrations.py:897-948` 缺失的 SQLite 跨进程互斥、`framework/core/dispatch.py:44-57` 的在途任务上限、`framework/hooks.py:459` 的同步 handler 无超时；zcbot-mp 不必要求主线改插件 API，但必须自己解决共享状态与会话亲和。

## 架构差异总表

| 维度 | LangBot | zcbot | zcbot-mp |
| --- | --- | --- | --- |
| 启动/装配 | 5 Stage 显式顺序；异常即退出 | 四段函数装配；失败仍置 ready | 以 zcbot 一行不改为前提 |
| 消息管线 | QueryPool 排队；stage 责任链 | L1/L2/L3 缓冲+会话分片 FIFO | envelope 含 route_key 字段 |
| 插件模型 | 独立 Runtime + seq_id RPC | 装饰器只登记；同进程直调 | manifest 声明订阅/命令/写意图 |
| 进程隔离 | worker 独立依赖+cgroup 上限 | 无进程边界；单进程 import | 多进程；worker_id 幂等重连 |
| 持久化 | SQLite+PG；Alembic 86 版本 | SQLite/MySQL 双栈手写 SQL | 两进程可共用库；正式走 MySQL |
| 配置 | 模板+Schema 约束；首启生成 | 内嵌模板首启生成；校验只告警 | 两进程可带不同环境变量 |
| HTTP API | Quart；group/service 分层 | 线程模型；SQL 写在路由闭包 | 端口/进程边界属 mp 侧问题 |
| 可观测性 | operation_trace；自注册路由 | 三端点；无 request id | nonce/失败计数仅进程内 |

证据索引（表格每格的事实出处，均来自前五轮已读文件）：

- 启动/装配：`src/langbot/pkg/core/boot.py:18-24,45-51,87-89`（round_01:11,17,18）；`startup.py:114-256`、`framework/core/base.py:81-277,512-688,703-715`（round_01:33,34,41）；`zcbot-mp/docs/架构草案.md:5-7,245-250`、`架构速写.md:3-6`（round_03:55）。
- 消息管线：`ARCHITECTURE.md:106-114,136`、`pkg/controller/controller.py:21-26,225-280`、`pool.py:114-194`（round_02:9-12）；`framework/core/dispatch.py:191-198,398-482`（round_02:19,21）；`zcbot_mp/ipc/envelope.py:36-55`（round_03:78）。
- 插件模型：`sdk_ARCH.md:123-129`、`ARCHITECTURE.md:158-174`（round_03:8,9）；`framework/plugin.py:1-30,37-58,91-130`、`framework/ctx/events.py:34-87`（round_03:17,19）；`zcbot-mp/docs/架构草案.md:150-159`（round_03:3）。
- 进程隔离：`sdk_ARCH.md:262-278`（round_03:10）；`framework/hooks.py:459`、`framework/crash_guard.py:49-90`（round_03:40,42）；`zcbot-mp/docs/架构草案.md:98-104`、`架构速写.md:70-75`（round_03:76,78）。
- 持久化：`ARCHITECTURE.md:307-318`、`pkg/persistence/alembic/versions/` 共 86 个文件（round_04:8,20）；`framework/database/db.py:24-39`、`db_conn.py:210-231`（round_04:25,30）；`framework/database/migrations.py:897-948`、`db.py:29-30`（round_04:34,100,103）。
- 配置：`src/langbot/pkg/config/manager.py:7-42`、`ARCHITECTURE.md:320`（round_04:21,14）；`framework/config.py:1-5,22-30,1487-1524`（round_04:36,38）；`framework/config.py:1577,1601-1617`（round_04:78,101）。
- HTTP API：`src/langbot/pkg/api/http/controller/main.py:293-303`、`controller/groups/user.py:49-80`、`http/service/user.py:5-32`（round_05:8,9）；`framework/api/webapp.py:1-9,205-221`（round_05:15）；round_05:46 关于 mp 端口/进程边界的结论。
- 可观测性：`pkg/operation_trace/` 3 个文件、`controller/main.py:33-38`（round_05:11）；`framework/api/observability.py:11-14,23-25,94-96`（round_05:18）；`framework/dual_auth.py:17,32-33`（round_05:17,44）。

## 五条最重要的差距

1. **XFF 客户端身份可自选**（round_05）— 现象：`X-Forwarded-For: 10.0.0.5` 在可信代理场景下被当成客户端（`framework/api/webapp.py:606-650`）；根因文件：`framework/api/webapp.py:606-650` 与 `framework/dual_auth.py:70-72`；代价：失败计数 key 可换 IP 绕过，审计地址同时失真（`framework/api/auth.py:46-48`、`framework/api/webapp.py:652-664`）；修法：按 `ipaddress` 比较并校验最右跳、限制跳数（round_05 建议动作 1）。
2. **启动收尾无条件报就绪**（round_01）— 现象：路由表预热和启动扩展点失败只写日志后仍置 `_ready = True`（`framework/core/base.py:666-682`），`wait_ready()`（`:703-715`）返回 True；根因文件：`framework/core/base.py:663-688,512-607`；代价：调用方按旧路由快照继续运行，且 `:533-596` 已起的 worker、心跳在插件加载抛异常时无人回收；修法：失败记入 `startup_degraded` 并让 `wait_ready()` 返回 False，加载异常走 `self.stop()`（`:795`）。
3. **非短路点同步 hook 内联执行**（round_03）— 现象：同步 handler 在事件循环里直接调用（`framework/hooks.py:459`），5 秒超时只覆盖短路点 async handler（`:174,441`）；根因文件：`framework/hooks.py:432-469`、`framework/crash_guard.py:49-90`；代价：一个 `while True` 插件能停掉命令、Web 响应和消息 worker，而 crash guard 只数启动期 marker；修法：非短路点同步 handler 线程卸载 + `wait_for`，短路点保持串行 fail-closed（`:463-468`）。
4. **SQLite 双进程无互斥且等待窗口过短**（round_04）— 现象：命名锁只覆盖 MySQL（`framework/database/migrations.py:897-948`），SQLite 只有 5s `busy_timeout`（`framework/database/db_conn.py:227`）；根因文件：`framework/database/migrations.py:1068-1147,897-948`、`framework/database/db_conn.py:222-228`；代价：mp 两进程同启时迁移双跑靠幂等约定兜底，长事务下另一进程直接 `SQLITE_BUSY`，WAL 无 `journal_size_limit` 约束；修法：数据目录文件锁 + `busy_timeout=30000` + `journal_size_limit`（round_04 建议动作 1、2）。
5. **逃逸 worker 的任务无在途上限**（round_02）— 现象：`after_message_sent`（`framework/core/dispatch.py:44-57`）和 async hook fire-and-forget（`framework/hooks.py:437-447`）不在有界容器内，`:191-198` 只约束未处理事件；根因文件：`framework/core/dispatch.py:44-57,191-198`、`framework/hooks.py:437-447`；代价：突发时下游 429 与内存增长，`:195-196` 的全满告警没有会话维度；修法：统一登记到 `_pending_tasks` 设上限，丢弃按 `_shard_of()`（`:398-423`）键计数（round_02 建议动作 1、2）。

## LangBot 的做法

- 启动：`src/langbot/pkg/core/boot.py:18-24` 用 5 个 Stage 名定序，`:45-51` 在任一 Stage 抛异常时先 `ap.shutdown()` 再 raise，`:87-89` 让异常终止进程；`stages/build_app.py:176-181,198-202` 的 BuildAppStage 本身混有 `await initialize()` 与 `create_task`。
- 消息：`pool.py:114-194` 有默认 1000/100 的有界队列、按 scope 的丢弃计数，`controller.py:21-26,225-280` 是全局与会话两级信号量，`ARCHITECTURE.md:106-114` 给出可从入池前丢弃和短路回复的 stage 链。
- 插件：`ARCHITECTURE.md:158-174` 把发现与进程拉起留给 SDK，`connector.py:1129-1172` 用 stdio 或 WebSocket 连 Runtime，`sdk_ARCH.md:123-129,280-283` 定义带 `seq_id` 的双向 RPC，`sdk_ARCH.md:262-268` 给 worker 独立依赖树与 cgroup 上限。
- 持久化：`pkg/persistence/mgr.py:180-192,216-223` 按配置选 manager、producer 前完成迁移与检查点，`ARCHITECTURE.md:307-318` 与 `alembic/versions/`（86 个文件，round_04:20）承担 schema 演进；`pkg/config/manager.py:7-42` 用模板和 Schema 约束键空间。
- HTTP 与观测：`pkg/api/http/controller/main.py:293-303` 建 Quart app、分组路由并挂 MCP，`ARCHITECTURE.md:299` 让 MCP 只接已鉴权身份且每工具自开 DB scope；`pkg/operation_trace/` 仅 3 个文件，`controller/main.py:33-38` 只在 bootstrap import 一次。

## zcbot 的现状

- 启动：`startup.py:114-256` 做同步前置，`framework/core/base.py:81-277` 构造协作者、`:512-607` 起服务、`:609-688` 加载插件与收尾；`base.py:666-682` 失败仍置 `_ready = True`，`startup.py:232` 与 `base.py:91` 各解析一次配置。
- 消息：`framework/core/dispatch.py:191-198` 是 L1/L2/L3 缓冲，`:398-482` 按会话键哈希分片保证 FIFO；`framework/hooks.py:75-92,139-157` 有 16 个点位与 5 个短路点；`dispatch.py:44-57` 与 `hooks.py:437-447` 创建的任务在 worker 的 `await` 链之外。
- 插件：`framework/plugin.py:1-30,37-58` 导入期只登记，`framework/ctx/events.py:34-87,117-139` 是进程内直调加唯一的 `_remote_routes` 分叉；`framework/hooks.py:459` 同步 handler 内联，`framework/crash_guard.py:49-90` 只数启动期 marker。
- 持久化：`framework/database/db.py:24-39` 是 SQLite/MySQL 双栈手写 SQL，`db_conn.py:210-231` 给 SQLite 设 5s `busy_timeout`；`migrations.py:52-131,897-948,1068-1147` 有账本、流水与 MySQL 命名锁但没有 SQLite 跨进程锁；`framework/config.py:1014-1062,1527-1621` 只告警不回写。
- HTTP 与观测：`framework/api/webapp.py:1-9,205-221,606-650` 把鉴权、CORS、限速、XFF 与审计 SQL 留在闭包；`framework/api/auth.py:33-48`、`framework/dual_auth.py:17,32-33` 的 nonce 与失败计数在进程内存；`framework/api/observability.py:11-14,94-96` 提供三个端点但无 request id。

## 差距与代价

五条差距的代价分别落在不同维度：XFF（`framework/api/webapp.py:606-650`）是安全，失败计数和审计地址同时被伪造；假就绪（`framework/core/base.py:666-682`）是正确性，路由表旧快照被当成可用状态；同步 hook（`framework/hooks.py:459`）是可用性，一个插件能停掉整个事件循环；SQLite 锁（`framework/database/migrations.py:897-948`）是 mp 上线即触发的数据竞争；在途任务（`framework/core/dispatch.py:44-57`）是突发时的配额与内存失控。这五项都不依赖 LangBot 的 Stage 链、租户作用域或插件 Runtime 才能修，代价来自 zcbot 自身的边界缺失，而不是抽象层级不够。

## 建议动作（按优先级）

1. [P0] 修 XFF 信任锚点 — 改 `framework/api/webapp.py:606-650`，用 `ipaddress` 比较可信集合、校验最右跳并限制跳数，预期封禁 key 与审计 IP 不再可自选。
2. [P0] 修假就绪 — 改 `framework/core/base.py:663-688,703-715`，把失败记入 `startup_degraded` 并让 `wait_ready()` 返回 False，预期旧路由快照不再对外报就绪。
3. [P0] 清理半启动 — 改 `framework/core/base.py:512-607`，插件加载异常时调用 `self.stop()`（`:795`）或把 `_running = True`（`:523`）推迟到收尾成功后，预期不留已起的 worker、心跳和控制台。
4. [P0] SQLite 并发参数与迁移互斥 — 改 `framework/database/db_conn.py:222-228`、`framework/database/migrations.py:897-948,1035-1147`，`busy_timeout` 提到 30000、补 `journal_size_limit` 并给 SQLite 加数据目录文件锁，预期两进程同启不双跑迁移。
5. [P0] 认证状态出进程内存 — 改 `framework/dual_auth.py:17,32-33`、`framework/api/auth.py:46-48` 与 `framework/api/webapp.py:33-48` 的注入点，把 nonce、失败计数落 DB，预期两进程看到同一份封禁状态。
6. [P0] 在途任务登记与上限 — 改 `framework/core/dispatch.py:44-57`、`framework/hooks.py:437-447`，统一登记到 `_pending_tasks` 并设可配置上限，预期突发时 worker 数重新成为有效上限。
7. [P1] 一次请求贯穿 ID — 改 `framework/api/webapp.py:215-226,652-664`、`framework/api/observability.py:94-96`，把同一 ID 写进响应头、审计行与日志，预期可从响应头反查同一请求。
8. [P1] 配置 fail-fast 与脱敏 — 改 `framework/config.py:1014-1062,1527-1621`、`framework/database/db_conn.py:111`，连接必需键标 error 并回写转换值、敏感键只输出类型，预期报错指向 config.yaml 且不打印凭据。
9. [P1] 丢弃按会话归因 — 改 `framework/core/dispatch.py:282-291,425-482`、`framework/core/stats_writer.py:27-31,79-90`，用 `_shard_of()` 键和 `adapter_key` 分组计数并按 60s 节流告警，预期能定位被丢的群或接入端。
10. [P1] 注册元数据描述符化 — 改 `framework/plugin.py:42-58,91-104`、`framework/ctx/events.py:34-87,117-139`，`_PENDING` 存可序列化描述符并统一注册出口，预期 mp 接上时装饰器写法不变、不新增第二套注册通道。
11. [P1] 同步 hook 线程卸载 — 改 `framework/hooks.py:432-469`，非短路点同步 handler 走线程加 `wait_for`，短路点保持 `:463-468` 的 fail-closed，预期单个插件不能卡住事件循环。
12. [P1] 配置只解析一次 — 改 `startup.py:232-253`、`framework/core/base.py:81-91`，把已解析的 `cfg` 传给 `Framework`，预期双进程门控与 `Framework.config` 同源。
13. [P2] stop 命令插队 — 改 `framework/core/dispatch.py:335-396,520-562`，只对控制命令持有当前分片任务引用做取消，预期控制命令不等当前生成结束。
14. [P2] SystemExit 回滚 — 改 `framework/loader/lifecycle.py:436,449,470,492,501`，把 `SystemExit` 纳入 `:295-357` 的 `_purge_plugin_modules`，预期插件退出时不留半初始化模块。
15. [P2] 薄服务函数与 rewrite 恢复 — 改 `framework/api/apikeys.py:29-32`、`framework/api/webapp.py:656-662`、`framework/database/migrations.py:696-771,114-131`，把 SQL 提成同目录函数并把备份路径写进已有的 `backup` 列，预期审计失败显式暴露、rewrite 失败不用人工翻目录。

## 不要照搬的部分

- Stage 基类与注册表：`src/langbot/pkg/core/stage.py:9-24`、`boot.py:13-24` 加包扫描，对比 `framework/core/base.py:81-277,512-688` 的四段函数，只为对齐名字多一层间接。
- 巨型服务定位器：`src/langbot/pkg/core/app.py:72-140` 与 `ARCHITECTURE.md:42` 自承 "not elegant"，而 `framework/core/base.py:117-277` 已是定位器，再叠一层 `ap` 会有两套字段表；`app.py:355-356` 的空 `initialize()` 也只多一个空钩子。
- Workspace 与租户作用域：`pkg/persistence/mgr.py:24-48`、`http/service/user.py:32`、`ARCHITECTURE.md:299-303` 的每工具 DB scope 与操作目录，对比 zcbot 只有会话 role 与 `api_tokens.role`（`framework/api/apikeys.py:30,40`）两层权限。
- 独立插件 Runtime 与双通道：`sdk_ARCH.md:262-278,352-388`、`connector.py:364-379,1129-1172`，对比 `framework/ipc/protocol.py:1-27` 已有的回环加 authkey，再加 token 握手和调试端口不解决插件故障域。
- nsjail、cgroup 与 Box Runtime：`sdk_ARCH.md:262-268`、`ARCHITECTURE.md:176-207`，对比 `framework/plugin_paths.py:3-13` 已分清数据与缓存目录，容器方案超出当前插件规模。
- stage 责任链、在途缓存与可调会话并发：`ARCHITECTURE.md:140`、`pool.py:120-121`、`controller.py:249-258`，对比 `framework/hooks.py:75-92` 与 `framework/core/dispatch.py:398-401` 的状态机依赖严格 FIFO，第二套拦截心智会让插件作者不知道挂哪边。
- ORM、Alembic 全链与拒老库：`ARCHITECTURE.md:307-318,317`、`alembic/versions/`（round_04:20），对比 `framework/database/migrations.py:52-131,850-892` 的变更单、申请人与批准人分离，换引擎会丢掉这套审计语义；`framework/config.py:1589-1599` 的原地升级路径也依赖老库可打开。
- 前端宽松 CORS 与进程内限流：`src/langbot/pkg/api/http/main.py:88` 的 `allow_origin='*'` 会撤销 `framework/api/webapp.py:205-221` 的白名单；`controller/groups/user.py:21-30` 的无 await 临界区在 `framework/api/webapp.py:9` 的线程模型下会竞态。
- 60s 检查点等待与证书准入：`ARCHITECTURE.md:311` 的上限套到小库只会把启动失败延后（round_04:97）；`certification.py:115-228` 挡不住 `framework/hooks.py:459` 的内联死循环。

## 与 zcbot-mp 的关系

- 现在就该做：`framework/core/base.py:512-607,663-688` 的失败语义、`framework/database/db_conn.py:222-228` 与 `framework/database/migrations.py:897-948,1068-1147` 的 SQLite 互斥、`framework/api/webapp.py:606-650` 的 XFF、`framework/dual_auth.py:17,32-33` 的共享状态、`framework/core/dispatch.py:44-57` 的在途上限。这些是 mp 两个进程共用入口或共用库后立刻踩到的路径。
- 随 mp 一起做：注册描述符与统一出口（`framework/plugin.py:42-58`、`framework/ctx/events.py:117-139`）、`core_plugins/echo/main.py:51-59` 的声明字段、会话亲和（`framework/core/dispatch.py:398-423`、`zcbot_mp/ipc/envelope.py:36-55`）、MCP 暴露面（`framework/api/observability.py:12-14,23-24`、`framework/api/apikeys.py:24-48`）、worker 死亡回收（`framework/loader/lifecycle.py:737-790`）。
- 不为 mp 提前引入：`framework/core/base.py` 上的 Stage 链、`framework/database/` 上的租户作用域、`framework/plugin.py` 上的独立 Runtime。`zcbot-mp/docs/架构草案.md:5-7,245-250` 与 `架构速写.md:3-6,70-75` 划出的边界是不改 zcbot 主线、不做安全沙箱与兼容层。

## 改造路线图

### 立即做（不破坏单进程、不改插件 API）

1. XFF 信任锚点 — `framework/api/webapp.py:606-650`。
2. 启动收尾失败语义与半启动清理 — `framework/core/base.py:512-607,663-688,703-715,795`。
3. SQLite 连接参数与迁移互斥 — `framework/database/db_conn.py:222-228`、`framework/database/migrations.py:897-948,1035-1147`。
4. 认证状态出进程内存 — `framework/dual_auth.py:17,32-33`、`framework/api/auth.py:46-48`、`framework/api/webapp.py:33-48`。
5. 一次请求贯穿 ID — `framework/api/webapp.py:215-226,652-664`、`framework/api/observability.py:94-96`。
6. 配置 fail-fast 与脱敏 — `framework/config.py:1014-1062,1527-1621`、`framework/database/db_conn.py:111`。
7. 在途任务登记与上限 — `framework/core/dispatch.py:44-57`、`framework/hooks.py:437-447`。
8. 丢弃归因按会话与接入端 — `framework/core/dispatch.py:282-291,425-482`、`framework/core/stats_writer.py:27-31,79-90`。
9. 非短路点同步 hook 线程卸载（短路语义不变）— `framework/hooks.py:432-469`。
10. 注册元数据描述符化、统一注册出口与 echo 声明字段（装饰器写法不变）— `framework/plugin.py:42-58,91-104`、`framework/ctx/events.py:34-87,117-139`、`core_plugins/echo/main.py:51-59`。
11. 配置只解析一次 — `startup.py:232-253`、`framework/core/base.py:81-91`。
12. SystemExit 回滚 — `framework/loader/lifecycle.py:295-357,436,449,470,492,501`。

### 随 zcbot-mp 一起做

1. 会话亲和与跨进程 FIFO — `framework/core/dispatch.py:398-423`、`zcbot_mp/ipc/envelope.py:36-55`、`zcbot-mp/docs/架构草案.md:98-104`。
2. IPC 信封补 `ver`/`incarnation`/`deadline` — `zcbot_mp/ipc/envelope.py:20,36-55`、`zcbot-mp/docs/架构草案.md:89-94,247`。
3. worker 死亡时注册项回收 — `framework/loader/lifecycle.py:737-790`、`framework/plugin.py:120-130`。
4. MCP 最小只读暴露面（不暴露 POST、应急登录与审计写）— `framework/api/observability.py:12-14,23-24`、`framework/api/apikeys.py:24-48,53-80`、`framework/api/auth.py:50-79`、`framework/api/webapp.py:652-664`。
5. 两个薄服务函数 — `framework/api/apikeys.py:29-32`、`framework/api/webapp.py:656-662`。
6. stop 命令插队与取消语义 — `framework/core/dispatch.py:335-396,520-562`。
7. rewrite 备份路径可查 — `framework/database/migrations.py:114-131,696-771`。

### 明确不做（并写清原因）

1. Stage 类链与 `@stage_class` 包扫描 — `src/langbot/pkg/core/stage.py:9-24`、`boot.py:13-24`；zcbot 的 `framework/core/base.py:81-277,512-688` 已能定位装配顺序，拆类只增加间接层。
2. 巨型 `Application` 服务定位器与空 `initialize()` — `src/langbot/pkg/core/app.py:72-140,355-356`；`framework/core/base.py:117-277` 已是定位器，叠层会变成两套字段表。
3. Workspace 租户作用域、每工具 DB scope、操作目录与 HTTP/MCP/skill 三处同步 — `pkg/persistence/mgr.py:24-48`、`ARCHITECTURE.md:299-303`、`http/service/user.py:32`；zcbot 只有 `framework/api/apikeys.py:30,40` 两层 role，凭空造租户边界没有对应权限模型。
4. 独立插件 Runtime、control/debug 双通道、token 与一次性 capability — `sdk_ARCH.md:262-278,352-388`、`connector.py:1129-1172`；`framework/ipc/protocol.py:1-27` 已有回环加 authkey，RPC 往返和调试成本换不来 zcbot 规模下的收益。
5. nsjail、cgroup 与 Box Runtime — `sdk_ARCH.md:262-268`、`ARCHITECTURE.md:176-207`；`framework/plugin_paths.py:3-13` 已分数据/缓存目录，沙箱文件句柄只增加插件作者负担。
6. stage 责任链、`cached_queries` 与可调同会话并发 — `ARCHITECTURE.md:140`、`pool.py:120-121`、`controller.py:249-258`；`framework/hooks.py:75-92` 已有 16 个点位，`framework/core/dispatch.py:401` 的状态机依赖严格 FIFO。
7. ORM 全量替换、86 个 Alembic 脚本与拒绝老库 — `ARCHITECTURE.md:307-318,317`、`alembic/versions/`（round_04:20）；`framework/database/migrations.py:52-131,850-892` 的变更单、checksum 与授权闸门在 Alembic 里没有对应位置。
8. `allow_origin='*'` 与进程内无 await 限流 — `src/langbot/pkg/api/http/main.py:88`、`controller/groups/user.py:21-30`；前者撤销 `framework/api/webapp.py:205-221` 的白名单，后者在 `webapp.py:9` 的线程模型下竞态。
9. 60s 检查点等待、证书准入与一次性 debug token — `ARCHITECTURE.md:311`、`certification.py:115-228`、`sdk_ARCH.md:352-388`；小库上只延后失败，且挡不住 `framework/hooks.py:459` 的内联死循环。

## 风险清单

1. 复制 Stage 链却漏掉资源清理 — 触发场景：`framework/core/base.py:533-596` 已起的 worker、心跳和控制台不挂在 `src/langbot/pkg/core/boot.py:45-51` 所 shutdown 的 `ap` 管理器上，插件加载在 `base.py:599-604` 抛异常时照旧残留。
2. 引入 Workspace scope 而 zcbot 无租户字段 — 触发场景：`framework/core/dispatch.py:562` 的 `router.route` 直接处理群消息，套用 `src/langbot/pkg/persistence/mgr.py:24-48` 的 `ActivePersistenceScope` 会让每条消息带一个永远空的 scope。
3. 插件调用改 RPC 后洪峰延迟累积 — 触发场景：`core_plugins/echo/main.py:47-75` 的每次 `ctx.send_msg` 变成 `sdk_ARCH.md:123-129` 的 `seq_id` 往返，`framework/core/dispatch.py:425-482` 的分片 worker 阻塞在等应答，入站缓冲继续涨。
4. 在途查询缓存无消费者却无界 — 触发场景：`pool.py:120-121` 的 `cached_queries` 被 `framework/core/dispatch.py:44-57` 派生的任务持续填充，而 zcbot 没有 LangBot 插件的兼容读取路径，对象只进不出。
5. 放开同会话并发打乱状态机 — 触发场景：`controller.py:249-258` 允许同会话 2 个查询并发，zcbot 的防刷与命令状态机依赖 `framework/core/dispatch.py:401` 的严格 FIFO，同一用户连发两条命令会同时执行。
6. 换 Alembic 丢变更单授权 — 触发场景：`framework/database/migrations.py:850-892` 要求 destructive 提供变更单号，而 `src/langbot/pkg/persistence/alembic/versions/` 的版本脚本没有 `level/operator/ticket`（`migrations.py:77-112`）字段位置。
7. MCP 工具独立 DB scope 造成写权分裂 — 触发场景：`ARCHITECTURE.md:299` 让每个工具自开 scope，若把 `framework/api/webapp.py:652-664` 的审计写暴露成工具，多进程下哪个进程持写权没有约定。
8. 宽松 CORS 撤销现有白名单 — 触发场景：`src/langbot/pkg/api/http/main.py:88` 的 `allow_origin='*'` 与 `framework/api/webapp.py:221` 的 `Allow-Credentials: true` 组合，任意站点可带凭证读 API。
9. 进程内同步限流在线程模型下竞态 — 触发场景：`controller/groups/user.py:21-30` 依赖单事件循环的无 await 临界区，在 `framework/api/webapp.py:9` 的 waitress/werkzeug 线程池中两个请求同时进入计数区。
10. 迁移到新库规则切断存量部署 — 触发场景：`ARCHITECTURE.md:317` 的「4.x 不支持升级 3.x 库」套到依赖 `framework/config.py:1589-1599` 的 `fill_missing_sections()` 原地升级的实例，只能重装。
11. 迁移期检查点长等阻塞启动 — 触发场景：`ARCHITECTURE.md:311` 的 60s 锁等待套到 `framework/database/migrations.py:1035-1147` 的小库启动路径，锁冲突时启动被拖满 60s 才失败。
12. 签名准入误当故障隔离 — 触发场景：`certification.py:115-228` 校验通过的本机插件仍可在 `framework/hooks.py:459` 内联 `while True`，事件循环照旧停住。

## 对 zcbot-mp 的三条硬约束

1. **不改 zcbot 主线，也不透传活引用。** `zcbot-mp/docs/架构草案.md:5-7,245-250` 与 `架构速写.md:3-6` 把「zcbot 一行不改」当前提；`架构速写.md:54` 明确不暴露全局框架引用，对应 zcbot `framework/ctx/base.py:51-95` 的 `_framework` 不能跨进程传递。
2. **注册声明可序列化，短路语义与 IPC 契约同步定死。** zcbot 侧 `framework/plugin.py:42-58,91-104` 的 `_PENDING` 要变成描述符，`framework/hooks.py:430-468` 的 `trigger_sync`/`trigger_async` 与 Guard fail-closed 按 `架构速写.md:53` 保持一致；mp 侧 `zcbot_mp/ipc/envelope.py:20,36-55` 当前 `t` 只有四种值且缺 `ver`/`incarnation`/`deadline`，按 `zcbot-mp/docs/架构草案.md:89-94,98-104` 补齐，不在 zcbot 主线新增第三套信封。
3. **共享状态与会话亲和必须跨进程有效，且不靠沙箱兜底。** nonce、封禁与失败计数（`framework/dual_auth.py:17,32-33`、`framework/api/auth.py:46-48`）、SQLite 迁移互斥（`framework/database/migrations.py:897-948`）和会话键亲和（`framework/core/dispatch.py:398-423`、`zcbot_mp/ipc/envelope.py:36-55`）必须在两个进程下成立；`架构速写.md:70-75` 已划掉沙箱与兼容层，不能用进程隔离替代这些修复。

## 存疑结论

1. **round_02:56 的「多进程下同一群 FIFO 立即失效」证据不足。** 该轮自述未读 mp 代码（round_02:54），而 round_03:78 引 `zcbot_mp/ipc/envelope.py:36-55` 已带 `route_key`，`zcbot-mp/docs/架构草案.md:98-104` 还要求 `worker_id`/`incarnation` 状态机；更准确的表述应为「没有按 `route_key` 做亲和路由时失效」。原结论保留在 round_02 与本报告中，此处标注存疑。
2. **round_04:86 把 `wal_checkpoint(TRUNCATE)` 放进 `run_pending()` 成功返回前，缺少重试落点。** round_04:11 引 `ARCHITECTURE.md:311` 说明检查点不完整时下次即使已在 schema head 也要重试，但 `framework/database/migrations.py:1068-1147` 的 head 早退分支在该轮没有被核对；若已到 head 就早退，重试路径不存在。动作保留，实施前先确认该分支。
3. **round_03:3 的 echo meta 补声明字段与 round_03:55 的「zcbot 一行不改」前提存在张力。** 前者要求改 `core_plugins/echo/main.py:51-59`，后者引 `zcbot-mp/docs/架构草案.md:5-7,245-250` 与 `架构速写.md:3-6` 把不改 zcbot 当前提；虽然主线忽略新字段，仍需先明确 `core_plugins/` 是否计入「不改」范围。两条结论均保留。

## 核实记录（对主线 1.28.18 逐条实读）

上面五轮结论是模型读代码得出的，其中至少两条与主干实际状态不符。以下是我按行号回读源码后的判定，实施时以本节为准。

| 结论 | 判定 | 依据 |
| --- | --- | --- |
| 五条差距第 1 条：XFF 客户端身份可自选 | **误判，撤回** | `framework/api/webapp.py:606-650` 已是「从右往左跳过可信代理、逐跳 `ipaddress.ip_address()` 校验、取第一个不可信跳」，且 `_trusted_proxies` 为空时完全忽略 XFF。函数体的注释写的是**修复前**的 `parts[0]` 老实现，被当成了现状。`1.28.18` 已按审计 D-15-1 修完。 |
| 五条差距第 5 条：逃逸 worker 的任务无在途上限 | **部分成立，需改写** | `framework/core/dispatch.py:47-57` 的 `after_message_sent` 任务**已经**登记进 `self._pending_tasks`（add + done_callback discard）。缺的是上限，不是登记。`framework/hooks.py:437-447` 的非短路 async handler 确实只挂 done_callback、不登记。动作改为：给 `_pending_tasks` 加可配置上限，并把 hook 的 fire-and-forget 并入同一登记入口。 |
| 五条差距第 2 条：启动收尾无条件报就绪 | 成立 | `framework/core/base.py:666-669` 路由预热失败仅 `logger.error`，`:675-678` 启动扩展点异常仅记日志，`:681-682` 无条件 `_ready = True` 并 set 事件。 |
| 五条差距第 2 条附带：插件加载异常后残留已起服务 | 成立 | `framework/core/base.py:523` 先置 `_running = True`，`:533-596` 起 worker/统计/心跳/看门狗/终端，`:599-604` 的 `await asyncio.to_thread(self._load_plugins_sync)` 与 `_finalize_startup` 均无 try/except。 |
| 五条差距第 3 条：非短路点同步 hook 内联执行 | 成立 | `framework/hooks.py:459-461` 同步 handler 直接 `handler(*hargs, **hkwargs)`，5s 超时只作用于短路点的 `run_coroutine_threadsafe(...).result(timeout=...)`（`:439-443`）。 |
| 五条差距第 4 条：SQLite 无跨进程互斥、busy_timeout 过短 | 成立 | `framework/database/migrations.py` 只有 `_mysql_lock`/`_release_mysql_lock`（`:897-960`），无 SQLite 对应实现；`framework/database/db_conn.py:227` 为 `busy_timeout=5000`，`:226` 设了 `wal_autocheckpoint=2000` 但全文无 `journal_size_limit`。 |
| 认证状态在进程内存 | 成立 | `framework/dual_auth.py:21` 自述「nonce 缓存：IP -> {nonce, expires_at}，内存存储」，`:33` 的 `_MAX_NONCE_CACHE` 是进程内上限。 |

因此 **P0 清单去掉 XFF 一项，其余保留**；`REPORT.md` 中关于 XFF 的「现象/根因/风险清单第 8 条以外的相关表述」按上表作废，不再作为待办。

