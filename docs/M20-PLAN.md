# M20 里程碑：诊断与自愈 —— 脱敏诊断包 / 启动自检 / 关键链路耗时采样

| 项 | 内容 |
|---|---|
| 版本 | v1.0（2026-11-16） |
| 前置 | M0–M19 已交付。开工基线（M19 收尾实测）：`packages/agent-core` **1726 passed / 3 skipped**；`apps/server` **434 passed / 25 skipped**；`apps/desktop` **16 passed** |
| 定位 | 把「出问题只能看 stderr」补成**可自证的一层**：一条命令拉出脱敏诊断包、点一下跑九项启动自检、按需执行五个白名单修复动作，并给关键链路留内存级耗时采样 |
| 上游文档 | `docs/ARCHITECTURE.md`（ADR-003 零依赖 / ADR-006 审计只记元数据 / ADR-011 用户本人动作不进审批漏斗 / ADR-014 只连本机）、`docs/M19-PLAN.md`（本文档模板） |
| 编号说明 | ADR 已到 **ADR-048** → 本里程碑新增 **ADR-049（诊断包只读、只进内存；自愈只调既有安全动作）** |
| 规模估算 | 不写工期；按 A→F 顺序交付，每阶段独立可回归、可验收 |
| 已定档的范围决策 | ① 诊断包**只在服务端装配 JSON**，由浏览器 Blob 下载，**不新增任何服务端写盘路径**；② 耗时采样只进**内存环形缓冲**，`VIBE_TIMING=0` 时零副作用；③ 自愈**只调既有安全动作**（清 LSP 失败标记 / MCP reload / 索引 watcher 重启 / 审计链复验 / 会话库自愈标记），不重启进程、不执行外部命令；④ 新增三条审计事件 `diagnostics.export` / `diagnostics.selfcheck` / `diagnostics.repair`，只记计数与耗时 |

---

## 0. 调研结论：已有可复用面、M20 补什么

### 0.1 已落地可复用（**本轮一律复用、不改语义**）

| 能力 | 位置 | 本轮怎么用 |
|---|---|---|
| 审计链写入与复验 | `agent_core/audit.py` `record()` / `verify_chain()` | 诊断包附带链头校验结果与最近 N 条元数据；`audit.reverify` 直接调用 |
| 会话自描述 | `host/session.py` `describe()` | 概览复用 `sessionId / workspace / model / baseUrl / state / auditPath`，只做脱敏 |
| 子系统状态聚合 | `index_status` / `lsp_status` / `mcp_status` / `update_view` | 诊断包的 `subsystems` 段直接取这四份只读快照 |
| 模型探测 | `llm/openai_compat.py` `probe_endpoint` | 自检的 `model` 项惰性导入并调用，不在进程启动时探网 |
| 索引 watch 生命周期 | `index/watch.py` `status()` / `start()` / `stop()` | 新增 `restart()`（原地复用已解钉索引），供 `index.restart` 修复动作 |
| MCP 重载 | `host/session.py` `mcp_reload()` | `mcp.reload` 直接复用，不新写连接逻辑 |
| LSP 可用性状态 | `lsp/manager.py` `reset_availability()` / `status()` | `lsp.reset` 清失败标记后重取状态 |
| 会话库恢复标记 | `host/session.py` `store.recovered` | `store.reopen` 如实回报是否触发过自愈打开 |
| 零构建 UI 注册范式 | `host/ui` `data-panel` / `PANEL_TITLES` / `switchPanel` | 新增「诊断」面板，沿用同一门控与渲染函数风格 |

### 0.2 本轮真正的缺口（**均有代码证据**）

| # | 缺口 | 证据 |
|---|---|---|
| 1 | **没有任何诊断端点** | `host/server.py` 路由表无 `diagnostics` 前缀；`host/protocol.py` 无对应文档 |
| 2 | **没有磁盘日志可打包** | 宿主只在 verbose 时写 stderr；桌面壳仅 8KB 内存缓冲，退出才可见 —— 排障拿不到「刚才发生了什么」 |
| 3 | **没有关键链路耗时** | `agent_core` 全目录无 p50/p95 采样；模型 / 工具 / HTTP / LSP / 测试循环均无耗时留存 |
| 4 | **没有启动自检** | 模型 / 工作区 / 状态目录 / 审计 / 会话库 / Git / LSP / 索引 / MCP 九项只能靠人逐条试 |
| 5 | **没有可安全执行的一键修复** | 索引线程意外退出后只能重启宿主；LSP 失败标记、MCP 配置变更同样要求重启 |
| 6 | **无相关配置** | `config.py` 无诊断 / 采样字段 |
| 7 | **UI 无诊断入口** | `index.html` 活动栏无 `data-panel="diagnostics"` |

### 0.3 既有范式（**不新造轮子**）

- **不可用就如实降级**：`{enabled:false, available:false, reason}`，不是 500。
- **只读动作不写审计，导出/自检/修复写三条计数事件**：`diagnostics.export / selfcheck / repair`。
- **脱敏在出口统一做**：日志环 `snapshot()` 逐行 `scrub_text`，诊断包条目过 `scrub_obj`，配置过白名单 `safe_config`。
- **零依赖、零构建**：前端纯 DOM；`node --check app.js` 必须通过。
- **用户本人动作**：四个端点全部由界面按钮触发，Agent 无工具、不进审批漏斗（ADR-011）。
- **本地闭环**：只读本机状态，不外发、不连远端（ADR-014）。

---

## 1. 范围

| 阶段 | 内容 | 风险 | 状态 |
|---|---|---|---|
| **A** | 契约：config 五字段 + `.env.example`；三条审计事件的治理面登记 | 低 | ✅ |
| **B** | 采集底座：`TimingRecorder` / `LogRing` / 脱敏工具 + 五处插桩 | 低 | ✅ |
| **C** | 宿主装配：四个诊断端点 + 概览/导出/自检 + 协议文档 | 中 | ✅ |
| **D** | 自愈：五个白名单修复动作 + 索引 watcher `restart()` | 中 | ✅ |
| **E** | UI：侧栏「诊断」面板（概览/自检/导出/修复/耗时/日志） | 中 | ✅ |
| **F** | 测试与收口：29 个新用例 + 全量回归 + ADR-049 + README + §5 实测 | 中 | ✅ |

### 1.1 已定档的边界

1. **零新增依赖**：采样、日志环、脱敏全部自写 stdlib（ADR-003）。
2. **诊断包不落盘**：服务端只回 JSON；下载由浏览器 Blob 完成，服务端不新增写盘路径。
3. **不新增外发通道**：诊断包不自动上传、不发事件、不写审计正文（ADR-006）。
4. **采样仅内存**：环形窗口默认 200，`VIBE_TIMING=0` 时 `record()` 只做一次布尔判断。
5. **自愈只调既有安全动作**：五个动作独立 try/except，**不重启进程、不执行外部命令、不删文件**。
6. **审计新增恰好三条**：`diagnostics.export`（sections/chars/audit_entries/log_lines）、`diagnostics.selfcheck`（checks/passed/warned/failed/ms）、`diagnostics.repair`（actions/ok/failed/ms），全部为整数计数。
7. **默认开但零后台动作**：`VIBE_DIAGNOSTICS=1` 只注册端点与面板；所有采集只随既有链路发生，无轮询、无定时任务。
8. **关闭即逐字节一致**：`VIBE_DIAGNOSTICS=0` 时概览回 `enabled:false`，三个动作端点回 400，面板入口隐藏。
9. **上限全部可配且夹紧**：审计条数 1..2000、日志字符 0..200000、采样窗口 10..2000。
10. **前端纪律**：新面板只加 `data-panel` 内部 DOM + `app.js` 渲染函数 + `styles.css`；文案中文；`node --check app.js` 必须通过。

### 明确不做（本轮）

- ❌ **磁盘日志 / 日志轮转** —— 只做内存环，不新增日志文件
- ❌ **诊断包自动上传 / 定时上报** —— 只在用户点击时生成并下载
- ❌ **进程级重启 / 崩溃转储 / 远程诊断** —— 自愈只做本地白名单动作
- ❌ **分布式追踪 / Prometheus 指标导出** —— 只做本机环形采样
- ❌ **Agent 工具** —— 诊断与自愈只服务用户本人界面（ADR-011）
- ❌ **新增网络监听或远端端口** —— 仍只连本机（ADR-014）

---

## 2. 任务分解

> 通用约束（全程适用）：核心链路**零强制依赖**；`Config` 是 frozen dataclass，改字段用 `replace()`；
> 审计调用点写事件名字面量；**不配置时行为与改造前一致**；诊断正文只走端点响应，不进审计。

### A 契约（config + 环境变量 + 治理登记）

| 子任务 | 内容 |
|---|---|
| A1 | `config.py`：新增五字段 —— `diagnostics_enabled: bool = True`（`VIBE_DIAGNOSTICS`）、`diagnostics_audit_entries: int = 200`（`VIBE_DIAG_AUDIT_MAX`，夹紧 1..2000）、`diagnostics_log_chars: int = 32_000`（`VIBE_DIAG_LOG_CHARS`，0..200000）、`timing_enabled: bool = True`（`VIBE_TIMING`）、`timing_sample_limit: int = 200`（`VIBE_TIMING_SAMPLES`，10..2000）。`load()` 全部接线并夹紧 |
| A2 | `packages/agent-core/.env.example`：在 `VIBE_LSP_ACTIONS_MAX` 后新增「诊断与自愈（M20）」小节，写清默认值、范围与「用户点击才执行」 |
| A3 | 三条审计事件先定档并**与调用点同批登记**：`governance/vocabulary.py` 三条 Rule、`apps/server/vibe_server/redaction.py` 三条策略、`apps/server/tests/test_chain_compat.py` 三条期望样例 |
| A4 | ADR-049 草案要点（正式条目在 F 阶段补全）：只读诊断包 + 仅内存采样 + 白名单自愈 |

**验收**：默认值与越界夹紧生效；治理面三处测试全绿；`VIBE_DIAGNOSTICS=0` 时端点降级。

**红线核对**：新增依赖为零；新增写盘路径为零；新增审计事件恰好三条且只存计数。

---

### B 采集底座

| 子任务 | 内容 |
|---|---|
| B1 | 新建 `agent_core/diagnostics.py`：`percentile()`（最近秩，空样本回 0）、`TimingRecorder`（按名字分桶的环形 `deque`，`snapshot()` 出 `count/p50/p95/max/last`，`configure()` 支持运行时改窗口）、`_Span`（`with TIMING.measure("name")`） |
| B2 | `LogRing`：固定行数（2000）环形缓冲；`snapshot(chars)` 按字符预算从**最新**往回取、返回恢复正序，超限回 `truncated/dropped`；**出口逐行 `scrub_text`** |
| B3 | 脱敏工具：`scrub_text`（bearer / `sk-` / api_key·token·password·secret / x-api-key / authorization / cookie / 家目录）、`scrub_obj`、`safe_url`（去 userinfo 与 query/fragment）、`safe_path`（家目录替换为 `~`）、`safe_config`（26 个字段白名单）、`app_info`（version/pid/python/platform/cwd）、`configure_timing(config)` |
| B4 | 插桩五处：模型请求（`_open_stream` / `_request` 包 `measure("model")`）、LSP 查询（`_query` 包 `measure("lsp")`）、测试闭环（`_run_test_loop` 包 `measure("test_loop")`）、工具执行（`TIMING.record("tool", ms)`）、HTTP 分发（`_dispatch` 的 `finally` 记 `http`） |
| B5 | 宿主日志写入点：`server.py` 的 500 分支写 `LOGS.add("error", "http", ...)`；`main()` 启动成功写一条 `host` 信息 |

**验收**：关闭时 `record()` 不分配、`snapshot()` 为空；环形窗口与字符预算的截断口径有测试。

**红线核对**：零 I/O；不写事件；日志正文不出进程。

---

### C 宿主装配（概览 / 导出 / 自检）

| 子任务 | 内容 |
|---|---|
| C1 | `Session.describe()` 的 `config` 段补 `diagnosticsEnabled` / `timingEnabled`，供前端做入口门控 |
| C2 | `_diagnostic_audit(limit)`：`verify_chain` + 全链 `count/byEvent/lastTs` + 最近 N 条 entries（`limit=0` 不收 entries，避免误读全量）；路径与说明过脱敏 |
| C3 | `_diagnostic_subsystems()`：聚合 `index_status / lsp_status / mcp_status / update_view` + terminal/debug/extensions/scheduler/tasks/memory 开关 |
| C4 | `diagnostics_overview()`：关闭时回 `{enabled:false, available:false, reason}`；否则回 `enabled/generatedAt/app/health/session/config/subsystems/audit/timing/logs` |
| C5 | `diagnostics_bundle()`：概览 + 最近 N 条审计（`scrub_obj`）+ 日志；`json.dumps` 计算字节数；写 `diagnostics.export`（只记计数）；回 `{ok, format, filename, bytes, bundle}` |
| C6 | `diagnostics_selfcheck()`：九项检查（model/workspace/state_dir/audit/session_db/git/lsp/index/mcp），状态 `pass|warn|fail|skip`；模型探测惰性导入；写 `diagnostics.selfcheck`；回 `{ok, ms, checks, passed, warned, failed, skipped}` |
| C7 | `server.py` 新增四条路由（GET 概览；POST export/selfcheck/repair 走 `_handle_diagnostic_action`，`ValueError` → 400）；`host/protocol.py` 补端点文档 |

**验收**：关闭时 GET 如实降级、POST 回 400；导出包白名单内不含密钥；自检九项状态合法。

**红线核对**：导出不落盘；不新增外发；审计只有计数。

---

### D 自愈（五个白名单动作）

| 子任务 | 内容 |
|---|---|
| D1 | `index/watch.py` 新增 `restart() -> bool`：线程活着回 False；索引已解钉则置 `_thread=None` 交 `start()` 重建；否则清 `_stop` 原地起新线程（复用已建索引，不重新全量扫描） |
| D2 | `Session.diagnostics_repair()`：五个动作依次独立 try/except —— `lsp.reset`（`reset_availability()` + `status(cfg)`）、`mcp.reload`（`mcp_reload()`）、`index.restart`（`watcher.status()/restart()`）、`audit.reverify`（`verify_chain`）、`store.reopen`（`self.store.recovered`） |
| D3 | 写 `diagnostics.repair`（`actions/ok/failed/ms` 全为整数），回 `{ok, ms, actions:[{id, ok, detail}], passed, failed}` |

**验收**：五个动作 id 与顺序稳定；`lsp_mode=off` 时动作如实降级而非报错；审计无任何路径或正文。

**红线核对**：不重启进程、不执行外部命令、不删文件；只调既有安全动作。

---

### E UI（侧栏「诊断」面板）

| 子任务 | 内容 |
|---|---|
| E1 | 活动栏新增 `data-panel="diagnostics"`（初始 `hidden`）；`section.sb-body[data-body="diagnostics"]` 含概览、四个按钮、检查区、修复区、耗时区、日志区；`PANEL_TITLES` / `switchPanel` 注册 `refreshDiagnostics()` |
| E2 | **门控**：`applySession` 仅在 `info.config.diagnosticsEnabled === true` 时显示入口，否则退回 explorer |
| E3 | **概览**：应用/会话/配置/子系统分段渲染；子系统以内联小卡片显示 |
| E4 | **自检**：`POST /api/diagnostics/selfcheck` → 按 `pass/warn/fail/skip` 着色渲染九行，顶部合计 |
| E5 | **导出**：`POST /api/diagnostics/export` → `Blob` + `<a download>`，文件名取服务端 `filename` |
| E6 | **修复**：`POST /api/diagnostics/repair` → 逐动作渲染 `ok/失败`；执行后自动刷新概览 |
| E7 | **耗时 / 日志**：`#diag-timing` 渲染 `span` 的 count/p50/p95/max/last；`#diag-logs` 渲染日志行；超限提示 `truncated/dropped` |

**验收**：`node --check app.js` 通过；关闭时面板不可见；四个按钮都有成功与失败路径。

**红线核对**：零依赖、零构建；不新增请求域名；不做自动轮询。

---

### F 测试与收口

| 子任务 | 内容 |
|---|---|
| F1 | 新建 `packages/agent-core/tests/test_diagnostics.py`：`TimingTests`（7）/ `LogRingTests`（4）/ `ScrubTests`（5）/ `ConfigWiringTests`（3）/ `SessionDiagnosticsTests`（5）/ `HttpDiagnosticsTests`（5），共 29 个用例 |
| F2 | 会话/HTTP 覆盖：概览脱敏、关闭降级、导出计数审计、自检九项与 stub 探测、修复白名单顺序、四条端点正反向 |
| F3 | 检查既有端点清单断言：本仓库无全局端点清单测试，只有各面板自己的 `protocol` 检查 —— 无需新增断言 |
| F4 | 全量回归：三个包按既有命令跑，记录实测计数 |
| F5 | 文档：`docs/ARCHITECTURE.md` 补 ADR-049；`README.md` 补诊断面板与三条环境变量；本文档 §5 填实测记录 |

**验收**：新增测试全绿、全量回归无回退；ADR 与 README 与实现一致。

---

## 3. DoD（完成定义）

1. A–F 六阶段全部落地，每阶段验收项有测试或命令证据。
2. `VIBE_DIAGNOSTICS=0` 时：概览回 `enabled:false`、三个动作端点回 400、面板入口隐藏，不产生任何诊断审计。
3. 诊断包不落盘、不自动外发；`safe_config` 白名单外字段（尤其 `api_key`）不出现在响应与导出包。
4. 日志环与诊断包出口统一脱敏：bearer / `sk-` / token / URL userinfo / 家目录均有断言。
5. 自愈只执行五个白名单动作，且每个动作独立失败隔离；不重启进程、不执行外部命令。
6. 三条审计事件只记整数计数，字段集合与治理词表、脱敏策略、链兼容期望完全一致。
7. 采样关闭时零副作用；窗口与字符预算上限可配且夹紧。
8. `node --check app.js` 通过。
9. 文档同步：ADR-049、README、§5 实测记录。

---

## 4. 执行顺序与命令

| 顺序 | 阶段 | 回归命令 |
|---|---|---|
| 1 | A 契约 | `python -m pytest -q tests/test_config.py`（`packages/agent-core`）；`python -m pytest -q tests/test_chain_compat.py`（`apps/server`） |
| 2 | B 采集底座 | `python -m pytest -q tests/test_diagnostics.py` |
| 3 | C 宿主装配 | `python -m pytest -q tests/test_diagnostics.py tests/test_host*.py` |
| 4 | D 自愈 | `python -m pytest -q tests/test_diagnostics.py tests/test_host*.py` |
| 5 | E UI | `node --check agent_core/host/ui/app.js` |
| 6 | F 收口 | `python -m pytest -q`（`packages/agent-core`、`apps/server`）；`node --test tests/*.test.js`（`apps/desktop`） |

---

## 5. 落地记录（实测）

### 5.1 分阶段验证

| 阶段 | 实测 |
|---|---|
| A 契约 | `ConfigWiringTests` 覆盖默认值（200 / 32000 / 200）与越界夹紧（99999→2000、-5→0、1→10）；`VIBE_DIAGNOSTICS=0` / `VIBE_TIMING=0` 可关；三条审计事件随 A 阶段同批登记，`test_chain_compat.py` 25 passed / 430 subtests |
| B 采集底座 | `TimingTests` 7 项（空样本、单样本、最近秩、环形窗口、关闭零记录、`measure` 计一次、运行时缩窗）；`LogRingTests` 4 项（丢最旧、字符预算取最新、0 预算、出口脱敏）；`ScrubTests` 5 项（密钥形态、URL userinfo/query、本机地址保留、家目录、配置白名单） |
| C 宿主装配 | `SessionDiagnosticsTests` 5 项：概览形状与 `api_key` 不外泄、关闭降级、导出只记计数、自检九项与 stub 探测、审计字段集合精确匹配 |
| D 自愈 | 修复动作 id 与顺序锁定为 `lsp.reset / mcp.reload / index.restart / audit.reverify / store.reopen`，`lsp_mode=off` 下全部 `ok=true`（如实降级而非报错）；`index/watch.py` 新增 `restart()` |
| E UI | `node --check agent_core/host/ui/app.js` 通过；面板按 `diagnosticsEnabled` 门控；导出走 Blob 下载；**浏览器实机验证**：诊断入口可见、概览/9 项自检/导出/一键修复四块均正常，操作过程无新增 JS 异常 |
| F 收口 | `tests/test_diagnostics.py` **29 passed**；六类用例覆盖采样、日志、脱敏、配置、会话、HTTP |

### 5.2 关停与安全验证

| 口径 | 对应用例 | 结果 |
|---|---|---|
| 概览关闭时如实降级（回 `VIBE_DIAGNOSTICS` 原因） | `test_overview_disabled` | 通过 |
| 关闭时 GET 降级、POST 导出回 400 | `test_disabled_get_and_post` | 通过 |
| 采样关闭时不记录任何样本 | `test_disabled_records_nothing` | 通过 |
| 导出审计只含 `sections/chars/audit_entries/log_lines` | `test_bundle_records_counts_only` | 通过 |
| 自检审计只含 `checks/passed/warned/failed/ms` | `test_selfcheck_with_stub_probe` | 通过 |
| 修复审计只含 `actions/ok/failed/ms` | `test_repair_is_whitelisted` | 通过 |
| 配置白名单不泄露 `api_key` | `test_safe_config_never_exposes_api_key` | 通过 |
| 日志环出口擦除密钥 | `test_snapshot_scrubs_secrets` | 通过 |

### 5.3 全量回归（2026-11-16）

| 套件 | 结果 |
|---|---|
| `packages/agent-core` `python -m pytest tests -q` | **1755 passed / 3 skipped / 196 subtests** |
| `apps/server` `python -m pytest tests -q` | **434 passed / 25 skipped / 688 subtests** |
| `apps/desktop` `node --test tests/*.test.js` | **16 passed / 0 failed** |

> 与 M19 基线相比：agent-core `+29`（本轮新增用例）；server 用例数不变，子测试 `+15`（三条新审计事件的字段校验）；desktop 不变。

### 5.4 与计划的偏差

1. **链兼容扫描器收窄**：`test_chain_compat.py` 原先认任意 `.record("字面量")`，M20 的 `TIMING.record("http"/"tool")` 会被误判成「未分类事件」。改为只认接收者以 `audit` 结尾的调用点（`_is_audit_receiver`），保留原有反查能力。
2. **会话层测试用 `close()` 而非 `shutdown()`**：`Session` 的既有资源回收方法名是 `close()`，测试按实际接口调用；`HostServer` 仍用 `shutdown()`。
3. **审计条目字段平铺**：`AuditLog.record()` 把 payload 直接平铺进条目，测试用「去掉链自身七个字段」的方式断言 payload，避免对内部结构做错误假设。
4. **日志行长度影响字符预算用例**：日志行自带时间戳与来源前缀（约 32 字符），字符预算用例按真实行宽取值（70 字符恰好容纳两行），不按裸正文长度估算。
5. **浏览器实机发现并修复一处重名**：M20 新写的 `refreshDiagnostics()` 与既有 LSP 诊断刷新同名，在 `type="module"` 下构成重复声明，导致整个 `app.js` 解析失败、面板入口保持隐藏。已改名为 `refreshDiagnosticsPanel()`；同时用 `.mjs` 复本跑 `node --check` 作为模块语法检查 —— 脚本模式的 `node --check` **发现不了**这类重复声明。修复后浏览器实测：入口可见、概览/自检/导出/修复均正常。
6. **自检中的审计链失败是环境真实状态**：仓库工作区 `.vibe/audit.jsonl` 在 2026-10-21 存在两个会话并发追加造成的断链（第 285 条 prev 不匹配），与 M20 无关；自检如实报 `fail` 正是预期行为。
