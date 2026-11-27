# M17 里程碑：调试器与插件生态 —— 任务清单与方案

| 项 | 内容 |
|---|---|
| 版本 | v1.0（2026-11-16） |
| 前置 | M0–M16 已交付。开工基线（M16 收尾实测）：agent-core **1637 passed / 1 skipped**；`apps/server` releases 专项 **15 passed**；`apps/desktop` **16 passed** |
| 定位 | 补两件**用户侧**能力：① **调试器** —— 从「跑测试看输出」推进到**真的断点 / 单步 / 变量 / 调用栈**；② **插件生态** —— 把 MCP 从「一个个手工加 server」推进到**有目录、能发现、能启停、可校验指纹**的扩展面 |
| 上游文档 | `docs/ARCHITECTURE.md`（ADR-003 零依赖 / ADR-006 审计只记元数据 / ADR-008 高危审批 / ADR-011 用户本人动作 / ADR-014 语言服务器只连本机 / **ADR-032 后台 Agent 默认关**）、`docs/M5-PLAN.md`（LSP 三件套，本轮复用范式）、`docs/M6-PLAN.md`（MCP / 交互终端）、`docs/M10-PLAN.md`（本文档模板） |
| 方案来源 | `.trae/documents/调试器与插件生态-实施方案.md`（2026-10-16 草案，原拟 M11；因 M11 槽位被远程工作面占用而顺延，本文档为其 M17 正式版） |
| 编号说明 | `docs/` 官方序列已到 **M16 客户端自动更新收口**；ADR 已到 **ADR-043** → 本里程碑新增 **ADR-044（调试器）/ ADR-045（插件生态）** |
| 规模估算 | 不写工期；按 A→F 顺序交付，每阶段独立可回归、可验收 |
| 已定档的范围决策 | ① 调试器 = **自写零依赖 DAP 客户端**（复用 LSP 范式，起标准 debug adapter）；② 插件生态 = **复用 MCP 做「扩展目录」**（不新造清单机制）；③ 信任与分发 = **纯本机，治理面不参与** |

---

## 0. 调研结论：现状与缺口界定（**先划清，不重造轮子**）

### 0.1 已落地可复用（**本轮一律复用、不改语义**）

| 能力 | 位置 | 本轮怎么用 |
|---|---|---|
| **stdio JSON-RPC 客户端**：`Content-Length` 分帧 + 后台读线程 + `_Pending` 事件配对 + 写锁 + `scrub_env()` + `shell=False` | `agent_core/lsp/client.py` | **DAP 与 LSP 同一个协议族**（同款分帧、同款 id/通知二分）。`DapClient` 直接照此范式写，不引入任何框架 |
| **适配器探测表**：`ServerInfo(available/argv/reason)` + `shutil.which` 探测 + `to_api()`，argv 只来自常量表 | `agent_core/lsp/servers.py` | 调试适配器**同款探测表**（`AdapterInfo`）：debugpy / lldb-dap / netcoredbg / delve，argv 不含用户输入 |
| **常驻进程生命周期**：按 key 缓存、空闲回收、`atexit` 兜底、崩一次重启一次再标记不可用 | `agent_core/lsp/manager.py` | 调试会话管理器同款生命周期（单活动会话 + 停止即回收） |
| **进程树终止**：Windows `taskkill /T /F`、POSIX 进程组信号、`_process_alive` | `agent_core/terminal/manager.py` | 停止调试时回收**调试适配器 + 被调试程序**两棵进程树 |
| **外部工具通道**：`McpServerConfig`（stdio/http）、`mcp__<server>__<tool>` 前缀隔离、恒 `Risk.REVIEW`、参数 schema 清洗、配置**原子写 + 写前校验 + 变更重载** | `agent_core/mcp/registry.py`、`agent_core/mcp/manager.py` | 扩展目录的**安装 / 启停 / 重载**全部复用这套，不另立一套配置读写 |
| **MCP 管理界面** | `host/ui/`（`data-panel="mcp"`）+ 设置端点 | 扩展面板在它之上加「目录 + 指纹 + 一键安装」，不废掉它 |
| **UI / 事件 / 审计三件套** | `host/protocol.py`（事件表 + 端点表）、`host/ui/index.html`（`data-panel`）、`governance/vocabulary.py`（`_RULES`） | 新增 `debug.*` / `extension.*` 事件与端点**同款登记**；新审计事件**三处同步** |
| **落盘范式（宿主直写）** | `checkpoint.py`（`.vibe/checkpoints/`）、`scheduler/store.py`（`.vibe/scheduler.db`） | launch 配置 `debug.json`、扩展指纹台账**同款宿主资产**（不走模型写盘通道） |

### 0.2 本轮真正的缺口

| # | 缺口 | 证据 |
|---|---|---|
| 1 | **完全没有调试会话** —— 无 DAP、无断点、无单步、无变量/调用栈；现在只能「跑测试 + 看文本输出」 | 全仓 grep `DAP\|debugAdapter\|debugpy\|lldb-dap\|netcoredbg\|delve\|breakpoint` **零命中**；`tools/shell.py::run_command` 与 `tools/test_loop.py` 只做「跑完读输出」 |
| 2 | **`run_command` 的结果是一次性快照**，进程跑完才回，**没有「暂停 → 交互」这条路径** | `host/protocol.py` 的 `run.tool_output` 是流式回显，但**不可回写 stdin、不可暂停** |
| 3 | **扩展面无「目录」** —— 每个 MCP server 都得用户手写命令与参数，没有可发现清单、没有来源与指纹 | `mcp/registry.py` 只做「读现有配置」；无内置清单、无 `fingerprint` |
| 4 | **扩展无「已装状态」台账** —— 装了什么、从哪来、装的是不是被换过，界面上看不到 | 无 `extensions` 相关文件；`mcp/registry.py` 的配置里只有命令与参数 |
| 5 | **无「调试 / 扩展」界面入口** | 活动栏 `data-panel`（`explorer/changes/tools/audit/history/git/tests/memory/mcp/tasks/schedules` 等）无二者 |

### 0.3 既有范式（**不新造轮子**）

- **协议分帧**：`lsp/client.py` 的「头部读到空行 → 按 `Content-Length` 精确读满」—— DAP **逐字同款**。
- **读写分离**：读线程统一消费、请求侧只等自己的 `Event`；否则「你在等响应、它先发通知」会死锁 —— DAP 的 `stopped`/`output` 事件正是这种主动推送。
- **argv 只来自受信源**：`lsp/servers.py` 的常量表 + `shutil.which` 绝对路径 + 用户配置（**不拼任意输入**）—— DAP 适配器与扩展命令同款纪律。
- **配置原子写 + 写前校验 + 变更重载**：`mcp/registry.py` —— 扩展安装**直接调用它**，不复制一份。
- **门控默认关 + 逐字节一致**：M6–M10 七条 `VIBE_*` 开关的既有纪律。

---

## 1. 范围

| 阶段 | 内容 | 风险 | 状态 |
|---|---|---|---|
| **A** | 基础与契约（config 九字段 + 审计 `debug.session` / `extension.change` 三同步 + 适配器与目录契约 + `.env.example`） | 中 | ✅ 已完成 |
| **B** | 调试会话核心（`debug/adapters.py` 探测表 + `debug/client.py` DAP 帧编解码 + `debug/model.py` 元数据模型） | 高 | ✅ 已完成 |
| **C** | 调试会话编排与宿主接线（`debug/manager.py` 单活动会话 + `host/session.py` 门面 + 端点 + `debug.*` 事件） | 高 | ✅ 已完成 |
| **D** | 扩展目录（`extensions/catalog.py` 内置清单 + `extensions/state.py` 指纹台账 + 复用 `mcp/registry.py` 安装/重载） | 中 | ✅ 已完成 |
| **E** | UI（「调试」面板：断点 / 调用栈 / 变量 / 调试控制台；「扩展」面板：目录 / 已装 / 指纹 / 一键安装） | 中 | ✅ 已完成 |
| **F** | 测试与收口（四个测试文件 + 反向验证 + 全量回归 + 文档 / ADR-044、ADR-045） | 中 | ✅ 已完成 |

### 1.1 已定档的边界（用户已确认 + 红线推导）

1. **调试器 = 自写零依赖 DAP 客户端**（用户已选）：复用 `lsp/client.py` 的分帧 / 配对 / 写锁 / `scrub_env` 范式，通过 **stdio** 起标准 debug adapter，**不引入任何第三方 DAP / 调试库**（ADR-003）。
2. **只连本机标准输入输出**（ADR-014 沿用）：`shell=False` + argv 数组直连，**不做远端调试**（远程开发机能力不参与本轮）。
3. **调试是「用户本人动作」**（ADR-011）：与交互终端同口径 —— 用户点「开始调试」就是显式动作，**不进 Agent 审批漏斗**；同时**不向 Agent 注册任何调试工具**（`build_default_registry` 与 `build_readonly_registry` **都不新增**）——「Agent 自己开调试会话」这条路径从结构上堵死。
4. **写盘面不扩大**：launch 配置 `debug.json` 与扩展指纹台账属**宿主资产**，由宿主按绝对路径**直写**（同 `.vibe/checkpoints/`、`.vibe/scheduler.db`），**不走**模型写盘通道；模型仍然不能写 `.vibe/`。
5. **插件生态 = 复用 MCP 做「扩展目录」**（用户已选）：**不新造** `plugin.json` / 清单式扩展机制、**不做插件运行时**（扩展 == 声明式 MCP server 条目）。安装 / 启停 / 重载**直接复用** `mcp/registry.py` 的原子写与写前校验；外部工具仍全走 `mcp__<server>__<tool>` 前缀与**恒 `Risk.REVIEW`** 漏斗（ADR-015）。
6. **纯本机，治理面不参与**（用户已选）：扩展**来源与信任完全由本机配置决定**；**不新增** server 侧策略字段、不改 `apps/server/**`（除审计词汇表三同步）、不新增治理面接口。
7. **默认关、逐字节一致**：`VIBE_DEBUG`（调试）与 `VIBE_EXTENSIONS`（扩展目录）**均默认关**。关着时 —— **无端点、无线程、无子进程、无页签、无库文件、无新事件**，工具清单 / 提示词 / 事件流与改造前**逐字节一致**。
8. **审计只记元数据**（ADR-006）：`debug.session` 只记 `sessionId / adapter / action / reason / ms`；`extension.change` 只记 `id / action / source / fingerprint / enabled`。**变量值、源码正文、调试输出正文一个字符都不出机**。

### 明确不做（本轮）

- ❌ 引入 `debugpy` / `DAP` 的任何 Python 包或框架（ADR-003）—— 协议自写，适配器是**装在机器上的外部程序**
- ❌ **远程调试**（远端 attach、远端适配器）—— 与远程开发机能力解耦，本轮只做本机
- ❌ **可视化增强**：watch 图表、内存视图、反汇编、时间旅行调试
- ❌ **Agent 侧调试工具**（`debug_*` 不进 registry）—— ADR-011 结构性堵死
- ❌ **联网扩展市场**：目录是**内置纯本机清单**（随包分发），不做在线检索 / 下载（ADR-006）
- ❌ **插件运行时 / 代码执行**：扩展只声明「起哪个 MCP server、什么 argv」，**不在本机执行第三方代码**
- ❌ **扩展沙箱隔离**：沿用 MCP 既有信任边界（恒 REVIEW + argv 只来自受信配置），不新造隔离层
- ❌ **治理面扩展分发 / 白名单**（用户已选：纯本机）
- ❌ **调试会话的跨重启持久化**：断点与 launch 配置可持久化，**会话状态不跨重启**
- ❌ 扩展的**自动更新 / 版本管理**（只看指纹，不拉新版本）

---

## 2. 任务分解

> 通用约束（全程适用）：核心链路**零强制依赖**（`dependencies` 保持 `[]`、前端零第三方库）；
> 新审计事件 `debug.session` / `extension.change` **三处同批同步**
> （`agent_core/governance/vocabulary.py` 的 `_RULES` / `apps/server/vibe_server/redaction.py` 的 `_SCHEMA` /
> `apps/server/tests/test_chain_compat.py` 的 `_sample_locals()`），且审计调用点**写事件名字面量**
> （AST 扫描只认 `record("debug.session", ...)`）；`Config` 是 frozen dataclass，改字段用 `replace()`；
> **不配置时行为与改造前逐字节一致**。

### A 基础与契约（config + 审计三同步 + 适配器/目录契约）

| 子任务 | 内容 |
|---|---|
| A1 | `config.py`：新增九字段 —— `debug_enabled: bool = False`（`VIBE_DEBUG`，默认**关**）、`debug_adapter: str = ""`（`VIBE_DEBUG_ADAPTER`，**显式适配器命令覆盖**；空 = 按被调文件语言探）、`debug_config: str = ""`（`VIBE_DEBUG_CONFIG`，launch 配置路径覆盖；空 = 默认）、`debug_request_timeout: int = 20`（`VIBE_DEBUG_TIMEOUT`，单请求等待上限**下限 1**）、`debug_max_breakpoints: int = 100`（`VIBE_DEBUG_MAX_BREAKPOINTS`）、`extensions_enabled: bool = False`（`VIBE_EXTENSIONS`，默认**关**）、`extensions_catalog: str = ""`（`VIBE_EXTENSIONS_CATALOG`，清单路径覆盖；空 = 内置）、`extensions_state: str = ""`（`VIBE_EXTENSIONS_STATE`，指纹台账落点覆盖；空 = 默认）、`extensions_max_entries: int = 64`（`VIBE_EXTENSIONS_MAX`，清单条目上限）。新增只读 property `debug_config_path`（`<workspace>/.vibe/debug.json`）、`extensions_state_path`（`~/.vibe/extensions.json`，家目录不可写时回退 `<workspace>/.vibe/`）；`load()` 全部接线 |
| A2 | 新增 `agent_core/debug/__init__.py` + `agent_core/debug/adapters.py`：**纯 stdlib** 的**调试适配器探测表**。`AdapterInfo(available / argv / command / reason / languages)`，照 `lsp/servers.py` 的 `ServerInfo` 范式；`probe_adapter(language, override="") -> AdapterInfo`，`to_api()` 给人话与机器字段。候选（**全部是「机器上装没装」的外部程序，不是 Python 依赖**）—— Python：`python -m debugpy.adapter`（探测 `python -c "import debugpy"` 或 `debugpy` 可执行）；C/C++/Rust：`lldb-dap` / `lldb-vscode`；Go：`dlv dap`；Node：`node --inspect-brk` 经 `--interpreter=node`（可选）。**argv 只来自本表常量 + `shutil.which` 绝对路径，绝不拼接用户输入**；没探到就返回 `reason`（人话），调用方降级到「运行面板」并如实说明 |
| A3 | 新增 `agent_core/debug/model.py`：`DebugSessionSpec`（frozen：`session_id / adapter / argv / cwd / program / mode`（`launch`/`attach`）/ `created_at`）、`Breakpoint(file, line, condition)`、`StackFrame(id, name, file, line, column)`、`Scope(name, variables_reference, expensive)`、`Variable(name, value, type, variables_reference)`。全部提供 `describe() -> dict`，**只回元数据**（`Variable.value` 属会话内数据，**只走端点响应、不进事件与审计**，与 `AgentTask.describe()` 同纪律） |
| A4 | 审计词汇**三同步**：新增两个事件 —— `debug.session`（`session_id: str` / `adapter: str` / `action: str`（`launch`/`attach`/`stop`）/ `reason: str`（`user`/`exit`/`error`/`timeout`）/ `ms: int`）与 `extension.change`（`id: str` / `action: str`（`install`/`remove`/`toggle`）/ `source: str`（`catalog`/`local`）/ `fingerprint: str` / `enabled: bool`），**全元数据、不含正文**。登记 —— ① `governance/vocabulary.py` `_RULES`（**`Rule.fields` 键序 = 上传名 → (本地名, 类型)**）；② `apps/server/vibe_server/redaction.py` `_SCHEMA`；③ `apps/server/tests/test_chain_compat.py` `_sample_locals()` |
| A5 | `packages/agent-core/.env.example`：登记九项（`VIBE_DEBUG` / `VIBE_DEBUG_ADAPTER` / `VIBE_DEBUG_CONFIG` / `VIBE_DEBUG_TIMEOUT` / `VIBE_DEBUG_MAX_BREAKPOINTS` / `VIBE_EXTENSIONS` / `VIBE_EXTENSIONS_CATALOG` / `VIBE_EXTENSIONS_STATE` / `VIBE_EXTENSIONS_MAX`），逐条写清默认值与语义 |

**验收**：`VIBE_DEBUG` / `VIBE_EXTENSIONS` 未设时行为**逐字节一致**；`probe_adapter("python")` 在没装 debugpy 的机器上返回 `available=False` + 非空 `reason`（不抛异常）；`describe()` 输出**不含变量值与源码**。

**红线核对**：不新增依赖（自写协议 + 外部程序探测）；不新增写盘面（A 阶段只读）；两个新事件只记元数据、三处同步到位。

---

### B 调试会话核心（DAP 客户端 + 帧编解码 + 元数据模型）

| 子任务 | 内容 |
|---|---|
| B1 | 新增 `agent_core/debug/client.py`：`DapClient(argv, cwd, *, name="", timeout=20.0)`。**逐字照 `lsp/client.py` 的三条纪律** —— ① **按 `Content-Length` 分帧，不按行读**（DAP 正文含换行是常态）；② **后台读线程 + `_Pending` 事件配对**（适配器会主动推 `stopped` / `output` / `terminated`，读写耦合必死锁）；③ `shell=False` + `scrub_env()` + argv 数组。写侧同一把写锁；读线程把 `event` 消息**投给上层回调**、把 `response` 消息配对给等待方。`start()` 发 `initialize` 握手（`seq` 递增、`Content-Length` 帧），`close()` 关 stdin → `join` → 进程树终止兜底 |
| B2 | **DAP 请求面**（`DapClient` 方法，逐条对应协议命令）：`initialize / launch / attach / setBreakpoints / setExceptionBreakpoints / configurationDone / threads / stackTrace / scopes / variables / continue / next / stepIn / stepOut / pause / evaluate / disconnect / terminate`。**每个请求都带 `seq` 与等待上限 `timeout`**，超时抛 `DebugError`（不静默返回空 —— 与 LSP「等不到就给空结果」的不同点在于：调试命令静默失败会让界面显示「已继续」但其实没继续，这类**假成功**必须拒绝） |
| B3 | **能力协商**：`initialize` 响应里的 `capabilities{}` 如实保存（如 `supportsConditionalBreakpoints` / `supportsEvaluateForHovers` / `supportsConfigurationDoneRequest`），**界面据此置灰不支持的控件**，不假装支持；缺 `configurationDone` 能力时跳过该请求而不是发一条注定失败的帧 |
| B4 | **事件上抛约定**：`DapClient` 只做**归一化**（把 `stopped.reason / threadId / hitBreakpointIds`、`output.category / text`、`exited.exitCode`、`terminated` 转成 `model.py` 的元数据对象），**不打印、不落盘、不写审计** —— 与 `lsp/manager.py`「只产出数据、绝不落盘」同一条边界 |

**验收**：`test_debug_client.py` 用**脚本化假适配器进程**（`python -c` 起的读 stdin/写 stdout 的假 DAP）——
① 含换行的正文能**整帧**读出（按行读会拆帧 → 该用例变红）；② 适配器**先发事件再发响应**时请求不死锁；
③ 请求超时抛 `DebugError`；④ 适配器进程死掉后 `failure` 非空且后续请求**不再 hang**；⑤ `close()` 后**无残留子进程**。

**红线核对**：零依赖；只连本机 stdio；不上抛正文到审计。

---

### C 调试会话编排与宿主接线

| 子任务 | 内容 |
|---|---|
| C1 | 新增 `agent_core/debug/manager.py`：`DebugManager(*, audit, timeout=20, max_breakpoints=100, workspace, config_path)`。**单活动会话**（`start` 时已有会话 → 明确报错，不静默替换）：`start(mode, program, args, cwd, env, language)` → 探测适配器（A2）→ `DapClient.start()` 握手 → `setBreakpoints` → `configurationDone`（有能力才发）→ 记审计 `debug.session(action=launch)`；`attach(port, host, language)` 同款。`stop(reason)` → `disconnect/terminate` → **进程树回收**（复用 `terminal/manager.py` 的 `taskkill /T /F` / 进程组信号）→ 审计 `debug.session(action=stop)`。**空闲不常驻**：会话结束即回收（与 LSP 的「按需启停」同口径，但调试会话**不缓存**，因为一次只有一个） |
| C2 | **处处有上限、处处不假成功**：`max_breakpoints` 到顶后新断点被拒（明确报错）；`variables` 响应可能极大 → **按 `variablesReference` 懒取 + 单次上限**，不做「一次拉全树」；`stackTrace` 深度上限（默认 20 帧） |
| C3 | **断点与 launch 配置落盘**：`<workspace>/.vibe/debug.json`（宿主直写、绝对路径、不走模型写盘通道）保存 —— `launchConfigs[]`（name / language / program / args / cwd / envKeys(仅键名，不存值) / mode）与 `breakpoints[]`（file/line/condition）。**env 只落键名**（值往往是密钥），启动时从进程环境取 |
| C4 | `host/session.py` 门面：`debug_state()` / `debug_adapters()` / `debug_start()` / `debug_attach()` / `debug_stop()` / `debug_set_breakpoints()` / `debug_action()`（`continue`/`next`/`stepIn`/`stepOut`/`pause`）/ `debug_threads()` / `debug_stack()` / `debug_scopes()` / `debug_variables()` / `debug_evaluate()` / `debug_config_get()` / `debug_config_put()`。挂载条件 = `config.debug_enabled`（关着时门面**全部 fail-closed**，抛 `AgentError("调试未启用")` 同款措辞） |
| C5 | `host/server.py` 端点 + `host/protocol.py` 登记：`GET /api/debug/state`、`GET /api/debug/adapters`、`GET /api/debug/config`、`POST /api/debug/config`、`POST /api/debug/start`、`POST /api/debug/attach`、`POST /api/debug/stop`、`POST /api/debug/breakpoints`、`POST /api/debug/action`、`GET /api/debug/threads`、`GET /api/debug/stack`、`GET /api/debug/scopes`、`GET /api/debug/variables`、`POST /api/debug/evaluate`；事件 `debug.state`（`sessionId` `state`（`idle`/`launching`/`running`/`stopped`/`exited`/`terminated`/`error`）`adapter` `reason`（`entry`/`breakpoint`/`step`/`exception`/`pause`/`exit`/`error`）`file` `line` `threadId`）与 `debug.output`（`sessionId` `category`（`stdout`/`stderr`/`console`/`telemetry`）`text`）；**均不含变量值与源码正文**（ADR-006） |
| C6 | **`debug.state` 与 `run.*` 分离**：调试是**用户侧独立通道**（与 `term.*` / `task.state` / `schedule.state` 同款），不混进 `run.*`；执行中（`run.*` 活跃）发起调试 → 明确 409 或拒绝，避免「一边改文件一边被断点停住」的语义混乱 |

**验收**：`test_debug_api.py` —— ① `VIBE_DEBUG=0` 门面全 fail-closed（无会话 / 无端点 / 无 `.vibe/debug.json`）；
② 打开态全链路（start → 断点 → 命中 `stopped` → stack/scopes/variables → step → stop）元数据正确；
③ `debug.state` / `debug.output` **不含正文**；④ 审计只记元数据；⑤ `stop` 后无残留子进程；⑥ `run.*` 活跃时发起调试被拒。

**红线核对**：用户本人动作、不进审批漏斗也不需要（不新增写盘/执行通道）；不向 Agent 暴露工具；审计只记元数据。

---

### D 扩展目录（复用 MCP）

| 子任务 | 内容 |
|---|---|
| D1 | 新增 `agent_core/extensions/__init__.py` + `agent_core/extensions/catalog.py`：`ExtensionCatalog` 读**内置纯声明清单** `agent_core/extensions/catalog.json`（随包分发，**零外发**）：每条 `{id, name, description, publisher, homepage, license, transport(stdio/http), command, args[], languages[], risk_note}`。`list()` → 条目 + **是否已安装 / 是否启用 / 探测结论（`shutil.which` 命中与否）**；`get(id)`；`path` 覆盖（`VIBE_EXTENSIONS_CATALOG`）。**清单条目上限 `extensions_max_entries`**；坏条目**跳过并计数**（同 `scheduler/store.py` 的坏行纪律），不因一条坏条目弄挂整个面板 |
| D2 | `install(id)`：把清单条目**转成 `McpServerConfig`** → **直接调用 `mcp/registry.py` 的既有写通道**（原子写 + **写前校验坏配置拒绝覆盖** + 变更后重载）。**不新造配置文件格式、不新造写盘路径** |
| D3 | 新增 `agent_core/extensions/state.py`：**指纹台账** `extensions_state_path`（默认 `~/.vibe/extensions.json`，宿主持有）—— 每条 `{id, source(installed_from), installed_at, fingerprint}`。`fingerprint` = 对**解析到的命令绝对路径**做 `shutil.which` + 文件 `sha256[:16]`（**只记指纹，不记命令全文之外任何内容**），用于界面回答「装的这个二进制还是原来那个吗」。台账读不到 / 坏了 → **空台账 + 计数**，不影响已装 server 列表 |
| D4 | `remove(id)` / `toggle(id, enabled)`：`remove` = 从 MCP 配置移除该 server（**复用** `mcp/registry.py` 的删除与重载）+ 清台账条目；`toggle` = 逐 server 启停（**不**动全局 `mcpEnabled`）。两动作恒记审计 `extension.change` |
| D5 | 门控 `VIBE_EXTENSIONS`（默认关）：关着时**不加载清单、无端点、无页签**；`VIBE_MCP` 关着而 `VIBE_EXTENSIONS` 开着时 → **目录可看、安装拒绝**并给人话原因（`install` 依赖 MCP 通道，**fail-closed 不静默降级**，同 M10「只开调度不开后台」口径） |

**验收**：`test_extensions.py` —— ① 目录加载 + 坏条目跳过计数；② **安装 → 写前校验**（一份坏清单**不覆盖**有效 MCP 配置）；③ 安装 → 重载生效（该 server 的工具出现在 registry，名字带 `mcp__<server>__`）；④ `toggle` 只影响目标 server；⑤ `remove` 清配置 + 清台账；⑥ 指纹随命令文件变化而变化；⑦ 门控 fail-closed。

**红线核对**：零依赖（纯 JSON 清单 + stdlib sha256）；复用 MCP 信任边界（恒 REVIEW）；不执行第三方代码；不碰治理面。

---

### E UI（调试面板 + 扩展面板）

| 子任务 | 内容 |
|---|---|
| E1 | 「调试」面板：活动栏新增 `data-panel="debug"`（**仅在 `config.debug_enabled` 时出现**）。三区 —— **① 左：launch 配置 + 断点列表**（增删行断点 / 条件断点，`file:line` 可点跳转）；**② 中：调用栈 + 变量树**（暂停时渲染，变量懒展开按 `variablesReference`）；**③ 下：调试控制台输入框**（走 `POST /api/debug/evaluate`）+ 程序输出流（`debug.output`）。顶部动作条：开始 / 附加 / 停止 / 继续 / 单步越过（next）/ 单步进入（stepIn）/ 单步跳出（stepOut）/ 暂停；**不支持的控件按 `capabilities` 置灰**（B3） |
| E2 | 「扩展」面板：活动栏新增 `data-panel="extensions"`（**仅在 `config.extensions_enabled` 时出现**）。两区 —— **① 目录**（内置清单条目：名称 / 描述 / 发布者 / 许可 / 语言 / 探测结论；按钮「安装」/「已安装」）；**② 已装**（列表：开关（`toggle`）/ 移除 / **指纹**（当前指纹 vs 台账指纹，不一致标黄）/ 测试连接（复用 MCP 面板既有能力））。**把 MCP 面板的「测试连接」统一到这一处**，避免两处入口 |
| E3 | 前端纪律（既有约定照旧）：**零构建、零第三方库**；新增面板只加 `data-panel` 按钮 + 容器 + `app.js` 渲染函数 + `styles.css`；不引入内联脚本以外的任何加载器；所有新增文案与现有面板同款中文；**执行中（`run.*` 活跃）禁用「开始调试」**（与 C6 一致） |

**验收**：桌面/浏览器直开 `host/ui` 可见新面板；断点命中时调用栈与变量树如实渲染；`capabilities` 未声明的能力**置灰**而不是点了没反应；扩展面板「指纹不一致」能如实标黄；`VIBE_DEBUG=0` 与 `VIBE_EXTENSIONS=0` 时**两个面板都不出现**。

**红线核对**：前端零依赖；界面只呈现元数据与端点响应；断点/launch 配置编辑走宿主端点（不引入模型写盘）。

---

### F 测试与收口

| 子任务 | 内容 |
|---|---|
| F1 | 新增 `packages/agent-core/tests/test_debug_client.py`：假 DAP 适配器子进程上的**分帧 / 配对 / 超时 / 崩溃 / 关闭无残留 / 含换行正文整帧**（B 阶段验收六条） |
| F2 | 新增 `packages/agent-core/tests/test_debug_manager.py`：探测表（有 / 无 / 覆盖）、单活动会话拒绝并发、断点上限、变量懒取与上限、`stop` 进程树回收、`debug.json` round-trip（env 只落键名）、审计**不含变量值** |
| F3 | 新增 `packages/agent-core/tests/test_debug_api.py`：门控 fail-closed、全链路 CRUD + 动作、事件与审计**只回元数据**、`run.*` 活跃时拒绝、protocol 登记 |
| F4 | 新增 `packages/agent-core/tests/test_extensions.py`：目录加载 / 坏条目计数 / 安装写前校验 / 重载生效 / toggle 隔离 / remove 清台账 / 指纹变化 / 门控 fail-closed |
| F5 | **反向验证**（随后**还原**）：① `DapClient` 改**按行读** → 含换行正文用例变红；② 去掉 `_Pending` 事件配对（请求侧轮询结果）→ 「先事件后响应」用例变红；③ `debug_variables` 把变量值写进审计 → 审计用例命中敏感词变红；④ 扩展 `install` 跳过**写前校验** → 「坏清单不覆盖有效配置」用例变红 |
| F6 | **全量回归 + E2E**：agent-core 全量、服务端全量（`test_chain_compat` 词汇表必须认新事件）、`scripts/e2e_governance.py` 8 档、`scripts/e2e_session.py`、**打包冒烟等效验证**（用法同 M10） |

---

## 3. 里程碑完成定义（DoD）

1. `VIBE_DEBUG=0`、`VIBE_EXTENSIONS=0`（默认）时，工具清单 / 提示词 / 事件流 / 端点表与改造前**逐字节一致**；无新子进程、无新库文件、无新页签。
2. 打开 `VIBE_DEBUG=1`：装好 debugpy 的机器上能「开始调试 → 命中断点 → 看调用栈/变量 → 单步 → 停止」；没装适配器时面板给人话原因并降级。
3. 打开 `VIBE_EXTENSIONS=1`：目录可浏览、可一键安装成 MCP server、可启停/移除、指纹可核对；`VIBE_MCP=0` 时安装 fail-closed。
4. 审计只出现 `debug.session` / `extension.change` 两个新事件名，且**无变量值 / 源码 / 调试输出正文**；词汇表三处同步、`test_chain_compat` 通过。
5. 新增四个测试文件全绿；反向验证四条逐一确认会变红后还原；全量回归与服务端全量通过。
6. `docs/ARCHITECTURE.md` 新增 **ADR-044 / ADR-045**；`packages/agent-core/README.md` 补两节；`.env.example` 九项齐备；[docs/M17-PLAN.md](M17-PLAN.md) 落地记录如实填写。

---

## 4. 建议实施顺序

`A1/A4/A5（契约先行）→ A2/A3 → B1–B4 → C1–C6 → D1–D5 → E1–E3 → F1–F6`

理由：先定 config 与审计词汇，测试才能钉住「默认关逐字节一致」；DAP 客户端是风险最高的一块，先用假适配器把分帧/配对/超时钉死，再往上接 manager 与宿主；扩展目录复用 MCP，放在调试链路稳定之后；UI 与文档最后收口。

---

## 5. 落地记录

（2026-11-16 收口；以下均为本机实测结果。）

### 5.1 交付物

| 阶段 | 落点 |
|---|---|
| A | `config.py` 九字段 + `debug_config_path` / `extensions_state_path`；`debug/{__init__,adapters,model}.py`；审计词汇三同步（`governance/vocabulary.py`、`apps/server/vibe_server/redaction.py`、`apps/server/tests/test_chain_compat.py`）；`.env.example` 九项 |
| B | `debug/client.py`：`Content-Length` 字节分帧、后台读线程 + `_Pending` 配对、`DapRequest` 异步句柄、写锁、`scrub_env()`、`shell=False`、事件归一化、超时 / 崩溃 / 优雅关闭 |
| C | `debug/manager.py`：单活动会话、启动握手（launch 异步帧 + configurationDone）、断点 / 线程 / 栈 / 作用域 / 变量 / 求值 / 单步、上限、`debug.json` 原子写（env 只落键名）、`kill_tree` 双树回收、`debug.session` 审计；`host/session.py` 门面 + `host/server.py` 14 个端点 + `debug.state` / `debug.output` 事件 |
| D | `extensions/catalog.json`（4 条内置）+ `catalog.py` / `state.py` / `manager.py`：指纹台账、复用 `mcp/registry` 原子写与重载、写前校验整份拒绝、同名拒绝覆盖、停用保留指纹、MCP 关闭 fail-closed、`extension.change` 审计；`host/session.py` 门面 + 4 个端点 |
| E | `host/ui/index.html` 两个活动栏按钮 + 两个面板（默认 `hidden`）；`app.js` 状态 / 门控 / 事件 / 调试与扩展全部交互；`styles.css` `.dbg-*` / `.ext-*` |
| F | `tests/test_debug_client.py`（8）、`test_debug_manager.py`（13）、`test_debug_api.py`（6）、`test_extensions.py`（14）；ADR-044 / ADR-045；README 两节 + 测试表四行 |

### 5.2 验证证据

- **新增测试**：四个文件合计 **41 项全通过**。
- **反向验证**（逐条改坏 → 确认变红 → 立即还原）：
  1. `_read_exactly` 改成按行读 → `test_multiline_frame_is_read_as_whole` 变红（连 initialize 帧都读不出）；
  2. `_dispatch` 不再入事件队列 → `test_event_before_response_does_not_deadlock` 变红；
  3. `variables()` 把变量值塞进审计 → `test_audit_contains_metadata_only` 变红（命中 `SECRET`）；
  4. `_load_existing` 跳过「原始条目数 vs 解析数」比对 → `test_install_refuses_when_config_has_bad_entry` 变红。
- **全量回归**：
  - `packages/agent-core`：`Ran 1678 tests`，`OK (skipped=3)`；
  - `apps/server`：`Ran 459 tests`，`OK (skipped=25)`；
  - `apps/desktop`：`16 passed`（Node `--test`）。
- **默认关逐字节一致**：`test_debug_and_extensions_fail_closed_by_default` 断言门面报 `VIBE_DEBUG` / `VIBE_EXTENSIONS`，且工作区不产生 `debug.json` / `extensions.json`；`protocol` / 端点登记由 `test_protocol_registers_events_and_endpoints` 覆盖。
- **审计不出正文**：`debug.session` 只含 `session_id / adapter / action / reason / ms`；`extension.change` 只含 `id / action / origin / fingerprint / enabled`；测试断言审计中无 `SECRET`、程序路径、调试输出、命令与参数。
- **UI**：`node --check app.js` 通过；门控读取 `describe().config.debugEnabled / extensionsEnabled`；修复了提示信息覆盖状态徽章（改用独立 `#dbg-note`）与错误信息字段回退（`message → notice/reason`）。

### 5.3 与方案的偏差（如实记录）

- 扩展「安装后工具出现在 registry」的验收，测试改为断言**配置已原子落盘 + 重载回调被调用且能读回新 server**；真实 MCP 工具发现链路由既有 MCP 测试覆盖，避免在本轮重复造一个假 MCP server。
- `apps/server` 与 `apps/desktop` 的通过数按本机全量实测记录（基线里写的「releases 专项 15」只是其中一个子集）。

