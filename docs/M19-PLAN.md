# M19 里程碑：代码智能增强 —— 跨文件引用 / 大纲 / 调用图 / 影响分析 / 安全重构

| 项 | 内容 |
|---|---|
| 版本 | v1.0（2026-11-16） |
| 前置 | M0–M18 已交付。开工基线（M18 收尾实测）：`packages/agent-core` **1692 passed / 3 skipped**；`apps/server` **434 passed / 25 skipped**；`apps/desktop` **16 passed** |
| 定位 | 把既有 LSP 从「诊断 + 跳转定义 + 重命名」推进到**可做代码决策**：跨文件引用、文件大纲、调用关系、影响分析，以及**只接受文本编辑**的安全代码操作 |
| 上游文档 | `docs/ARCHITECTURE.md`（ADR-003 零依赖 / ADR-006 审计只记元数据 / ADR-011 用户本人动作 / ADR-014 只连本机 / ADR-030 代码引用纪律）、`docs/M5-PLAN.md`（LSP 底座）、`docs/M18-PLAN.md`（本文档模板） |
| 编号说明 | ADR 已到 **ADR-047** → 本里程碑新增 **ADR-048（代码智能的只读查询与安全重构边界）** |
| 规模估算 | 不写工期；按 A→F 顺序交付，每阶段独立可回归、可验收 |
| 已定档的范围决策 | ① 查询面全部**只读**、不落盘；② 唯一新落盘路径是「代码操作应用」，复用重命名的 token + 事务 + 检查点范式；③ **只接受带 `edit` 的代码操作，绝不执行服务端 `command`**；④ 新增两个审计事件 `lsp.action.preview` / `lsp.action.apply`，不复用 rename 事件（strategy 与风险面不同） |

---

## 0. 调研结论：LSP 已有什么、M19 补什么

### 0.1 已落地可复用（**本轮一律复用、不改语义**）

| 能力 | 位置 | 本轮怎么用 |
|---|---|---|
| `Content-Length` 分帧 + 请求配对 + 超时 | `agent_core/lsp/client.py` | 新请求全部走既有 `request()`，不新写通道 |
| 按 `(工作区, 语言)` 复用实例、空闲回收、崩一次重启 | `agent_core/lsp/manager.py` `_query` / `_acquire` / `_reap` | references / symbols / calls / actions 全部复用 `_query`，共享同一进程 |
| 位置归一化（`Location` / `LocationLink`） | `manager.py` `_as_list` / `_location_of` | 引用结果直接复用；新增 `_location_api()` 收口行号口径 |
| 工作区相对化与越界标记 | `manager.py` `_definition`（`rel` / `outside`） | 引用、调用图、影响分析同款 |
| 会话读/写校验 | `host/session.py` `paths.check_read` / `check_write` | 查询走读校验，代码操作预览/应用走写校验 |
| 重命名 token + 整批校验 + 事务 + 审计 | `session.py` `lsp_rename_preview` / `lsp_rename_apply` | 代码操作的预览/应用**照抄这套结构**，只换事件名与 strategy |
| 编辑器内嵌 UI | `host/ui/app.js` `lspSupported` / `setLspChip` / F12 / F2 | 新增侧栏「语言」面板与命令，沿用同一门控与零构建纪律 |
| 假语言服务器测试夹具 | `tests/test_lsp.py` `FAKE_SERVER` + `LspTestCase` | 扩展新方法，测试不依赖本机是否装了 pyright |

### 0.2 本轮真正的缺口（**均有代码证据**）

| # | 缺口 | 证据 |
|---|---|---|
| 1 | **没有跨文件引用**：只能跳转到定义，不能列出「谁用了这个符号」 | `agent_core/lsp` 全目录 grep `references` 零命中；`manager.py` 只有 `diagnostics/definition/rename` 三个查询 |
| 2 | **声明了 `documentSymbol` 能力却从未实现**：客户端向服务器承诺支持，但没有任何请求 | [client.py](file:///e:/VibeCoding/packages/agent-core/agent_core/lsp/client.py#L134-L144) 声明 `documentSymbol.hierarchicalDocumentSymbolSupport`；`manager.py` 无对应方法 |
| 3 | **没有调用图 / 调用层次** | `agent_core` 全目录 grep `callHierarchy` / `incomingCalls` / `outgoingCalls` 零命中 |
| 4 | **没有影响分析**：引用结果没有按文件聚合，也没有「会波及谁」的汇总 | 无任何实现；`_definition` 只回位置列表 |
| 5 | **没有代码操作（quick fix / 安全重构）** | `agent_core` 全目录 grep `codeAction` 零命中 |
| 6 | **无相关上限配置**：只有 `lsp_mode` / `lsp_idle_seconds` | [config.py](file:///e:/VibeCoding/packages/agent-core/agent_core/config.py#L247-L252) 仅两项 LSP 字段 |
| 7 | **UI 只有「状态片 + 行号着色 + F12/F2」**，无引用/大纲/调用/修复入口 | [index.html](file:///e:/VibeCoding/packages/agent-core/agent_core/host/ui/index.html#L502) 仅一个 `#ed-lsp` 状态片；`app.js` 仅有 `gotoDefinition` / `openRenameBar` |

### 0.3 既有范式（**不新造轮子**）

- **不可用就如实降级**：`{available:false, reason}`，不是 500（`lsp_status` / `lsp_diagnostics` 已确立）。
- **只读取数、写盘另算**：查询端点只回数据；落盘必须 `token` + 整批校验 + `EditTransaction` + 检查点。
- **行号口径**：对前端 1 基，对 LSP 0 基；`char` 是 0 基 UTF-16 列（`lsp_definition` 已注释）。
- **工作区外不参与写**：`outside` 标出来，落盘一律跳过（`_rename_target`）。
- **零依赖、零构建**：前端纯 DOM；`node --check app.js` 必须通过。
- **审计只记元数据**：名称只记指纹与长度，正文/代码/结果一个字符都不进审计（ADR-006）。
- **本地 stdio**：`shell=False` + `scrub_env()`，不做远端服务器模式（ADR-014）。

---

## 1. 范围

| 阶段 | 内容 | 风险 | 状态 |
|---|---|---|---|
| **A** | 契约：config 四字段 + `.env.example`；ADR-048 决策；新增两个审计事件的治理面登记 | 低 | ✅ |
| **B** | 客户端：`references` / `documentSymbol` / 调用层次三请求 / `codeAction` 六个薄方法 + 能力声明 | 低 | ✅ |
| **C** | 编排：引用归一化与上限、文件大纲、调用图 BFS、影响分析聚合 | 中 | ✅ |
| **D** | 安全重构：代码操作列表（只读）+ 预览 token + 应用（仅 `edit`，绝不执行 `command`） | 高 | ✅ |
| **E** | UI：侧栏「语言」面板（大纲/引用/调用/影响/快捷修复）+ 命令与快捷键 | 中 | ✅ |
| **F** | 测试与收口：假服务器扩展 + 反向验证 + 全量回归 + ADR-048 + README + §5 实测 | 中 | ✅ |

### 1.1 已定档的边界

1. **零新增依赖**：仍是自写 stdio JSON-RPC；前端零第三方库、零构建（ADR-003）。
2. **查询只读**：references / symbols / calls / impact / actions-list 都不落盘、不写事件、不改工具清单。
3. **唯一新写路径**：`lsp_action_apply`。与 `rename` 同范式 —— 运行中 409、落盘前收检查点、整批校验后再 `EditTransaction` 提交、逐文件审计。
4. **绝不执行服务端 `command`**：代码操作只接受带 `edit` 的条目；带 `command` 无 `edit` 的一律标为「不可应用」并给出原因；同时带两者的只应用 `edit`，并在结果里注明「已忽略服务端命令」。
5. **审计新增两个事件**：`lsp.action.preview` / `lsp.action.apply`。只记 `path / line / char / action_digest / action_chars / files / edits / added / removed / strategy`，**不记操作标题原文、不记编辑正文**。不复用 `lsp.rename.*`，避免审计读者把两种写入混为一谈。
6. **默认关逐字节一致**：`lsp_mode=off` 时所有新端点返回 `{available:false, reason}`（代码操作应用返回 400/409 既有错误面），不 spawn、不落盘；工具清单与事件流不变。
7. **不向 Agent 注册新工具**：`build_default_registry` / `build_readonly_registry` 均不新增；本轮只服务用户本人界面（ADR-011）。
8. **处处有上限**：引用 ≤ `lsp_references_max`（默认 500）、大纲 ≤ `lsp_symbols_max`（默认 500）、调用深度 ≤ `lsp_call_depth`（默认 3，上限 5）、代码操作 ≤ `lsp_actions_max`（默认 50）。截断必须回 `truncated: true`，不静默丢数据。
9. **不执行改名之外的语义承诺**：代码操作是否可用由语言服务器决定；我们不猜测、不补丁式重写。
10. **前端纪律**：新面板只加 `data-panel` 内部 DOM + `app.js` 渲染函数 + `styles.css`；所有文案中文；`node --check app.js` 必须通过。

### 明确不做（本轮）

- ❌ **符号补全（completion）** —— 已有 FIM 补全通道，LSP 补全不在本轮
- ❌ **语义高亮（semanticTokens）/ 内联提示（inlayHint）**
- ❌ **类型层次 / 实现跳转 / 全仓符号搜索（workspace/symbol）** —— 大仓性能不可控
- ❌ **执行服务端命令、workspace 级 create/rename 文件操作** —— 只接受纯文本 `edit`
- ❌ **调用图图形化** —— 只做可折叠树与文件聚合
- ❌ **引用结果批量替换** —— 写路径只有重命名与代码操作
- ❌ **新增 Agent 工具 / 新事件流** —— ADR-011 与默认一致纪律
- ❌ **远端语言服务器** —— 仍是本机 stdio（ADR-014）

---

## 2. 任务分解

> 通用约束（全程适用）：核心链路**零强制依赖**；`Config` 是 frozen dataclass，改字段用 `replace()`；
> 审计调用点写事件名字面量；**不配置时行为与改造前一致**；源码正文只走端点响应，不进审计/事件。

### A 契约（config + 环境变量 + 治理登记）

| 子任务 | 内容 |
|---|---|
| A1 | `config.py`：新增四字段 —— `lsp_references_max: int = 500`（`VIBE_LSP_REFS_MAX`，夹紧 1..5000）、`lsp_symbols_max: int = 500`（`VIBE_LSP_SYMBOLS_MAX`，1..5000）、`lsp_call_depth: int = 3`（`VIBE_LSP_CALL_DEPTH`，1..5）、`lsp_actions_max: int = 50`（`VIBE_LSP_ACTIONS_MAX`，1..200）。`load()` 全部接线并夹紧 |
| A2 | `packages/agent-core/.env.example`：在 `VIBE_LSP_IDLE` 后登记四项，写清默认值、范围与「只影响只读查询上限/调用图深度」 |
| A3 | 审计事件名先定档：`lsp.action.preview` / `lsp.action.apply`。**登记动作推迟到 D 阶段**与 `audit.record` 调用点同批落地 —— 治理词表有一条硬约束：不允许「有 Rule 但源码无调用点」的死规则（`apps/server/tests/test_chain_compat.py` 会直接判红） |
| A4 | ADR-048 草案要点先落注释/文档骨架（正式条目在 F 阶段补全）：只读查询 + 仅 `edit` 的写路径 + 两个新事件的理由 |

**验收**：未设新环境变量时四项取默认值且夹紧生效；治理面三处测试全绿；`lsp_mode=off` 时新端点仍不可达。

**红线核对**：新增依赖为零；新增写盘路径只有 `lsp_action_apply`；新增审计事件恰好两个且只存元数据。

---

### B 客户端增强

| 子任务 | 内容 |
|---|---|
| B1 | `LspClient.start()` 能力声明补齐：`textDocument.references`、`documentSymbol.hierarchicalDocumentSymbolSupport: true`、`callHierarchy`、`codeAction.codeActionLiteralSupport`（`quickfix` / `refactor` / `source`）。其余 initialize 参数不动 |
| B2 | 新增六个薄方法（全部只调既有 `request()`，不新写收发）：`references(uri, position, include_declaration)`、`document_symbols(uri)`、`prepare_call_hierarchy(uri, position)`、`incoming_calls(item)`、`outgoing_calls(item)`、`code_actions(uri, range, context)` |
| B3 | 每个方法统一超时 `self.timeout`，返回值原样透传（`dict` / `list` / `None`），**本层不做归一化、不落盘** |

**验收**：假服务器日志能读到六种请求；请求与响应严格配对；未声明能力的服务器由上层给出人话错误而非客户端假装成功。

**红线核对**：零依赖；只连本机 stdio；客户端不产生任何文件。

---

### C 编排增强（引用 / 大纲 / 调用图 / 影响分析）

| 子任务 | 内容 |
|---|---|
| C1 | **引用**：`LspManager.references(config, abs_path, rel, line, char, include_declaration=False)` → 复用 `_location_of` 归一化，按 `(line, char)` 排序，总数按 `lsp_references_max` 截断并回 `truncated`；同时回 `files`（按路径聚合计数） |
| C2 | **大纲**：`symbols(config, abs_path, rel)` → 请求 `textDocument/documentSymbol`，**同时兼容** `DocumentSymbol`（带 `children` 的层级）与 `SymbolInformation`（扁平）；统一拍平成 `{name, detail, kind, kindLabel, line, char, endLine, endChar, container, depth}`；按 `lsp_symbols_max` 截断 |
| C3 | **调用图**：`call_hierarchy(config, abs_path, rel, line, char, direction, depth)` → 先 `prepareCallHierarchy` 取根，再按方向做 BFS（`incomingCalls` / `outgoingCalls`）；节点 id 用 `uri#line:char` 去重；深度 ≤ `lsp_call_depth`；节点总数 ≤ `lsp_references_max`，超限回 `truncated` |
| C4 | **影响分析**：`impact(config, abs_path, rel, line, char, depth)` → 复用 C1 与 C3 的结果，按文件聚合 `{references, callers}`，回 `totals`；工作区外文件单独计数但不参与调用者聚合 |
| C5 | **符号种类表**：`SymbolKind` 1..26 → 中文标签（函数/方法/类/接口/模块/变量/常量/字段/构造/枚举/…），未知种类回「符号」；供 C2 与 UI 共用 |

**验收**：层级与扁平两种符号都能拍平；引用超限有 `truncated`；调用图去重且深度可配；影响分析的文件聚合与总数自洽。

**红线核对**：全部只读；不写文件、不发事件、不改工具清单。

---

### D 安全重构（代码操作）

| 子任务 | 内容 |
|---|---|
| D1 | `LspManager.code_actions(config, abs_path, rel, line, char, *, with_edit=False)` → 请求 `textDocument/codeAction`（`context.diagnostics` 传空数组，由服务器自行推断）；归一化为 `{id, title, kind, kindLabel, hasEdit, isPreferred, disabled, reason}`；`id = digest(title|kind|index)`，**不把标题当标识**（避免超长/重复/注入）；`with_edit=True` 时额外回原始 `edit` 供预览使用 |
| D2 | **安全闸门**：只接受 `edit` 为 `dict` 且能归一成 `changes` / `documentChanges` 的条目；`command` 一律**不执行**。带 `command` 无 `edit` → `hasEdit=false` + `reason="该操作需要执行服务端命令，已按安全策略禁用"`；两者都有 → 可应用 `edit`，结果注明「已忽略服务端命令」 |
| D3 | `Session.lsp_action_preview(path, line, char, action_id)` → 写口径校验、重取操作列表、按 id 匹配、复用 `_rename_target` 算逐文件 diff、存 token、审计 `lsp.action.preview`（只记指纹与长度）。匹配失败回人话「代码操作已失效，请重新获取」 |
| D4 | `Session.lsp_action_apply(token)` → 与 `lsp_rename_apply` 同款：运行中 409、整批存在性/内容校验、`EditTransaction` 提交、失败回滚、逐文件审计 `lsp.action.apply`（`strategy="lsp-code-action"`）、成功推 `RUN_NOTICE` |
| D5 | **审计治理登记（与 D3/D4 同批）**：`governance/vocabulary.py` 两条 Rule、`apps/server/vibe_server/redaction.py` 两条策略、`apps/server/tests/test_chain_compat.py` 两条期望；除这两个事件外不改任何既有 schema |
| D6 | **上限与拒绝**：操作条数 ≤ `lsp_actions_max`；单次应用文件数沿用事务既有边界；工作区外/受保护文件跳过并在结果里计数，不静默成功 |

**验收**：只带 `command` 的条目无法应用且原因可见；同时带 `edit+command` 的条目只改文本；过期 token 整批不动；审计里查不到标题原文与编辑正文。

**红线核对**：不执行外部命令；落盘只走事务；新增两个审计事件且只记元数据。

---

### E UI（侧栏「语言」面板 + 命令）

| 子任务 | 内容 |
|---|---|
| E1 | 新增侧栏面板：活动栏按钮 `data-panel="language"`（标题「语言」）+ `<section class="sb-body" data-body="language">`；`PANEL_TITLES` 与 `switchPanel` 注册 `refreshLanguagePanel()`；无 LSP 可用时面板显示原因而不是空白 |
| E2 | **大纲**：打开受支持文件时拉 `/api/lsp/symbols`，按 `depth` 缩进渲染；点击行跳到编辑器对应位置 |
| E3 | **引用**：命令 `Shift+F12` / 面板按钮「查找引用」→ `/api/lsp/references`；按文件分组，显示 `路径:行:列`，点击跳转；顶部显示总数与是否截断 |
| E4 | **调用关系**：命令「查看调用关系」→ `/api/lsp/calls`（可切「被调用 / 调用」与深度）；以可折叠树渲染节点，点击跳转 |
| E5 | **影响分析**：引用区按钮「影响分析」→ `/api/lsp/impact`；按文件列 `引用数 / 调用者数`，顶部给总计 |
| E6 | **快捷修复**：`Ctrl+.` → `/api/lsp/actions`；列表项显示标题与种类，`hasEdit=false` 的置灰并显示原因；选中后走 preview → 复用重命名的 hunk 确认卡 → apply |
| E7 | **门控与降级**：非受支持后缀、`lsp_mode=off`、服务器不可用 → 面板给中文原因；所有新控件在 `entry.remote` 时禁用（远端文件由远端工具链负责） |

**验收**：`node --check app.js` 通过；无 LSP 时面板不空白、不报错；五块内容都能从当前光标取数并跳转；应用代码操作前一定看到 diff。

**红线核对**：零依赖、零构建；不新增网络请求域名；不把源码写进 DOM 以外的任何地方。

---

### F 测试与收口

| 子任务 | 内容 |
|---|---|
| F1 | `tests/test_lsp.py`：扩展 `FAKE_SERVER`（references / documentSymbol 层级+扁平 / prepare+incoming+outgoing / codeAction 三种形态）+ 新增 `CodeIntelTests`、`CodeActionTests`，覆盖归一化、上限、深度、去重、过期 token、只 `edit` 安全闸门 |
| F2 | 会话/HTTP 测试：行号 1 基往返、缺参 400、越界 403、运行中 409、`lsp_mode=off` 降级、审计无标题原文 |
| F3 | 反向验证（四处，逐个改红再还原）：① 去掉引用上限 → 截断测试红；② 去掉行号减一 → 往返测试红；③ 放开 `command` 执行/接受纯 command 条目 → 安全测试红；④ 审计写入标题原文 → 脱敏测试红 |
| F4 | 全量回归：三个包按既有命令跑，记录实测计数 |
| F5 | 文档：`docs/ARCHITECTURE.md` 补 ADR-048；`README.md` LSP 能力清单补五项；本文档 §5 填实测记录 |

**验收**：新增测试全绿、反向验证四次均先红后绿、全量回归无回退；ADR 与 README 与实现一致。

---

## 3. DoD（完成定义）

1. A–F 六阶段全部落地，每阶段验收项有测试或命令证据。
2. `lsp_mode=off` 时：新端点全部降级、无子进程、无落盘、无审计事件，工具清单与改造前一致。
3. 代码操作**只应用文本编辑**：测试证明纯 `command` 条目不可应用、`edit+command` 只改文本。
4. 审计中不出现代码操作标题原文、编辑正文、引用源码内容（ADR-006）。
5. 所有上限可配且夹紧：引用 500 / 大纲 500 / 调用深度 3（上限 5）/ 代码操作 50，超限回 `truncated`。
6. `node --check app.js` 通过；新面板在无 LSP 环境下显示原因。
7. 文档同步：ADR-048、README、§5 实测记录。

---

## 4. 执行顺序与命令

| 顺序 | 阶段 | 回归命令 |
|---|---|---|
| 1 | A 契约 | `python -m pytest -q tests/test_config.py tests/test_lsp.py`（`packages/agent-core`）；`python -m pytest -q`（`apps/server`，治理面） |
| 2 | B 客户端 | `python -m pytest -q tests/test_lsp.py` |
| 3 | C 编排 | `python -m pytest -q tests/test_lsp.py` |
| 4 | D 安全重构 | `python -m pytest -q tests/test_lsp.py tests/test_edit*.py` |
| 5 | E UI | `node --check agent_core/host/ui/app.js` + `python -m pytest -q tests/test_host*.py` |
| 6 | F 收口 | `python -m pytest -q`（`packages/agent-core`、`apps/server`）；`node --test tests/*.test.js`（`apps/desktop`） |

---

## 5. 落地记录（实测）

> 收尾时填写：每阶段的测试计数、反向验证的四次红/绿证据、全量回归结果、与计划偏差。

### 5.1 分阶段验证

| 阶段 | 实测 |
|---|---|
| A 契约 | `ConfigTests` 覆盖默认值（500 / 500 / 3 / 50）与越界夹紧；两条新审计事件随 D 阶段同批登记，`test_chain_compat.py` 通过 |
| B 客户端 | 假服务器驱动六个薄方法与能力声明，`tests/test_lsp.py` 全绿 |
| C 编排 | 引用去重 / 排序 / 上限、大纲两种形态（层级 + 扁平）、调用 BFS 深度与环保护、影响聚合均有断言 |
| D 安全重构 | 代码操作列表归一化、预览 token、仅 `edit` 应用；纯 command 被拒；`edit+command` 只改文本并回 notice |
| E UI | `node --check agent_core/host/ui/app.js` 通过；`tests/test_host*.py` 四套 169 passed / 8 subtests |
| F 收口 | `tests/test_lsp.py` 74 passed；反向验证四处均先红后绿 |

### 5.2 反向验证（改红 → 还原）

| 破口 | 对应用例 | 结果 |
|---|---|---|
| 去掉引用上限（`locations[:limit]` 与 `truncated`） | `test_references_limit_reports_truncated` | 红 |
| 去掉会话层行号 +1 | `test_references_dedupe_sorted_and_one_based` | 红（`('defs.py', 0) != ('defs.py', 1)`） |
| 预览放开没有 `edit` 的条目 | `test_command_only_action_cannot_be_previewed` | 红（未抛 ValueError） |
| 审计写入标题原文 | `test_audit_keeps_digest_not_title` | 红（审计出现 `beta`） |

四处同时还原后 `tests/test_lsp.py` 74 passed。

### 5.3 全量回归（2026-11-16）

| 套件 | 结果 |
|---|---|
| `packages/agent-core` `python -m pytest -q` | 1726 passed / 3 skipped / 196 subtests |
| `apps/server` `python -m pytest -q` | 434 passed / 25 skipped / 673 subtests |
| `apps/desktop` `node --test tests/*.test.js` | 16 passed / 0 failed |

### 5.4 与计划的偏差

1. 治理面登记（A3）按计划推迟到 D 阶段与 `audit.record` 调用点同批落地 —— 否则链兼容测试会把「有 Rule 无调用点」判红。
2. `lsp_action_apply` 与 `lsp_rename_apply` 结构同构但**不抽公共函数**：审计事件名必须是源码字面量，抽公共函数会让治理扫描器看不到调用点。已在 docstring 写明原因。
3. 假服务器 `edit+command` 样例的替换范围收窄到 5 列（`alpha` → `first`），只为让断言直观；不影响生产逻辑。
