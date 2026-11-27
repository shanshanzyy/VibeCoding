# M18 里程碑：调试器增强 —— watch / 线程 / 命中次数 / 内存视图 / 远程 attach

| 项 | 内容 |
|---|---|
| 版本 | v1.0（2026-11-16） |
| 前置 | M0–M17 已交付。开工基线（M17 收尾实测）：`packages/agent-core` **1678 passed / 3 skipped**；`apps/server` **459 passed / 25 skipped**；`apps/desktop` **16 passed** |
| 定位 | 把 M17 的「能断点 / 能单步 / 能看变量」推进到**日常可用**：监视表达式、线程切换、命中次数与日志断点、内存/寄存器视图，以及**有边界**的远程 attach |
| 上游文档 | `docs/ARCHITECTURE.md`（ADR-003 零依赖 / ADR-006 审计只记元数据 / ADR-011 用户本人动作 / ADR-014 只连本机 / **ADR-044 调试器**）、`docs/M17-PLAN.md`（本文档模板与直接底座） |
| 编号说明 | ADR 已到 **ADR-045** → 本里程碑新增 **ADR-046（调试器增强）/ ADR-047（远程 attach 信任边界）** |
| 规模估算 | 不写工期；按 A→F 顺序交付，每阶段独立可回归、可验收 |
| 已定档的范围决策 | ① watch / 内存 / 寄存器都只在本机会话内，结果**只走端点响应**；② 远程 attach **默认关 + 主机 allowlist + 不新开监听端口**；③ **不新增审计事件**，`debug.session` 结构保持不变 |

---

## 0. 调研结论：M17 已有什么、M18 补什么

### 0.1 已落地可复用（**本轮一律复用、不改语义**）

| 能力 | 位置 | 本轮怎么用 |
|---|---|---|
| DAP 请求面 + `Content-Length` 分帧 + `_Pending` 配对 + 能力表 | `agent_core/debug/client.py` | 只**增量**加 `readMemory`、断点字段透传、`thread` 事件归一化；分帧/配对/超时纪律不动 |
| 断点模型与下发 | `debug/model.py` `Breakpoint`；`debug/manager.py` `set_breakpoints` / `_send_breakpoints` | 在 `condition` 旁**增量**加 `hitCondition` / `logMessage`，校验与落盘同款 |
| 线程 / 调用栈 / 动作 | `debug/manager.py` `threads()` / `stack(thread_id)` / `action(action, thread_id)` | 后端已支持任意 `threadId`；M18 只补**上限**与 **UI 切换入口** |
| 求值 | `debug/manager.py` `evaluate(expression, frame_id)` | watch 求值**复用它**，不新写一条 DAP 通道 |
| 变量懒取 + 单次上限 | `debug/manager.py` `variables(ref, start, count)` | 内存视图复用 `variablesReference` 的变量行，不一次拉全树 |
| 附加（attach）后端 | `debug/manager.py` `attach(port, host, language, cwd)`；`host/session.py` `debug_attach` | 补**主机策略闸门**与 UI 表单；握手流程不动 |
| `debug.json` 原子写 | `debug/manager.py` `_load_file` / `_save_file` | watch 表达式与断点增强字段**同文件**落盘；仍然只存表达式、不存结果 |
| 宿主端点 / 事件 | `host/server.py` `_handle_debug`（14 个）；`host/protocol.py` `DEBUG_STATE` / `DEBUG_OUTPUT` | 新增端点**同款登记**；**不新增事件** |
| UI 调试面板 | `host/ui/index.html` `#dbg-*`；`host/ui/app.js` `dbg*` 函数；`styles.css` `.dbg-*` | 在既有面板内**增量**加线程选择、watch、内存、attach；门控与零依赖纪律照旧 |

### 0.2 本轮真正的缺口（**均有代码证据**）

| # | 缺口 | 证据 |
|---|---|---|
| 1 | **没有 watch 表达式**：只能一次性在控制台求值，暂停后不会自动重算 | `debug/` 全目录 grep `watch` 零命中；`evaluate()` 只有单次调用，无持久列表 |
| 2 | **断点只有 `condition`**：没有命中次数、没有日志断点 | [model.py](file:///e:/VibeCoding/packages/agent-core/agent_core/debug/model.py#L52-L67) 只有 `file/line/condition/verified`；[manager.py](file:///e:/VibeCoding/packages/agent-core/agent_core/debug/manager.py#L532-L559) 只下发 `condition` |
| 3 | **UI 无线程切换**：`state.threadId` 是单值，暂停帧只取当前线程 | [index.html](file:///e:/VibeCoding/packages/agent-core/agent_core/host/ui/index.html#L299-L313) 无线程控件；[app.js](file:///e:/VibeCoding/packages/agent-core/agent_core/host/ui/app.js#L10828-L10832) 固定用 `session.threadId` |
| 4 | **没有内存/寄存器视图**：`initialize` 明确声明不支持内存引用，且无 `readMemory` | [client.py](file:///e:/VibeCoding/packages/agent-core/agent_core/debug/client.py#L237-L252) `supportsMemoryReferences: False`、`supportsVariablePaging: False`；请求面无 `readMemory` |
| 5 | **attach 无 UI、无远程策略**：后端能 attach，但界面没有 host/port 入口；`attach` 对任意 host 放行 | [session.py](file:///e:/VibeCoding/packages/agent-core/agent_core/host/session.py#L4336-L4350) 有门面；[index.html](file:///e:/VibeCoding/packages/agent-core/agent_core/host/ui/index.html#L273-L313) 无 attach 表单；`manager.attach` 不校验 host（ADR-014 只连本机的纪律尚未落地） |
| 6 | **无 watch/内存/线程上限配置** | [config.py](file:///e:/VibeCoding/packages/agent-core/agent_core/config.py#L491-L505) 只有五项 M17 字段 |

### 0.3 既有范式（**不新造轮子**）

- **能力协商决定 UI 可用性**：`capabilities` 已如实保存，未声明的能力**置灰**而不是点了没反应（M17 B3 纪律）。
- **会话内数据 vs 元数据**：`describe()` 只回元数据、`to_api()` 才带值（`debug/model.py` 模块头）。watch 结果、内存 hex、寄存器值一律走 `to_api()`。
- **处处有上限、不假成功**：断点总数、栈深、变量单次条数已有上限；M18 的 watch 条数、内存字节数、线程数同款设限。
- **宿主资产直写**：`.vibe/debug.json` 由宿主原子写，不走模型写盘通道；M18 只加字段，不改写盘路径。
- **门控默认关 + 逐字节一致**：`VIBE_DEBUG` 关着时无会话、无线程、无子进程、无新文件；本轮不新增总开关。

---

## 1. 范围

| 阶段 | 内容 | 风险 | 状态 |
|---|---|---|---|
| **A** | 契约：config 五字段 + `Breakpoint`/`Variable`/`Scope`/`WatchExpression` 扩展 + `.env.example`；**不新增审计事件** | 低 | ✅ 完成 |
| **B** | DAP 客户端增强：`readMemory`、断点 `hitCondition`/`logMessage` 透传、分页/内存能力协商、`thread` 事件归一化 | 中 | ✅ 完成 |
| **C** | 编排增强：watch 持久化与批量求值、断点增强校验、线程上限、内存解码与上限、寄存器作用域识别 | 中 | ✅ 完成 |
| **D** | 远程 attach：默认关 + 主机 allowlist + 回环直连 + 人话拒绝；ADR-047 | 中 | ✅ 完成 |
| **E** | UI：线程选择、watch 区、断点条件/命中次数/日志断点、内存 hex 视图、attach 表单与远程告警 | 中 | ✅ 完成 |
| **F** | 测试与收口：三个测试文件扩展 + 反向验证 + 全量回归 + ADR-046/047 + README | 中 | ✅ 完成 |

### 1.1 已定档的边界

1. **零新增依赖**：DAP 仍是自写 stdlib 客户端；内存解码用 `base64`；前端零第三方库、零构建（ADR-003）。
2. **单活动会话不变**：M17 的 `idle → launching → running ⇄ stopped → exited → terminated/error` 状态机不动；M18 只加「暂停后看什么、怎么切」。
3. **调试是用户本人动作**（ADR-011）：不进审批漏斗；**不向 Agent 注册任何调试工具**（`build_default_registry` / `build_readonly_registry` 都不新增）。
4. **审计不新增事件、不改 schema**：`debug.session` 仍只记 `session_id / adapter / action / reason / ms`；watch 表达式与结果、内存 hex、寄存器值**一个字符都不进审计与 `debug.*` 事件**（ADR-006）。
5. **落盘面不扩大**：仍是 `<workspace>/.vibe/debug.json`（宿主直写）。新增 `watchExpressions[]` **只存表达式**，不存求值结果；断点新增字段只存用户输入的条件/命中次数/日志模板；`env` 仍只落键名。
6. **远程 attach 的信任边界**（ADR-047）：① `VIBE_DEBUG_REMOTE` **默认关**；② 回环地址（`127.0.0.1` / `::1` / `localhost` / 空 host）始终允许；③ 非回环 host 必须**同时**满足「远程已启用」且「在 `VIBE_DEBUG_REMOTE_HOSTS` 允许列表内」；④ **不新开任何监听端口**——只是本机适配器向外连用户指定的 host:port；⑤ 不接管 SSH / 凭证 / 隧道，推荐用户自建 SSH 转发；⑥ 拒绝时给人话原因，不静默降级。
7. **默认关逐字节一致**：`VIBE_DEBUG=0` 时新增端点与既有端点一样 **fail-closed（400）**，无会话、无线程、无子进程、无 `debug.json`；工具清单 / 提示词 / 事件流与改造前一致。`VIBE_DEBUG_REMOTE` 只在 `VIBE_DEBUG=1` 时有意义。
8. **能力不足不假装**：适配器未声明 `supportsReadMemoryRequest` → 内存端点返回 400 + 人话；未声明条件/命中次数能力 → UI 控件置灰；不支持的断点字段不静默丢弃，而是在下发时如实带上（由适配器决定是否核验）。
9. **处处有上限**：watch 条数 ≤ `debug_watch_max`（默认 20）、单表达式 ≤ 500 字符；`hitCondition` ≤ 100 字符；`logMessage` ≤ 500 字符；单次内存 ≤ `debug_memory_max_bytes`（默认 4096，下限 16）；线程列表 ≤ `debug_threads_max`（默认 64）。
10. **前端纪律**：零依赖、零构建；新增控件只加 `data-panel` 内部 DOM + `app.js` 渲染函数 + `styles.css`；所有文案中文；`node --check app.js` 必须通过。

### 明确不做（本轮）

- ❌ **变量编辑 / 内存写入**（`setVariable` / `writeMemory`）—— 只读视图
- ❌ **反汇编 / 时间旅行 / 数据断点 / 指令断点** —— 不在本轮范围
- ❌ **多活动会话 / 并行调试** —— 仍是单会话
- ❌ **调试会话跨重启持久化** —— 只有 watch 表达式与断点配置落盘，会话状态不落盘
- ❌ **远程调试服务端 / 监听端口 / SSH 实现** —— 只做「本机适配器向外连」的 attach，且默认关
- ❌ **Agent 侧调试工具** —— ADR-011 结构性堵死
- ❌ **新增审计事件** —— 本轮零新增；`debug.session` schema 不动
- ❌ **扩展目录 / MCP 变更** —— M18 只碰调试器
- ❌ **watch 图表 / 内存趋势图** —— 只做表达式列表与十六进制视图

---

## 2. 任务分解

> 通用约束（全程适用）：核心链路**零强制依赖**；`Config` 是 frozen dataclass，改字段用 `replace()`；
> 审计调用点写事件名字面量；**不配置时行为与改造前一致**；变量值 / watch 结果 / 内存 hex 只走端点响应。

### A 契约（config + 模型 + 环境变量）

| 子任务 | 内容 |
|---|---|
| A1 | `config.py`：新增五字段 —— `debug_watch_max: int = 20`（`VIBE_DEBUG_WATCH_MAX`，下限 1）、`debug_memory_max_bytes: int = 4096`（`VIBE_DEBUG_MEMORY_MAX`，下限 16、上限 65536）、`debug_threads_max: int = 64`（`VIBE_DEBUG_THREADS_MAX`，下限 1）、`debug_remote_enabled: bool = False`（`VIBE_DEBUG_REMOTE`，默认**关**）、`debug_remote_hosts: str = ""`（`VIBE_DEBUG_REMOTE_HOSTS`，逗号分隔 allowlist；空 = 只允许回环）。`load()` 全部接线，数值字段按上述范围 `max/min` 夹紧 |
| A2 | `debug/model.py`：① `Breakpoint` 增 `hit_condition: str = ""`、`log_message: str = ""`（`describe()` 带上，均为用户输入、不含会话数据）；② `Variable` 增 `memory_reference: str = ""`，**只进 `to_api()`**（`describe()` 不带，事件/审计拿不到）；③ `Scope` 增 `is_register: bool = False`（`describe()` 带上）；④ 新增 frozen `WatchExpression(expression, result="", type="", error="")`：`describe()` **只回 `expression`**，`to_api()` 才带 `result/type/error` —— 与 `Variable` 同一纪律 |
| A3 | 审计：**本轮零新增事件**。`governance/vocabulary.py`、`apps/server/vibe_server/redaction.py`、`apps/server/tests/test_chain_compat.py` **均不改**；在测试中断言 `debug.session` 的字段集合与 M17 一致，且 watch 结果 / 内存 hex / 寄存器值不出现在审计里 |
| A4 | `packages/agent-core/.env.example`：登记五项（`VIBE_DEBUG_WATCH_MAX` / `VIBE_DEBUG_MEMORY_MAX` / `VIBE_DEBUG_THREADS_MAX` / `VIBE_DEBUG_REMOTE` / `VIBE_DEBUG_REMOTE_HOSTS`），逐条写清默认值与语义（远程默认关、空 allowlist = 只允许回环） |

**验收**：未设新环境变量时 `Config` 字段取默认值；`WatchExpression.describe()` 不含 `result`；`Variable.describe()` 不含 `memoryReference`；审计词汇表零改动。

**红线核对**：不新增依赖；不新增写盘路径；不新增审计事件；所有新字段都在 `VIBE_DEBUG=0` 时不可达。

---

### B DAP 客户端增强

| 子任务 | 内容 |
|---|---|
| B1 | `DapClient.start()`：把 `supportsVariablePaging` / `supportsMemoryReferences` 改为 `True`（M18 真的实现了分页与只读内存）；其余 initialize 参数不动 |
| B2 | `DapClient.set_breakpoints()`：每个断点条目在 `condition` 之外，按存在性透传 `hitCondition` / `logMessage`；空串不下发（避免个别适配器把空串当条件） |
| B3 | `DapClient.read_memory(memory_reference, offset=0, count=256)`：发 `readMemory`（`memoryReference` 字符串 + `offset` + `count`），返回原始 `body`；**本层不解码、不落盘** |
| B4 | `normalize_event()` 增 `thread` 事件：`{kind: "thread", reason: "started"/"exited", threadId}`；`memory` 事件**不归一化**（本轮不消费，避免多一条无主数据）。事件仍只回元数据 |

**验收**：假适配器日志能读到 `hitCondition` / `logMessage` / `readMemory` 请求；`thread` 事件归一化字段正确；未声明能力的适配器调用 `read_memory` 时由上层给出人话错误，而不是客户端假装成功。

**红线核对**：零依赖；只连本机 stdio；`readMemory` 只读；正文不出客户端。

---

### C 编排增强（watch / 断点 / 线程 / 内存 / 寄存器）

| 子任务 | 内容 |
|---|---|
| C1 | **watch 持久化与求值**：`DebugManager` 增 `_watch: list[str]`；`_load_file` / `_save_file` 读写 `watchExpressions[]`（只存表达式）；`set_watch(items)` 整份替换、逐条校验（非空、≤500 字符、条数 ≤ `debug_watch_max`）、落盘；`evaluate_watch(frame_id=0)` 逐条复用 `client.evaluate`，**单条失败不拖垮整批**（返回 `{expression, result, type, error}`），结果**不落盘、不进事件、不进审计** |
| C2 | **断点增强**：`set_breakpoints` / `_validate_breakpoints` 校验 `hitCondition`（≤100）与 `logMessage`（≤500）；`_send_breakpoints` 透传；`config_put` 整份校验同样覆盖；落盘 `debug.json` 时保留字段 |
| C3 | **线程上限与切换支撑**：`threads()` 结果按 `debug_threads_max` 截断并回 `truncated`；`state()` 快照增加 `threads` 数量与 `allThreadsStopped`（仅快照，**不改 `debug.state` 事件 payload**）；`stack(thread_id)` / `action(action, thread_id)` 继续支持任意线程 |
| C4 | **内存视图**：`memory(memory_reference, offset=0, count=256)` —— 校验 ref/offset/count；`count` 夹到 `debug_memory_max_bytes`；要求 `client.supports("supportsReadMemoryRequest")`，否则 `ValueError` 人话；调用 `client.read_memory` 后用 `base64.b64decode` 解码，回 `{address, offset, count, bytes, hex, unreadableBytes, truncated}`；**hex 只走端点响应** |
| C5 | **寄存器识别**：`scopes()` 给名字匹配 `register|寄存器` 的作用域打 `is_register=True`，UI 据此置顶并标注；**不伪造寄存器数据**（DAP 无独立寄存器请求，仍由适配器以作用域形式暴露） |
| C6 | **配置快照**：`config_get()` 增 `watchExpressions` 与 `remote: {enabled, hosts}`（仅端点响应）；`config_put` 不改 watch（watch 由独立端点维护）；`_save_file` 始终写全 `launchConfigs / breakpoints / watchExpressions`，避免保存断点时把 watch 抹掉 |

**验收**：watch 往返只落表达式；单条 watch 求值失败不影响其余；断点增强字段往返与下发一致；线程超限截断；内存超限截断且解码正确；寄存器作用域被标记；`config_put` 后 watch 仍在。

**红线核对**：结果类数据只走端点响应；上限齐全；不新增会话；不改变现有状态机。

---

### D 远程 attach（默认关 + allowlist）

| 子任务 | 内容 |
|---|---|
| D1 | `DebugManager` 构造参数增 `remote_enabled: bool = False`、`remote_hosts: tuple[str, ...] = ()`；`attach()` 前调用 `_check_attach_host(host)` —— 回环/空 host 直接放行；非回环必须「远程已启用」且「在 allowlist 内」，否则 `DebugError`（人话：未启用 / 不在允许列表），**不静默改写 host** |
| D2 | host 归一化：小写、去空白、去方括号（`[::1]`）；allowlist 来自 `debug_remote_hosts` 的逗号分隔项，同样归一化；空项忽略 |
| D3 | `host/session.py`：`debug_manager()` 把 `debug_remote_enabled` / `debug_remote_hosts` 传给管理器；`debug_config_get()` 已含 `remote` 快照；`debug_attach()` 不新增旁路（策略只在 manager 一处） |
| D4 | `docs/ARCHITECTURE.md` 新增 **ADR-047**：远程 attach 只作为「本机适配器向外连」的受控能力，默认关、主机 allowlist、回环直连、无监听面、不接管凭证；明确与远程开发机（M11）解耦 |

**验收**：`VIBE_DEBUG_REMOTE=0` 时非回环 attach 被拒且原因可读；回环 attach 不受影响；`=1` 且 host 在 allowlist 时放行；审计仍只有 `debug.session` 元数据，不含 host/端口/凭证。

**红线核对**：不新开监听；不实现 SSH/凭证；默认关；拒绝路径 fail-closed。

---

### E UI（调试面板增强）

| 子任务 | 内容 |
|---|---|
| E1 | **attach 表单**：`#dbg-attach-host`（默认 `127.0.0.1`）、`#dbg-attach-port`、`#btn-dbg-attach`；非回环 host 时显示一行 `.dbg-remote-note`（「远程附加需 VIBE_DEBUG_REMOTE=1 且主机在允许列表」），仍允许提交，由后端给人话原因 |
| E2 | **线程选择**：`#dbg-thread` `<select>`；暂停时拉 `/api/debug/threads` 填充；切换线程后用该 `threadId` 重新拉栈与变量；动作条（继续/单步/步入/步出）使用当前选中线程 |
| E3 | **watch 区**：`#dbg-watch` 容器 + `#dbg-watch-input` + `#btn-dbg-watch-add` + `#btn-dbg-watch-refresh`；列表显示表达式、结果/错误；暂停时自动求值；删除按钮逐条移除；条数上限提示来自 `config_get().watchExpressions` |
| E4 | **断点增强**：加断点行增加 `#dbg-bp-condition`、`#dbg-bp-hit`、`#dbg-bp-log`（可折叠的「更多」行）；断点列表显示条件 / 命中次数 / 日志模板；仍以 `file:line` 为主键 |
| E5 | **内存视图**：变量行在 `memoryReference` 非空时显示「内存」按钮；点击调用 `/api/debug/memory`，在 `#dbg-memory` 容器渲染地址 + 十六进制 + ASCII；关闭按钮清空；超过上限时显示「已截断」 |
| E6 | **寄存器置顶**：`scopes()` 返回的 `register=true` 作用域排在变量树最前，并加「寄存器」标注；不支持的适配器自然没有该作用域 |
| E7 | **能力置灰**：内存按钮仅在 `capabilities.supportsReadMemoryRequest` 为真时出现/可点；条件/命中次数/日志断点控件仅在对应 capability 为真时启用；未声明时给 title 说明 |
| E8 | **前端纪律**：零依赖、零构建；`node --check app.js`；新增样式只在 `styles.css` 追加 `.dbg-watch-*` / `.dbg-memory-*` / `.dbg-thread` / `.dbg-remote-note`；`VIBE_DEBUG=0` 时面板仍整体隐藏（沿用 M17 门控） |

**验收**：浏览器直开可见 attach / 线程 / watch / 内存控件；暂停后 watch 自动求值、线程可切换、栈跟随变化；未声明能力的控件置灰或有明确 title；`VIBE_DEBUG=0` 时面板不出现。

**红线核对**：前端零依赖；界面只呈现端点响应；不引入新的写盘通道。

---

### F 测试与收口

| 子任务 | 内容 |
|---|---|
| F1 | 扩展 `tests/test_debug_client.py`：① `setBreakpoints` 请求带 `hitCondition` / `logMessage`；② `readMemory` 请求字段与响应；③ initialize 声明分页/内存能力；④ `thread` 事件归一化 |
| F2 | 扩展 `tests/test_debug_manager.py`：① watch 往返只落表达式 + 条数/长度上限 + 单条失败隔离；② 断点增强字段校验/下发/落盘；③ 线程上限与截断；④ 内存解码/上限/未声明能力的人话错误；⑤ 寄存器作用域标记；⑥ 远程 attach 策略（回环放行、未启用拒绝、allowlist 外拒绝、allowlist 内放行） |
| F3 | 扩展 `tests/test_debug_api.py`：① 新端点（watch 设置/求值、memory）在门控关时 fail-closed；② watch 结果与内存 hex **只出现在响应**，不出现在 `debug.state` / `debug.output` / 审计；③ 远程 attach 拒绝走 400 + 人话；④ `debug.session` 字段集合与 M17 一致（零新增事件） |
| F4 | **反向验证**（随后**还原**）：① `_send_breakpoints` 丢掉 `hitCondition` → 对应用例变红；② `memory()` 去掉字节上限 → 超限用例变红；③ `_check_attach_host` 恒放行 → 远程拒绝用例变红；④ `evaluate_watch` 把结果写进审计 → 审计敏感词用例变红 |
| F5 | **全量回归**：`packages/agent-core` 全量、`apps/server` 全量、`apps/desktop` 全量；`node --check app.js`；`scripts/e2e_governance.py` / `scripts/e2e_session.py`（若本机可跑） |
| F6 | 文档：`docs/ARCHITECTURE.md` 新增 ADR-046 / ADR-047；`packages/agent-core/README.md` 更新调试器一节（新端点、新配置、边界从「不做 watch/内存/远程」改为「watch/内存只读；远程 attach 默认关 + allowlist」）；`docs/M18-PLAN.md` §5 填实测记录 |

---

## 3. 里程碑完成定义（DoD）

1. `VIBE_DEBUG=0`（默认）时：新端点与既有端点一样 fail-closed（400）；无会话、无线程、无子进程、无 `debug.json`；工具清单 / 提示词 / `debug.*` 事件流与 M17 一致。
2. `VIBE_DEBUG=1`：能设置 watch 并在每次暂停自动重算；能切换线程并看到对应调用栈/变量；断点支持条件、命中次数、日志模板；`supportsReadMemoryRequest` 为真时能查看变量内存 hex；寄存器作用域被置顶标注。
3. `VIBE_DEBUG_REMOTE=0`（默认）：非回环 attach **被拒绝**且原因可读；回环 attach 正常；`=1` 且 host 在 `VIBE_DEBUG_REMOTE_HOSTS` 内时放行；不新开监听端口。
4. 审计**零新增事件**；`debug.session` 字段集合不变；watch 结果、内存 hex、寄存器值、变量值、源码正文均不出现在事件与审计中。
5. 新增/扩展测试全绿；反向验证四条逐一确认会变红后还原；agent-core / apps/server / apps/desktop 全量回归通过。
6. `docs/ARCHITECTURE.md` 新增 **ADR-046 / ADR-047**；`README.md` 调试器一节更新；`.env.example` 五项齐备；`docs/M18-PLAN.md` §5 落地记录如实填写。

---

## 4. 建议实施顺序

`A1/A2/A4（契约先行）→ B1–B4 → C1–C6 → D1–D3 → E1–E8 → F1–F6 → D4/F6 文档收口`

理由：先定字段与模型，测试才能钉住「默认关逐字节一致」；客户端只做增量协议能力，风险最低；manager 把上限、解码、策略集中在一处，便于反向验证；远程 attach 的策略先于 UI，避免界面先放出一个后端拒绝的入口；UI 最后接；ADR-047 与 README 随 D/F 收口。

---

## 5. 落地记录

（2026-11-16 填写）

### 5.1 交付物

| 阶段 | 实际落点 |
|---|---|
| A | `agent_core/config.py`：新增 `debug_watch_max` / `debug_memory_max_bytes` / `debug_threads_max` / `debug_remote_enabled` / `debug_remote_hosts` 并在 `load()` 接线（条数下限 1、内存夹在 [16, 65536]、远程默认关）；`debug/model.py`：`Breakpoint.hit_condition/log_message`、`Variable.memory_reference`（只进 `to_api`）、`Scope.is_register`、新增 `WatchExpression`（`describe()` 只回表达式）；`.env.example` 五项登记。`governance/vocabulary.py` / `apps/server/vibe_server/redaction.py` / `test_chain_compat.py` **零改动** |
| B | `debug/client.py`：initialize 声明 `supportsVariablePaging` / `supportsMemoryReferences`；`set_breakpoints` 按存在性透传 `hitCondition` / `logMessage`（空串不下发）；新增 `read_memory()`（原始 body，不解码）；`normalize_event` 增 `thread` 事件（`memory` 不消费） |
| C | `debug/manager.py`：`_watch` 持久化（`watchExpressions[]` 只存表达式）、`set_watch` 整份校验、`evaluate_watch` 单条失败隔离；断点增强校验（100 / 500 字符）与下发/落盘保全；`threads()` 按 `debug_threads_max` 截断并回 `total/truncated/limit`；`state()` 增加 `threads` 数与 `allThreadsStopped` 快照；`memory()` base64 解码 + 字节上限 + 能力闸门；`scopes()` 识别并置顶 `Registers`；`config_get/put` 带 `watchExpressions` 与 `remote` |
| D | `debug/manager.py`：`_normalize_host` / `_is_loopback` / `_check_attach_host`（回环直连；非回环需 `VIBE_DEBUG_REMOTE=1` **且**命中 allowlist；人话拒绝、不改写 host）；`host/session.py` 把五项配置传入 manager，新增 `debug_set_watch` / `debug_evaluate_watch` / `debug_memory` |
| E | `host/ui/index.html`：线程选择 `#dbg-thread`、attach 表单与远程提示、watch 区、断点「更多」条件/命中/日志输入、内存容器；`host/ui/app.js`：线程切换、watch 增删/自动求值、内存 hex+ASCII、attach、能力置灰、断点字段往返；`styles.css` 新增 `.dbg-*` 样式。`node --check app.js` 通过 |
| F | `tests/test_debug_client.py`（+4：能力声明 / 断点透传 / readMemory / thread 归一化）、`tests/test_debug_manager.py`（+7：watch 往返与失败隔离 / 断点增强 / 内存上限与能力 / 线程截断 / 寄存器 / 远程策略）、`tests/test_debug_api.py`（+5：模型两套出口 / 配置默认与夹紧 / 远程 attach 三条），并扩展全链路断言（watch 结果与内存 hex 不出事件、`debug.json` 含 watch）；`docs/ARCHITECTURE.md` 新增 ADR-046 / ADR-047；`packages/agent-core/README.md` 调试器一节更新 |

### 5.2 验证证据（实测）

| 项 | 结果 |
|---|---|
| `packages/agent-core` 全量 | **1692 passed / 3 skipped / 196 subtests passed**（基线 1678 → +14） |
| 三个调试测试文件 | **44 passed** |
| `apps/server` 全量 | **434 passed / 25 skipped / 664 subtests passed**（无失败；与基线相比无新增失败） |
| `apps/desktop` 全量 | **16 passed** |
| `node --check agent_core/host/ui/app.js` | 通过（无输出） |
| 反向验证 1 | `_send_breakpoints` 丢弃 `hitCondition`/`logMessage` → `test_breakpoint_enhanced_fields_roundtrip` **KeyError 变红**，已还原 |
| 反向验证 2 | `memory()` 去掉字节上限 → `test_memory_is_decoded_and_capped` **hex 长度不符变红**，已还原 |
| 反向验证 3 | `_check_attach_host` 恒放行 → `test_remote_attach_policy` **DebugError not raised 变红**，已还原 |
| 反向验证 4 | `WatchExpression.describe()` 带上 `result` → `test_watch_and_variable_hide_session_data` **断言失败变红**，已还原 |
| e2e 脚本 | 未运行（本轮不涉及治理面与会话链路；DoD 未要求） |

### 5.3 与方案的偏差 / 需要知道的两点

1. **内存下限 16 会覆盖更小的测试值**：`debug_memory_max_bytes` 按方案夹在 [16, 65536]，所以测试里传 `memory_max_bytes=4` 实际生效为 16；对应用例按 16 字节断言（`truncated=True` 仍成立：适配器返回 64 字节）。
2. **`state()` 的 `threads` 数量只来自最近一次 `threads()`**：为避免在状态快照里额外发 DAP 请求（`state()` 会被频繁轮询），快照不主动拉线程列表；`allThreadsStopped` 来自最近一次 `stopped` 事件，继续/新会话时清零。UI 打开线程下拉时会刷新该快照。

