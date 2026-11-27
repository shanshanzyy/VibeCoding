# M23 里程碑：全局搜索替换 —— 跨文件检索 / 命中分组 / 预览后批量替换

| 项 | 内容 |
|---|---|
| 版本 | v1.1（2026-11-16，已交付） |
| 前置 | M0–M22 已交付。开工基线（M22 收尾实测）：`packages/agent-core` **1837 passed / 3 skipped**；`apps/server` **459 passed / 25 skipped**；`apps/desktop` **16 passed** |
| 定位 | 把「Agent 能 grep」推进到「人也有一等搜索面」：在资源管理器内跨文件检索（字面量 / 正则、大小写、glob 过滤），命中按文件分组、点击跳行；确认后先看逐文件 diff，再一键批量替换 |
| 上游文档 | `docs/ARCHITECTURE.md`（ADR-003 零依赖 / ADR-006 审计只记元数据 / ADR-011 用户本人动作 / ADR-014 只连本机）、`docs/M22-PLAN.md`（本文档模板与只读/写路径范式） |
| 编号说明 | ADR 已到 **ADR-051** → 本里程碑新增 **ADR-052（全局替换只重读工作区、逐文件走检查点与事务，不接收前端正文）** |
| 规模估算 | 不写工期；按 A→F 顺序交付，每阶段独立可回归、可验收 |
| 已定档的范围决策 | ① **零新增审计事件**：搜索与预览不写审计，真正落盘逐文件复用既有 `edit.save`（`strategy="replace"`）；② **零新增门控**：搜索常驻，替换复用既有写入开关 `_ensure_write_enabled()`；③ **不接收前端正文**：替换请求只带查询词、替换词与文件路径，服务端重新读盘、重新匹配后再写；④ **预览与落盘两次重算**，命中数与预览不一致 → 409，绝不静默覆盖；⑤ 替换词是**字面量**，不解释 `\1` 捕获组；⑥ 只搜/只改工作区，不碰 `.git` / `.vibe` / 二进制 / 超 2 MiB 文件 |

---

## 0. 调研结论：已有能力与真实缺口

### 0.1 已落地可复用（**本轮一律复用、不改语义**）

| 能力 | 位置 | 本轮怎么用 |
|---|---|---|
| 工作区遍历与忽略目录 | `agent_core/tools/search.py` `iter_files()`（原 `_iter_files`）、`tools/base.py` `DEFAULT_IGNORED_DIRS` | 提升为公开后复用；忽略口径与 Agent grep 完全一致 |
| 二进制 / 超大文件判定 | `tools/search.py` `looks_binary()`（原 `_looks_binary`）、`tools/base.py` `MAX_SCAN_BYTES`（2 MiB） | 搜索与替换共用同一门槛 |
| 正则/字面量匹配与行截断口径 | `tools/search.py` `_grep()`（300 字符/行、`max_results` 夹紧） | 新模块沿用同一展示口径，但**正则非法直接报错**，不静默转字面量 |
| 单文件安全写 | `host/session.py` `save()`（乐观锁 + `plan_overwrite` + `snapshot_before` + `commit_plan`） | 替换的落盘引擎与检查点范式 |
| 批量事务 | `agent_core/edit/transaction.py` `EditTransaction`、`session.py` 冲突解决处的批量 `add_overwrite` | 多文件替换一次性提交；失败整体不写 |
| 写开关与忙守卫 | `session.py` `_ensure_write_enabled()`、`save()` 的 `BusyError` | 替换同样先过：运行中 409、只读工作区 403 |
| 路径守卫 | `agent_core/sandbox/paths.py` `PathGuard.check_write()` | 每个待替换路径逐一校验 |
| 审核用 diff | `host/ui/diff.js` `renderDiff()` | 预览标签直接渲染逐文件 diff |
| 编辑标签与跳行 | `host/ui/app.js` `openEditor()`、`openFile(path, row)`（本轮补可选行号） | 命中点击打开文件并定位行 |
| 资源管理器面板 | `host/ui/index.html` `data-body="explorer"`（仅标题 + `#tree`） | 在树上方加搜索区，**不新增活动栏入口** |

### 0.2 本轮真正的缺口（**均有代码证据**）

| # | 缺口 | 证据 |
|---|---|---|
| 1 | **界面没有跨文件搜索**：资源管理器只有工作区标题、刷新与文件树 | [index.html](file:///e:/VibeCoding/packages/agent-core/agent_core/host/ui/index.html#L171-L174) |
| 2 | **没有搜索端点**：`/api/` 表中只有 refs/complete/edit/lsp，无 search | [protocol.py](file:///e:/VibeCoding/packages/agent-core/agent_core/host/protocol.py#L108-L119) |
| 3 | **没有替换能力**：仅 Agent 工具有 `edit_files`，界面只能逐文件保存 | 全仓无 `replace_all` / `search/replace` 端点 |
| 4 | **grep 的结果形状只适合模型**：一行一条文本、无行内列号、无分组，且正则非法时静默按字面量处理 | [search.py](file:///e:/VibeCoding/packages/agent-core/agent_core/tools/search.py#L67-L145) |
| 5 | **没有「预览后替换」**：既有 `/api/rewrite/apply` 只覆盖行内改写，不覆盖跨文件批量替换 | [protocol.py](file:///e:/VibeCoding/packages/agent-core/agent_core/host/protocol.py#L112-L113) |

### 0.3 既有范式（**不新造轮子**）

- **用户本人动作不进审批浮层**（ADR-011）：搜索框、预览、替换按钮都由界面触发，与「编辑保存」同口径。
- **不接收前端正文**（ADR-050 同款纪律）：服务端重读文件、重新匹配，前端只给查询词与路径。
- **落盘必须可回滚**：批量替换在建事务前先 `snapshot_before`，一次检查点覆盖整批。
- **上限显式**：命中数、文件数、上下文行数都有上限，超限回 `truncated:true`。
- **零依赖、零构建**：纯 stdlib；前端纯 DOM，`node --check` 脚本与 `.mjs` 双模式。
- **审计只记元数据**：只记录路径、增删行数、命中数；文件正文与 diff 不进审计（ADR-006）。

---

## 1. 范围

| 阶段 | 内容 | 风险 | 状态 |
|---|---|---|---|
| **A** | 契约：config 三字段 + `.env.example`；ADR-052 骨架；确认零新增审计事件 | 低 | ✅ |
| **B** | 搜索核心：`agent_core/search.py` 的 `search_text` / `plan_replace` / `apply_replace_text`；提升 `iter_files` / `looks_binary` 为公开 | 中 | ✅ |
| **C** | 宿主三条端点：搜索 / 替换预览 / 替换应用 + 协议文档 | 高 | ✅ |
| **D** | UI：资源管理器搜索区、结果分组与跳行、替换预览标签与「应用替换」 | 中 | ✅ |
| **E** | 测试：`tests/test_search_replace.py`（35 例）+ 全量回归 | 中 | ✅ |
| **F** | 收口：ADR-052 + README + §5 实测 | 中 | ✅ |

### 1.1 已定档的边界

1. **零新增依赖**：只增 Python stdlib 与原生 DOM（ADR-003）。
2. **零新增审计事件**：搜索与预览不写事件；落盘逐文件复用 `edit.save`，`strategy="replace"`，附 `hits` 整数。
3. **零新增门控**：搜索始终可用；替换复用 `_ensure_write_enabled()`，不引入新 `VIBE_*` 开关。
4. **不接收正文**：`/api/search/replace*` 只收 `query` / `replacement` / `regex` / `case` / `files[]` / `expectedHits`；正文与 diff 全部由服务端重算。
5. **两段式写**：`preview` 只读并回逐文件 diff；`apply` 重新读盘再算一遍，命中数与 `expectedHits` 不符 → 409（文件已被改动，请重新搜索）。
6. **批量原子性**：所有文件先 `plan_replace` 预检；任一失败（越界 / 非普通文件 / 命中为 0 / 命中数不符）→ 整批不写。
7. **范围固定**：只搜工作区根，不接收任意 `root`；`glob` 只做相对路径匹配；跳过 `DEFAULT_IGNORED_DIRS`、二进制、> 2 MiB。
8. **替换词是字面量**：正则只用于匹配；替换词中的 `\1`、`$1` 一律按字面量写入，不做捕获组展开。
9. **上限**：总命中 1..2000（默认 200）、单文件命中 ≤ 50、上下文行 0..5（默认 2）、单次替换文件 1..500（默认 50）。
10. **前端纪律**：只改 `data-body="explorer"` 内部 DOM + `app.js` + `styles.css`；不新增活动栏入口；`node --check` 双模式通过。

### 明确不做（本轮）

- ❌ **捕获组替换 / 反向引用**（`\1`、`$1`）—— 替换词按字面量写入
- ❌ **`.gitignore` 解析** —— 沿用 `DEFAULT_IGNORED_DIRS` 固定忽略集，不读仓库忽略文件
- ❌ **二进制 / 超大文件搜索或替换** —— 一律跳过
- ❌ **远端设备搜索替换** —— 只做本机工作区；远程面板不动（M11 边界）
- ❌ **后台任务 / 进度流 / 取消** —— 单次同步执行，受上限约束
- ❌ **撤销 UI** —— 回滚走既有检查点面板
- ❌ **重命名 / 移动文件 / 跨文件重构** —— 只替换文本
- ❌ **新增审计事件 / 新增门控 / 新依赖**
- ❌ **Agent 工具** —— 本轮只服务用户本人界面，Agent 的 `grep` / `edit_files` 语义不变

---

## 2. 任务分解

> 通用约束（全程适用）：核心链路**零强制依赖**；`Config` 是 frozen dataclass，改字段用 `replace()`；
> 新增函数不新增审计事件；**不配置时行为与改造前一致**；正文与 diff 只走端点响应。

### A 契约（config + 环境变量 + 边界定档）

| 子任务 | 内容 |
|---|---|
| A1 | `config.py` 新增三字段：`search_max_results: int = 200`（`VIBE_SEARCH_MAX_RESULTS`，夹紧 1..2_000）、`search_context_lines: int = 2`（`VIBE_SEARCH_CONTEXT_LINES`，夹紧 0..5）、`replace_max_files: int = 50`（`VIBE_REPLACE_MAX_FILES`，夹紧 1..500）；`load()` 按既有写法接线并夹紧 |
| A2 | `.env.example`：登记三项，写明默认值、范围与「只影响搜索命中/上下文/单次替换文件数，不改变 Agent 工具与既有保存语义」 |
| A3 | **零新增审计事件定档**：搜索与预览不写事件；替换复用 `edit.save`。`vocabulary.py` / `redaction.py` / `test_chain_compat.py` 不改，E 阶段以回归证明 |
| A4 | ADR-052 要点定档：只重读工作区、不接收前端正文、两段式写、批量原子性、替换词字面量；正式条目 F 阶段补全 |

**验收**：三项默认值与夹紧生效；既有配置与端点行为不变；`search_max_results=0` 夹到 1。

---

### B 搜索核心（`agent_core/search.py`）

| 子任务 | 内容 |
|---|---|
| B1 | 把 `tools/search.py` 的 `_iter_files` / `_looks_binary` 提升为公开 `iter_files` / `looks_binary`，同步 `context/references.py`、`index/store.py`、`index/watch.py`、`tools/repo_map.py` 的引用；**行为与默认参数一字不变** |
| B2 | `compile_query(query, regex, case_sensitive)`：`regex=False` 用 `re.escape`；`regex=True` 直接编译；非法正则回 `(None, reason)`，**不静默转字面量**；空查询回 `(None, "查询词不能为空")` |
| B3 | `search_text(root, query, *, glob="", regex=False, case_sensitive=False, context_lines=2, max_results=200, max_files=20_000)`：复用 `iter_files` / `looks_binary`；每文件最多 50 条；每行用 `finditer` 逐处记命中；命中条目 `{line, column, text, match, before[], after[]}`，行文本截 300 字符；回 `{ok, query, regex, files:[{path, hits[]}], filesScanned, hits, truncated, reason?}` |
| B4 | `plan_replace(root, rel, query, replacement, *, regex=False, case_sensitive=False)`：**重新读盘**、重新匹配、只替换匹配段；回 `{ok, changed, hits, oldText, newText, added, removed, diff}`；文件不存在 / 非普通文件 / 二进制 / 超大 / 无命中 → `ok:false + reason`；保留原换行风格（`TextDoc` 归一后按原文件风格写回） |
| B5 | `apply_replace_text(old_text, query, replacement, ...)`：纯函数，供 B4 与测试共用；命中计数与替换结果一次算出，避免二次匹配漂移 |
| B6 | 所有函数不捕获 `OSError` 以外的异常；不写盘、不发事件、不改状态 |

**验收**：字面量与正则两种模式命中一致；大小写开关生效；glob 过滤生效；忽略目录/二进制/超大文件被跳过；非法正则明确报错；替换后未被匹配的文本逐字节保留。

---

### C 宿主端点（搜索 / 预览 / 应用）

| 子任务 | 内容 |
|---|---|
| C1 | `Session.search_text(q, glob="", regex=False, case=False, context=2, limit=None)`：`limit` 取 `config.search_max_results` 夹紧；`context` 取 `config.search_context_lines` 夹紧；非法正则抛 `ValueError`（400）；**只读、不写审计** |
| C2 | `Session.search_replace_preview(query, replacement, files, regex=False, case=False)`：逐文件 `plan_replace`；只回 `{ok, files:[{path, hits, added, removed, diff, expectedHits}], totalHits, errors[]}`；**不落盘、不写审计** |
| C3 | `Session.search_replace_apply(query, replacement, files, expectedHits, regex=False, case=False)`：先 `BusyError` / `_ensure_write_enabled()` / `PathGuard.check_write` / `replace_max_files` 校验；逐个 `plan_replace` 并核对 `expectedHits`；全部通过后 `EditTransaction` 批量 `add_overwrite` + `commit()` + 一次 `checkpoints.commit()`；每个文件写一条 `edit.save`（`strategy="replace"`、`hits`）；回 `{ok, changed, files[], checkpointId, added, removed}` |
| C4 | `server.py` 新增三条路由：`GET /api/search`、`POST /api/search/replace/preview`、`POST /api/search/replace`；`ValueError→400`、`SandboxViolation→403`、`BusyError/StaleFileError→409` |
| C5 | `host/protocol.py` 补三行，写清只读/写、上限、两段式与 409 语义 |

**验收**：搜索只读且越界不可达；预览不落盘；应用后检查点可回滚；一个文件命中数不符时整批不写（409）；运行中替换 409；只读工作区 400（与 `/api/edit/save` 同口径）、路径越界 403。

---

### D UI（资源管理器内的搜索区 + 替换预览标签）

| 子任务 | 内容 |
|---|---|
| D1 | `index.html` 的 `data-body="explorer"`：在 `#tree` 上方加搜索区（输入框、Aa、`.*`、glob 输入、搜索按钮）与结果容器 `#search-results`；命中时隐藏文件树，清空后恢复 |
| D2 | `app.js` 新增 `runWorkspaceSearch()`：`GET /api/search`；结果按文件分组（文件头显示相对路径与命中数，组内每条显示行号与行文本，命中片段高亮）；点击命中调用既有 `openFile(path, null, line)` 打开并定位（`openFile` 新增可选行号参数） |
| D3 | 结果区底部加替换输入与「预览替换」按钮：`POST /api/search/replace/preview`，新标签用 `renderDiff()` 逐文件渲染，标签头部显示汇总（文件数 / 命中数 / 增删） |
| D4 | 预览标签底部「应用替换」：`POST /api/search/replace`，携带预览返回的 `expectedHits`；成功后提示、刷新文件树/改动面板，并把标签标记为已应用；409 时提示「文件已改动，请重新搜索」 |
| D5 | 快捷键 `Ctrl+Shift+F` 聚焦搜索框；命令面板加一条「全局搜索（工作区）」；`Esc` 清空并恢复文件树 |
| D6 | `styles.css`：`.search-box` / `.search-hit` / `.search-file` / `mark.search-mark` 等，复用既有颜色变量 |
| D7 | 全部走既有 `openEditor()`；`node --check` 脚本与 `.mjs` 双模式通过 |

**验收**：搜索回车即有分组结果；点击命中能跳行；预览能看逐文件 diff；应用成功后改动面板出现新改动、检查点可回滚；非法正则显示错误而不是空结果。

---

### E 测试

| 子任务 | 内容 | 实际 |
|---|---|---|
| E1 | 新建 `packages/agent-core/tests/test_search_replace.py`（不复用 Agent 工具测试，避免语义混淆） | ✅ |
| E2 | `SearchCoreTests`：字面量 / 正则 / 大小写 / glob / 忽略目录 / 二进制跳过 / 非法正则 / 空查询 / 上下文行 / 每文件上限 / 总命中截断 / 工作区不存在 | 12 例 |
| E3 | `ReplaceCoreTests`：只替换匹配段 / 字面量替换词（`\1` 不展开）/ 无命中 `changed:false` / 越界路径拒绝 / 二进制与超大拒绝 / diff 与增删计数 / 换行风格保留 / 非法正则 / 正则模式 | 9 例 |
| E4 | `SearchEndpointTests`：搜索 200 与 400（非法正则 / 非法 limit）/ 预览不落盘 / 越界 403 / 超过文件数上限 400 / 应用成功 / 命中数不符 409 / 缺 `expectedHits` 400 / 只读工作区 400 | 10 例 |
| E5 | `ConfigSearchTests`：三项默认值、`search_max_results` 上下夹紧、`search_context_lines` 上下夹紧、`replace_max_files` 上下夹紧 | 4 例 |
| E6 | 全量回归三包，记录实测；确认 `test_chain_compat` 在零新增事件下仍绿 | ✅ 见 §5 |

**验收**：35 例全绿；所有降级与 409 分支都有断言；全量回归无回退。

---

### F 收口

| 子任务 | 内容 |
|---|---|
| F1 | `docs/ARCHITECTURE.md` 补 ADR-052，演进路线推进到 M23 |
| F2 | `README.md` 新增「M23 全局搜索替换」能力段与三项环境变量；文档列表补 `docs/M23-PLAN.md` |
| F3 | `docs/M23-PLAN.md` §5 填实测记录与偏差说明 |
| F4 | 交付物清单核对 |

---

## 3. DoD（完成定义）

1. A–F 全部落地，每阶段有测试或命令证据。
2. 搜索覆盖工作区文本文件，跳过忽略目录、二进制与 > 2 MiB 文件；命中按文件分组并带行号。
3. 字面量/正则、大小写、glob 三种选项均生效；非法正则 400 且不静默降级。
4. 预览不落盘、不写审计；应用前后 diff 与增删计数一致。
5. 服务端重读并重算，命中数与 `expectedHits` 不符 → 409 且整批不写。
6. 批量替换有且只有一个检查点，可从既有检查点面板回滚。
7. 运行中替换 409、只读工作区 400（与 `/api/edit/save` 同口径）、路径越界 403、超过文件数上限 400。
8. **零新增审计事件**：落盘只复用 `edit.save`（`strategy="replace"`），治理链回归全绿。
9. `node --check` 脚本与 `.mjs` 双模式通过；快捷键与命令面板入口可用。
10. ADR-052、README、`docs/M23-PLAN.md` §5 三处同步。

---

## 4. 执行顺序与命令

| 顺序 | 阶段 | 回归命令 |
|---|---|---|
| 1 | A 契约 | `python -m unittest tests.test_search_replace.ConfigSearchTests -v` |
| 2 | B 搜索核心 | `python -m unittest tests.test_search_replace.SearchCoreTests tests.test_search_replace.ReplaceCoreTests -v` |
| 3 | C 宿主端点 | `python -m unittest tests.test_search_replace.SearchEndpointTests -v` |
| 4 | D UI | `node --check agent_core/host/ui/app.js`；复制为 `.mjs` 再查 |
| 5 | E 测试 | `python -m unittest tests.test_search_replace -v` |
| 6 | F 收口 | `python -m unittest discover -s tests -t .`（agent-core、apps/server）；`node --test tests\*.test.js`（apps/desktop） |

---

## 5. 落地记录（实测）

### 5.1 分阶段结果

| 阶段 | 结果 | 证据 |
|---|---|---|
| A | ✅ | `config.py` 三字段与夹紧、`.env.example` 三项；`ConfigSearchTests` 4 例全绿 |
| B | ✅ | `agent_core/search.py` 五个公开函数；`iter_files` / `looks_binary` 公开化并同步 4 处引用；`SearchCoreTests` 12 例 + `ReplaceCoreTests` 9 例全绿 |
| C | ✅ | `Session.search_text` / `search_replace_preview` / `search_replace_apply`；`server.py` 三条路由；`protocol.py` 三行契约；`SearchEndpointTests` 10 例全绿 |
| D | ✅ | explorer 搜索区、分组结果、命中跳行、替换预览标签、`Ctrl+Shift+F`、命令面板入口、样式；`node --check` 脚本与 `.mjs` 双模式均通过 |
| E | ✅ | `tests/test_search_replace.py` **35 例全绿**（12 + 9 + 10 + 4） |
| F | ✅ | ADR-052、README M23 段与三项环境变量、文档列表、本文件 §5 |

### 5.2 全量回归（实测）

| 包 | 结果 | 基线 | 说明 |
|---|---|---|---|
| `packages/agent-core` | **1872 passed / 3 skipped** | 1837 passed / 3 skipped | +35 例，无回退；`test_chain_compat` 在零新增事件下仍绿 |
| `apps/server` | **459 passed / 25 skipped** | 459 passed / 25 skipped | 无回退 |
| `apps/desktop` | **16 passed** | 16 passed | 无回退 |

### 5.3 关键安全验证断言

- **不接收正文**：预览/应用请求体只含 `query`、`replacement`、`regex`、`case`、`files`、`expectedHits`；
  端点测试断言预览后磁盘内容不变，应用后内容才变化。
- **命中数不符 409**：`test_apply_stale_expected_hits_conflicts` 断言 409 且文件保持原样（整批不写）。
- **越界 403**：`../evil.txt` 在预览阶段被 `PathGuard` 拒绝（403）。
- **超文件数 400**：`VIBE_REPLACE_MAX_FILES=2` 时提交 3 个文件回 400，文案含「最多替换」。
- **只读工作区 400**：`VIBE_ALLOW_WRITE=0` 时应用回 400（`ValueError`，与 `/api/edit/save` 同口径），文件保持原样。
- **替换词字面量**：`apply_replace_text("a1", r"(a)(1)", r"\1$1", regex=True)` 的结果原样为 `\1$1`。
- **换行风格**：CRLF 文件 `plan_replace` 的 `oldText` / `newText` 均为 `\n` 归一域，
  落盘由 `TextDoc` 按原风格还原；`test_plan_does_not_write_and_handles_crlf` 断言预检不写盘。

### 5.4 偏差说明（与 v1.0 方案的差异）

1. **测试数 32 → 35**：E2/E3/E4 分别落到 12/9/10 例（新增「工作区不存在」「正则模式替换」
   「非法 limit」「只读工作区 400」四个分支），E5 保持 4 例。
2. **批量事务文件上限**：`EditTransaction` 原有硬上限 `MAX_EDIT_FILES=20`，小于
   `replace_max_files` 默认 50。为其新增可选参数 `max_files`（默认仍为 20），
   替换处显式传 `replace_max_files`；**其余编辑面语义不变**。
3. **跳行入口**：仓库中不存在方案里写的 `openFileAt()`；实际复用既有
   `openFile(path, row)`，新增可选第三参 `line`，内部调用 `placeCaret()` 定位/高亮。
4. **同一行多处命中**：`search_text` 用 `finditer` 逐处记录，而不是每行只记第一条；
   否则列号与「下一个命中」会对不上。
5. **无命中语义**：`plan_replace` 无命中时同时回 `ok:false` 与 `changed:false`
   （B4 与 E3 的合并口径），预览将其计入 `errors[]`，应用整批拒绝。
6. **只读工作区状态码**：方案 DoD 原写 403，但既有 `/api/edit/save` 对
   `allow_write=false`（`_ensure_write_enabled()` 抛 `ValueError`）一直回 **400**。
   为不给替换单独造门控或改变既有保存语义，替换沿用 400，并补了端点断言；
   DoD 措辞已按实际落法修正为「只读工作区 400（与 `/api/edit/save` 同口径）」。
7. **`iter_files` 更名影响面**：除 `tools/search.py` 外，`context/references.py`、
   `index/store.py`、`index/watch.py`、`tools/repo_map.py` 也引用旧名，已一并同步；
   全量回归证明行为未变。

---

## 6. 风险与应对

| 风险 | 应对 |
|---|---|
| 预览与应用之间文件被改（TOCTOU） | 应用前重算并核对 `expectedHits`；不符 409，不静默覆盖 |
| 批量写中途失败导致半写 | 先全部预检并生成计划，再单事务提交；任何预检失败整批不写 |
| 正则回溯导致搜索卡死 | 单文件 2 MiB、20k 文件、总命中 2000 三层上限；不做嵌套量词检测 |
| 替换破坏换行风格 | 读入时记录原文件风格（`\r\n` / `\n`），写回时按原风格还原 |
| 搜索把正文带进审计 | 搜索/预览不写审计；应用只记路径、增删行数、命中数 |
| 前端结果过多卡顿 | 单文件命中 ≤ 50、总命中 ≤ 200；组默认折叠除首个文件外 |
| `iter_files` 重命名影响既有 grep | 只改名不改行为，全部引用点同步；全量回归兜底 |

---

## 7. 交付物清单

| 类别 | 文件 / 内容 |
|---|---|
| 配置 | `agent_core/config.py`（三字段 + 夹紧）、`.env.example`（三项） |
| 核心 | `agent_core/search.py`（`search_text` / `plan_replace` / `apply_replace_text` / `compile_query`） |
| 既有微调 | `agent_core/tools/search.py`（`_iter_files` / `_looks_binary` 提升为公开，行为不变）、`agent_core/edit/transaction.py`（可选 `max_files`，默认不变） |
| 宿主 | `host/session.py`（三个方法）、`host/server.py`（三条路由）、`host/protocol.py`（三行契约） |
| 前端 | `host/ui/index.html`、`host/ui/app.js`、`host/ui/styles.css` |
| 测试 | `tests/test_search_replace.py`（35 例） |
| 文档 | `docs/ARCHITECTURE.md`（ADR-052）、`README.md`（M23 段）、`docs/M23-PLAN.md`（§5 实测） |
