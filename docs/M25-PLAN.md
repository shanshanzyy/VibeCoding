# M25 里程碑：代码导航二期 —— 全仓符号 / 快速打开 / 跳实现与类型定义

| 项 | 内容 |
|---|---|
| 版本 | v1.1（2026-11-17，已交付） |
| 前置 | M0–M24 已交付。开工基线（M24 收尾实测）：`packages/agent-core` **1892 passed / 3 skipped**；`apps/server` **459 passed / 25 skipped**；`apps/desktop` **16 passed** |
| 定位 | M19 把「代码智能」做成了只读查询面（引用 / 大纲 / 调用关系 / 影响分析 / 快捷修复），但当时明确把**全仓符号搜索**按「大仓性能不可控」后置；同时界面一直没有 **Ctrl+P 快速打开**，也没有**跳实现 / 跳类型定义**。M25 补齐这三件导航能力，全部只读、全部有界、能力缺失时如实降级 |
| 上游文档 | `docs/M19-PLAN.md`（代码智能一期与「明确不做」清单）、`docs/M5-PLAN.md`（LSP 三件套范式）、`docs/M23-PLAN.md`（搜索上限与结果形状）、`docs/ARCHITECTURE.md`（ADR-003 零依赖 / ADR-006 审计只记元数据 / ADR-011 用户本人动作 / ADR-014 只连本机 / ADR-048 代码智能只读） |
| 编号说明 | ADR 已到 **ADR-053** → 本里程碑新增 **ADR-054（代码导航二期：只读、零新增审计与门控、能力缺失如实降级、扫描有界）** |
| 规模估算 | 不写工期；按 A→F 顺序交付，每阶段独立可回归、可验收 |
| 已定档的范围决策 | ① **零新增 config / 环境变量 / 门控**：上限复用 `lsp_symbols_max` / `lsp_references_max` / `search_max_results`；② **零新增审计事件**：导航查询不写审计；③ **只增 4 条 GET 路由**，无写路由；④ **本机 only**：远端工作区快速打开如实不可用；⑤ **能力缺失不假装**：服务器不支持 `workspace/symbol` 时走本地有界符号扫描并标 `degraded`，两者都不可用就回 `available:false + reason` |

---

## 0. 调研结论：已有能力与真实缺口

### 0.1 已落地可复用（**本轮一律复用、不改语义**）

| 能力 | 位置 | 本轮怎么用 |
|---|---|---|
| LSP 通用请求入口 | [client.py](file:///e:/VibeCoding/packages/agent-core/agent_core/lsp/client.py#L224-L246) `request(method, params, *, timeout=None)` | 直接发 `workspace/symbol` / `textDocument/implementation` / `textDocument/typeDefinition`，不新写协议层 |
| 客户端能力声明 | [client.py](file:///e:/VibeCoding/packages/agent-core/agent_core/lsp/client.py#L134-L168) `initialize.capabilities.textDocument` | 补声明 `implementation` / `typeDefinition`，并在 `workspace` 下声明 `symbol` |
| 查询调度与降级 | [manager.py](file:///e:/VibeCoding/packages/agent-core/agent_core/lsp/manager.py#L387-L426) `_query` / `_query_inner`（`lsp_mode=off`、服务器不可用、broken 三条降级） | 新查询走同一入口，失败结构与 M19 一致 |
| 位置归一化 | [manager.py](file:///e:/VibeCoding/packages/agent-core/agent_core/lsp/manager.py#L475-L520) `_definition` / `_references` 内的相对化、`outside` 标记、去重 | 抽成 `_locations()` 供定义 / 实现 / 类型定义三处复用，**既有行为不变** |
| 门面返回形状 | [session.py](file:///e:/VibeCoding/packages/agent-core/agent_core/host/session.py#L5792-L5828) `lsp_symbols` 的 `available / reason / total / truncated / symbols[]` | 新门面逐字段照此模板 |
| 路由注册范式 | [server.py](file:///e:/VibeCoding/packages/agent-core/agent_core/host/server.py#L1326-L1363) `/api/lsp/*` 的 GET 元组分支 | 新 3 条 LSP GET 并入同一元组；快速打开单列一条 |
| 文件枚举与忽略集 | `tools/search.py::iter_files`（默认 20000 文件）、`tools/base.py::DEFAULT_IGNORED_DIRS` / `MAX_SCAN_BYTES` | 快速打开与本地符号降级共用同一忽略集与 2 MiB 上限 |
| 本地符号扫描 | `tools/symbols.py::scan_file` / `supports`（Python / JS / Go 等） | 作为 `workspace/symbol` 不可用时的有界降级数据源 |
| 前端打开文件 | [app.js](file:///e:/VibeCoding/packages/agent-core/agent_core/host/ui/app.js#L2774-L2814) `openFile(path, row, line)` | 快速打开与符号结果点击后统一走它，不新造编辑器入口 |
| 命令表 | [app.js](file:///e:/VibeCoding/packages/agent-core/agent_core/host/ui/app.js#L11441-L11503) `KEYMAP` / `PALETTE_ACTIONS` | 新增 Ctrl+P / Ctrl+T / Ctrl+F12 / Alt+F12 四条命令 |

### 0.2 本轮真正的缺口（**均有代码证据**）

| # | 缺口 | 证据 |
|---|---|---|
| 1 | **没有全仓符号搜索**：只有单文件大纲与全局文本搜索 | 全仓 grep `workspace/symbol` / `workspaceSymbolProvider` **零命中**；M19 明确把 workspace/symbol 列为「不做（大仓性能不可控）」 |
| 2 | **没有快速打开文件**：命令面板只有固定动作，没有路径模糊匹配入口 | `KEYMAP` 无 `Ctrl+P`；`PALETTE_ACTIONS` 无文件项 |
| 3 | **没有跳实现 / 跳类型定义**：只有 `textDocument/definition` | `client.py` 能力声明与 `manager.py` 九种查询里均无 `implementation` / `typeDefinition` |
| 4 | **语言面板只有「跳定义」一个位置入口** | `lsp.definition` 命令与 `gotoDefinition()`；面板无「跳实现 / 跳类型」按钮 |
| 5 | **服务器能力没有落到客户端模型上**：`initialize` 返回的 `capabilities{}` 未被保存 | `LspClient` 只 `return result`；manager 无法据能力决定「发不发请求」 |

### 0.3 既有范式（**不新造轮子**）

- **能力协商优先**：服务器没声明 `workspaceSymbolProvider` 就不发注定失败的帧，改走降级并如实标注。
- **只读查询不进审计**：M22 / M23 / M24 的一致口径；导航结果只走端点响应。
- **一切有上限**：结果条数、扫描文件数、单文件字节数都有硬上限，超限回 `truncated`，不静默丢数据。
- **降级必须诚实**：`degraded` / `reason` 字段明确写出「为什么不是最优路径」。
- **本机 only**：LSP 不连远端（ADR-014）；快速打开扫描的是本机根。

---

## 1. 范围

| 阶段 | 内容 | 风险 | 状态 |
|---|---|---|---|
| **A** | 契约：只读 / 零新增审计与门控 / 上限复用 / 降级矩阵 / ADR-054 骨架 | 低 | ✅ |
| **B** | LSP 层：保存 `capabilities`、新增三种查询、抽出 `_locations()` | 中 | ✅ |
| **C** | 导航核心：`agent_core/navigation.py`（模糊路径匹配 + 本地符号扫描降级） | 中 | ✅ |
| **D** | 宿主与协议：四个门面 + 四条 GET 路由 + protocol 文档表 | 中 | ✅ |
| **E** | UI：快速打开浮层（文件 / 符号双模式）、跳实现 / 跳类型命令与面板按钮 | 中 | ✅ |
| **F** | 测试与收口：`test_navigation.py` + 扩展 `test_lsp.py` + 全量回归 + ADR / README / `docs/M25-PLAN.md` | 中 | ✅ |

### 1.1 已定档的边界

1. **零新增依赖**：纯 stdlib + 原生 DOM；不引入模糊匹配库。
2. **零新增 config / 环境变量 / 门控**：全仓符号上限复用 `lsp_symbols_max`（默认 500）；跳实现/类型上限复用 `lsp_references_max`（默认 500）；快速打开返回上限复用 `search_max_results`（默认 200）；扫描文件上限固定 20000（复用 `iter_files` 默认），本地符号降级固定 2000。
3. **零新增审计事件**：四条 GET 全部只读、不写审计，`apps/server/**` 不动。
4. **四条新 GET 路由**：`/api/lsp/workspace-symbols`、`/api/lsp/implementation`、`/api/lsp/type-definition`、`/api/quick-open`；**无写路由**。
5. **全仓符号双路径**：先发 `workspace/symbol`（服务器声明了 `workspaceSymbolProvider` 才发）；未声明或不可用 → 本地符号扫描（`degraded:"local-scan"`）；两者都不可用 → `available:false + reason`。
6. **跳实现 / 跳类型只读**：返回位置列表（含 `outside` 标记），不写盘、不跳转远端；结果为空时 `available:true, locations:[]`。
7. **快速打开只扫本机**：远端工作区返回 `available:false + reason`（路径不在本机，不伪造远端文件列表）。
8. **有界扫描**：`iter_files` 上限 20000；本地符号扫描 2000 文件、单文件 > 2 MiB 或二进制跳过；返回 `scanned` / `truncated`。
9. **前端零构建**：只加一个浮层、若干 CSS 与命令表条目；不引入任何加载器。

### 明确不做（本轮）

- ❌ **符号补全 / 语义高亮 / 内联提示** —— 仍不在范围（M19 已定档）
- ❌ **类型层次 / 全仓调用图图形化** —— 只做符号列表与位置跳转
- ❌ **跨文件批量替换引用** —— 写路径仍只有 M19 的重命名与代码操作
- ❌ **远端语言服务器 / 远端快速打开** —— 本机 only（ADR-014）
- ❌ **符号索引持久化 / 后台预热索引** —— 本轮只在请求内做有界扫描，不加后台线程
- ❌ **新增审计事件 / 新门控 / 新 config / 新依赖**
- ❌ **改变既有 `textDocument/definition` 语义**——只抽公共归一化，行为不变

---

## 2. 任务分解

> 通用约束（全程适用）：核心链路**零强制依赖**；`Config` 是 frozen dataclass，本轮不改字段；
> 新查询必须走 `manager._query` 的既有降级路径；**导航结果只走端点响应，不进事件与审计**；
> 不启动语言服务器时（`lsp_mode=off`）行为与改造前一致。

### A 契约（定档 + ADR 骨架）

| 子任务 | 内容 |
|---|---|
| A1 | 定档「双路径全仓符号」：LSP `workspace/symbol` → 本地 `scan_file` 降级 → 诚实不可用；三种结果的字段形状统一 |
| A2 | 定档「快速打开只扫本机」：远端工作区返回 `available:false`，不列远端文件 |
| A3 | 定档「零新增审计 / 门控 / config」与四条 GET 路由清单 |
| A4 | ADR-054 要点：只读、能力协商、有界、降级诚实；正式条目 F 阶段补全 |

**验收**：口径写入本文件；运行时代码未改；`nginx` 无关；`grep -rn "quick-open\|workspace-symbols"` 在 D 阶段前无命中。

---

### B LSP 层（能力保存 + 三种查询 + 位置归一化）

| 子任务 | 内容 |
|---|---|
| B1 | `lsp/client.py`：`initialize()` 保存 `self.capabilities = result.get("capabilities") or {}`；新增 `supports(name: str) -> bool`（只查顶层 textDocument / workspace 布尔字段）。`initialize` 参数补 `textDocument.implementation` / `textDocument.typeDefinition`（`linkSupport: true`）与 `workspace.symbol` |
| B2 | `lsp/manager.py`：抽出 `_locations(result, base)` —— 兼容 `Location` / `Location[]` / `LocationLink[]`，统一相对化、去重、`outside` 标记、`limit` 截断；`_definition` 与 `_references` 改调它（**输出逐字段不变**） |
| B3 | `lsp/manager.py`：新增 `implementation(config, abs_path, rel, line, char)` 与 `type_definition(...)`，走 `_query`，调 `textDocument/implementation` / `textDocument/typeDefinition`；服务器未声明对应能力时直接返回 `_unavailable("语言服务器未声明 <能力>")`，不发请求 |
| B4 | `lsp/manager.py`：新增 `workspace_symbols(config, abs_path, rel, query)` —— 以**活动文件**选语言服务器（复用 `_query` 的 resolver 与实例获取），先查 `server.supports("workspaceSymbolProvider")`；调用 `workspace/symbol`（参数 `{query}`），把 `SymbolInformation[]` 归一化为 `{name, kind, kindLabel, container, path, line, char, outside}`；空 query 返回 `available:true` + 空列表 + `reason:"请输入符号名"` 语义由门面处理 |
| B5 | 上限：`workspace_symbols` 用 `lsp_symbols_max`；`implementation` / `type_definition` 用 `lsp_references_max`；超限 `truncated:true` |

**验收**：假服务器分别声明 / 不声明三种能力，`available` 与 `reason` 正确；`_locations` 重构后 M19 既有用例全绿；未声明能力时不发请求（假服务器日志无对应方法）。

---

### C 导航核心（`agent_core/navigation.py`，新建）

| 子任务 | 内容 |
|---|---|
| C1 | `fuzzy_score(query, path) -> int | None`：大小写不敏感的子序列匹配；评分优先「文件名前缀 > 路径段前缀 > 连续命中 > 子序列」，不命中返回 `None`。纯函数、无 I/O |
| C2 | `quick_open(root, query, *, limit=200, max_files=20000)`：`iter_files(root, max_files)` 取候选（沿用 `DEFAULT_IGNORED_DIRS`）；空 query 按路径字典序取前 `limit`；非空按 `fuzzy_score` 降序 + 路径升序；返回 `{files:[{path, score}], scanned, truncated}` |
| C3 | `scan_symbols(root, query, *, limit=500, max_files=2000)`：`iter_files` 取候选 → `tools.symbols.supports(suffix)` 过滤 → `stat` 跳过大文件 / 非普通文件 → `scan_file` → 符号名大小写不敏感子串匹配；返回 `{symbols:[{name, kind, kindLabel, path, line, column}], scanned, truncated}`（`kindLabel` 复用 `tools/symbols` 的常量映射） |
| C4 | 纯计算：C 阶段不写盘、不发事件、不启动子进程（`scan_file` 是纯文本解析） |

**验收**：模糊排序（文件名命中优先、连续命中优先）、空 query 稳定、忽略目录、2000 文件截断、超大文件跳过、不支持后缀跳过、Python/JS/Go 各一条符号命中用例。

---

### D 宿主与协议（`host/session.py` + `host/server.py` + `host/protocol.py`）

| 子任务 | 内容 |
|---|---|
| D1 | `session.lsp_workspace_symbols(path, query)`：`paths.check_read(path)` → 非文件 400 → `manager.workspace_symbols(...)`；LSP 返回 `available:false` 且原因属于「不支持 / 服务器不可用」时，走 `navigation.scan_symbols` 降级（仅本机工作区），响应带 `degraded:"local-scan"` 与 `reason`；远端工作区不降级，原样返回不可用 |
| D2 | `session.lsp_implementation(path, line, char)` / `session.lsp_type_definition(...)`：与 `lsp_definition` 同款校验与返回模板（`available / reason / locations[] / truncated`） |
| D3 | `session.quick_open(query)`：远端工作区 → `{available:false, reason:"远端工作区不支持快速打开（路径不在本机）", files:[]}`；否则 `navigation.quick_open(self.agent.paths.root_resolved, query, limit=config.search_max_results)` |
| D4 | `server.py`：三条 LSP GET 并入既有元组分支（`path/line/char/query` 参数解析与 400/403 映射复用）；新增 `/api/quick-open` GET 分支 |
| D5 | `protocol.py`：端点表补四行；**事件表不动**（零新增事件） |

**验收**：`lsp_mode=off` 时三条 LSP 端点返回 `available:false + reason`，本地降级仍可用（全仓符号）或明确不可用（跳实现/类型）；`/api/quick-open` 空 query 与非法 query 不抛 500；远端工作区快速打开返回诚实不可用；四条路由均有 400 参数校验用例。

---

### E UI（快速打开浮层 + 跳转命令）

| 子任务 | 内容 |
|---|---|
| E1 | `index.html`：新增 `#quick-open` 浮层（输入框 + 结果列表 + 底部提示）；`styles.css` 同款深色浮层样式 |
| E2 | `app.js`：`openQuickOpen(mode)`（`file` / `symbol`）；输入防抖 120ms；`file` 调 `/api/quick-open`，`symbol` 调 `/api/lsp/workspace-symbols?path=<活动文件>&query=`；↑/↓/Enter/Esc；Enter → `openFile(path, null, line)`；符号结果多显示 `kindLabel` 与 `container` |
| E3 | 命令表：`Ctrl+P` 快速打开文件、`Ctrl+T` 全仓符号、`Ctrl+F12` 跳实现、`Alt+F12` 跳类型定义；前两条在远端工作区提示不可用；后两条 `when: lspReady` |
| E4 | 语言面板动作区补「跳实现」「跳类型定义」两个按钮，复用 `gotoDefinition` 的导航逻辑（抽 `gotoLocation(kind)`）；结果为空 / 不可用时用现有 toast 如实提示 |
| E5 | 前端纪律：零构建、零第三方库；所有文案中文；不新增面板页签（浮层与现有命令面板同层） |

**验收**：`node --check` 通过；`Ctrl+P` 输入 `app` 能列出 `host/ui/app.js` 并回车打开；`Ctrl+T` 在无 LSP 时显示「已降级为本地符号扫描」或不可用原因；远端工作区 `Ctrl+P` 提示不可用；`VIBE_LSP`/`lsp_mode=off` 时跳实现按钮置灰并给出原因。

---

### F 测试与收口

| 子任务 | 内容 |
|---|---|
| F1 | 新增 `packages/agent-core/tests/test_navigation.py`：模糊排序、空 query、忽略目录、扫描上限、超大/不支持文件、符号降级、路径相对化，约 18 例 |
| F2 | 扩展 `packages/agent-core/tests/test_lsp.py`：假服务器补 `workspace/symbol` / `implementation` / `typeDefinition` 三个分支与能力开关；断言声明缺失时**不发请求**且 `available:false`；`_locations` 重构后既有用例全绿 |
| F3 | 路由接线用例：四条 GET 的参数校验（缺 `query` / 缺 `line` / 路径越界 403）、`lsp_mode=off` 降级、远端快速打开不可用 |
| F4 | **反向验证**（随后还原）：① 把 `_locations` 的 `outside` 标记去掉 → M19 越界用例变红；② 让本地符号降级不标 `degraded` → 相应用例变红；③ `quick_open` 去掉上限 → 截断用例变红 |
| F5 | 全量回归：`cd packages/agent-core && python -m unittest discover -s tests -t .`；`cd apps/server` 同命令；`cd apps/desktop && node --test tests\*.test.js`；前端 `node --check agent_core/host/ui/app.js` |
| F6 | 文档收口：本文件复制为 `docs/M25-PLAN.md` 并回填 §5 实测；`docs/ARCHITECTURE.md` 新增 **ADR-054**；根 `README.md` 增 M25 行与文档索引；`packages/agent-core/README.md` 端点表补四行 |

**验收**：两个测试文件全绿；三条反向验证先红后绿；三包回归无红；`node --check` 通过；文档四处同步。

---

## 3. DoD（完成定义）

- [ ] 全仓符号：服务器支持时走 `workspace/symbol`；不支持时本地扫描降级且带 `degraded:"local-scan"`；两者都不可用回 `available:false + reason`
- [ ] 快速打开：本机工作区按路径模糊匹配，空 query 稳定、结果有上限、忽略目录生效；远端工作区如实不可用
- [ ] 跳实现 / 跳类型：只读、按能力协商、结果含 `outside` 与 `truncated`；不支持时如实返回不可用
- [ ] **零新增审计事件 / 零新增 config / 零新增门控 / 零新增写路由**
- [ ] `lsp_mode=off` 与远端工作区行为明确，无 500、无假成功
- [ ] 既有 M19 查询（定义 / 引用 / 大纲 / 调用 / 影响 / 快捷修复）行为不变，全部旧用例绿
- [ ] 新增约 18 例导航测试 + LSP 扩展用例；三包全量回归无红；前端 `node --check` 通过
- [ ] ADR-054 / README M25 段 / `docs/M25-PLAN.md` §5 实测 / agent-core README 端点表同步

---

## 4. 红线核对

| 红线 | 本轮的落法 |
|---|---|
| **ADR-003 零第三方依赖** | 模糊匹配与本地符号扫描均为纯 stdlib；LSP 协议沿用既有客户端 |
| **ADR-006 审计只记元数据 / 代码不出机** | 四条 GET 全部只读、不写审计；符号名与路径只走端点响应 |
| **ADR-011 用户本人动作** | 导航由用户按键 / 点击发起；Agent 不新增任何导航工具 |
| **ADR-014 只连本机** | LSP 仍只连本机 stdio；快速打开只扫本机根 |
| **ADR-048 代码智能只读** | 跳实现 / 跳类型 / 全仓符号均不落盘 |
| **默认一致** | `lsp_mode=off` 时三条 LSP 端点保持既有不可用语义；未打开浮层时无新请求 |
| **有界** | 结果 500 / 500 / 200 上限；扫描 20000 / 2000 文件；单文件 2 MiB |

---

## 5. 交付验证结果（**实测，2026-11-17**）

### 5.1 测试计数

| 套件 | 结果 |
|---|---|
| `tests/test_navigation.py`（新建） | **22 例全绿**：模糊评分 7、快速打开 6、本地符号扫描 9 |
| `tests/test_lsp.py`（扩展） | **90 例全绿**（新增 16 例：LSP 导航 7、无能力降级 3、四条 GET 接线 5，含空查询与越界；原 74 例保持全绿） |
| `packages/agent-core` 全量 | **1930 passed / 3 skipped**（较 M24 基线 1892 增加 38 例） |
| `apps/server` 全量 | **459 passed / 25 skipped**（未改服务端，计数不变） |
| `apps/desktop` | **16 passed** |
| 前端语法 | `node --check agent_core/host/ui/app.js` 通过 |

### 5.2 反向验证（先红后绿，均已还原）

| # | 临时改动 | 结果 |
|---|---|---|
| 1 | `_location_api` 把 `outside: not rel` 改为 `outside: False` | `test_references_outside_workspace_is_flagged` 失败 → 已还原 |
| 2 | 本地符号降级去掉 `degraded:"local-scan"` | `NoCapsNavigationTests.test_workspace_symbols_falls_back_to_local_scan` 失败 → 已还原 |
| 3 | `quick_open` 去掉 `scored[:limit]` 截断 | `QuickOpenTests.test_limit_reports_truncated` 失败 → 已还原 |

### 5.3 实测确认

- 全仓符号：假服务器声明 `workspaceSymbolProvider` 时走 LSP；`MODE="nocaps"` 时不发 `workspace/symbol`，本机降级为 `scan_symbols` 并带 `degraded:"local-scan"`；`lsp_mode=off` 同款降级；远端工作区不降级。
- 跳实现 / 跳类型：位置去重、1 基行号、重复位置只算一次；服务器未声明能力时不发请求，`available:false`；`lsp_mode=off` 如实不可用。
- 快速打开：文件名精确/前缀优先，空查询按路径字典序；`DEFAULT_IGNORED_DIRS` 生效；返回路径统一正斜杠；`limit` / `max_files` 超限回 `truncated`。
- 路由：四条 GET 缺参 400、`line/char` 非整数 400、越界 403 均有端点用例；`/api/quick-open` 空查询 200；`/api/lsp/workspace-symbols` 空查询不发请求。

### 5.4 未做的手工冒烟（如实说明）

本机没有安装可用的真实语言服务器（pylsp / clangd 等），因此**未做真实服务器下的手工点击冒烟**；LSP 路径由 `tests/test_lsp.py` 的假服务器覆盖，本地降级路径由 `tests/test_navigation.py` 覆盖。界面浮层只做了语法检查，未在浏览器里实机点击。

### 5.5 文档同步

- 新增 **ADR-054**（`docs/ARCHITECTURE.md`）
- 根 `README.md`：文档索引 ADR 范围更新 + M25 段
- `packages/agent-core/README.md`：LSP 端点表补三行 + 快速打开一行

---

**交付状态**：A–F 全部完成；零新增 config / 环境变量 / 门控 / 审计事件 / 写路由 / 依赖。
