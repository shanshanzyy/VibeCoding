# M24 里程碑：远端工作区全局搜索替换 —— 透明路由 / 远端候选发现 / 逐文件留底

| 项 | 内容 |
|---|---|
| 版本 | v1.1（2026-11-17，已交付） |
| 前置 | M0–M23 已交付。开工基线（M23 收尾实测）：`packages/agent-core` **1872 passed / 3 skipped**；`apps/server` **459 passed / 25 skipped**；`apps/desktop` **16 passed** |
| 定位 | M23 把「人也有一等搜索面」做进了本机工作区；M24 让同一块搜索/替换面在**远端工作区**照常可用：不改按钮、不加新入口，后端按工作区类型透明换臂 |
| 上游文档 | `docs/M23-PLAN.md`（搜索替换的语义与上限）、`docs/ARCHITECTURE.md`（ADR-003 零依赖 / ADR-006 审计只记元数据 / ADR-011 用户本人动作 / ADR-042 远程工作区 / ADR-052 只重读工作区）、`docs/M13-PLAN.md`（远端路由与降级口径） |
| 编号说明 | ADR 已到 **ADR-052** → 本里程碑新增 **ADR-053（远端搜索替换走透明路由，候选发现可降级、落盘逐文件留底且不新增审计事件）** |
| 规模估算 | 不写工期；按 A→F 顺序交付，每阶段独立可回归、可验收 |
| 已定档的范围决策 | ① **零新增 HTTP 路由**：`/api/search`、`/api/search/replace/preview`、`/api/search/replace` 原样复用；② **零新增 config / 环境变量**；③ **零新增审计事件与字段**：落盘逐文件复用 `remote.file`（`action="save"`），`hits` 只进端点响应；④ **零新增门控**：远端写仍受 `conn.allow_write` 与既有 `_ensure_write_enabled()` 双约束；⑤ **本机模式逐字节不变**：远程分支只在 `_is_remote_workspace()` 为真时进入；⑥ **候选发现可降级但结论必须诚实**：grep/python 只用于**筛候选**，最终命中一律在宿主本地用同一份 `compile_query` 复核 |

---

## 0. 调研结论：已有能力与真实缺口

### 0.1 已落地可复用（**本轮一律复用、不改语义**）

| 能力 | 位置 | 本轮怎么用 |
|---|---|---|
| 搜索/替换纯函数 | `agent_core/search.py` `compile_query` / `apply_replace_text` / `_diff`（经 `edit.patcher`） | 远端命中的**最终判定与格式化**直接复用，保证结果形状与本机一致 |
| 文件遍历与忽略集 | `tools/search.py` `iter_files`、`tools/base.py` `DEFAULT_IGNORED_DIRS` / `MAX_SCAN_BYTES` | 远端候选筛选沿用同一忽略集与 2 MiB 上限 |
| 二进制判定 | `tools/search.py` `looks_binary(path)` | 抽出一个 `looks_binary_bytes(data)` 供远端复用（`looks_binary` 行为不变） |
| 远端读 | `remote/workspace.py` `RemoteWorkspace.read()`（返回 text/encoding/newline/had_bom/trailing_newline/data） | 逐候选读入并按本地同一口径扫行 |
| 远端写 | `remote/workspace.py` `RemoteWorkspace.write()`、`transport.write_bytes()`（原子写 + 字节数校验） | 替换落盘；本轮给 `write()` 增加三个可选保真参数 |
| 远端留底 | `tools/remote.py` `_backup_before_write(ctx, conn, rel, old_bytes)` | 逐文件本机留底；**run 外仍落会话级目录**，只是不写 manifest |
| 远端写范式 | `host/session.py` `remote_save`（L1943） | 留底 → 写 → 回读 sha256 → `sessions.note_change` → `_remote_file_audit` → `REMOTE_EDIT` 的顺序原样照搬 |
| 远端改动台账 | `remote/session.py` `note_change` / `list_changes` / `get_change` | 批量替换后逐个登记，改动面板可见 |
| 远端工作区判定 | `remote/degrade.py` `is_remote_workspace(config)`（`session.py` L800 包装） | 透明路由的唯一开关 |
| 搜索 UI | `host/ui/app.js` `runWorkspaceSearch`(L5161) / `renderSearchResults`(L5204) / `openReplacePreviewTab`(L5290) | 只加「远程」标注与打开方式分支 |
| 远端打开 | `host/ui/app.js` `remoteOpenFile`(L9712) / `/api/remote/file`(L9723) | 远程命中点击走远端面板，不误开本机锚点文件 |

### 0.2 本轮真正的缺口（**均有代码证据**）

| # | 缺口 | 证据 |
|---|---|---|
| 1 | 搜索/替换**只扫本机**：`search_text` 直接把 `self.agent.paths.root_resolved` 交给 `search_core.search_text` | [session.py](file:///e:/VibeCoding/packages/agent-core/agent_core/host/session.py#L4375-L4383) |
| 2 | 替换文件清单用**本机 PathGuard** 校验，远端工作区时锚点与远端根不是一回事 | [session.py](file:///e:/VibeCoding/packages/agent-core/agent_core/host/session.py#L4398) |
| 3 | 远端能力只有 `grep -rn`（返回行文本），**没有按文件列候选**的方法 | [transport.py](file:///e:/VibeCoding/packages/agent-core/agent_core/remote/transport.py#L800-L817) |
| 4 | `RemoteWorkspace.write()` 只接受 `newline`，会丢 BOM / 原编码 / 末尾换行状态 | [workspace.py](file:///e:/VibeCoding/packages/agent-core/agent_core/remote/workspace.py#L196-L208) |
| 5 | 界面搜索汇总与预览标签没有连接名，远程命中点击会落到本机 `openFile` | [app.js](file:///e:/VibeCoding/packages/agent-core/agent_core/host/ui/app.js#L5204-L5245) |
| 6 | 远端没有检查点：批量替换不能像本机那样一键回滚 | `remote_save` 仅 `_backup_before_write` + 台账，无 `checkpoints.commit` |

### 0.3 既有范式（**不新造轮子**）

- **透明路由**：界面不判断本机/远端，端点内部换臂 —— 与 `/api/file` 的远端行为同源思路，但**不新增路由**。
- **不接收正文**（ADR-052）：预览与应用仍只收 `query` / `replacement` / `files` / `expectedHits`，正文由服务端重读重算。
- **两段式写**：预览不落盘；应用重新读盘并核对 `expectedHits`，不符 409。
- **先留底后写**：`_backup_before_write` 存不下就中止（与本地「快照失败则不落盘」同一条原则）。
- **审计只记元数据**：`remote.file` 固定字段集不扩，正文与 diff 只走响应。
- **能力不可用时如实降级**：`Capabilities` 已把 `python3` / `realpath` / `sha256` 的可用性显式化，缺什么就说清。

---

## 1. 范围

| 阶段 | 内容 | 风险 | 状态 |
|---|---|---|---|
| **A** | 契约定档：透明路由条件、降级口径、零新增路由/配置/事件；ADR-053 骨架 | 低 | ✅ |
| **B** | 远端搜索核心：`agent_core/remote/search.py`（候选发现 + 本地复核 + 远端替换计划）+ `looks_binary_bytes` | 中 | ✅ |
| **C** | 传输能力：`SSHTransport.grep_files` / `python_search`；`RemoteWorkspace.write` 保真参数 | 中 | ✅ |
| **D** | 宿主透明路由：`search_text` / `search_replace_preview` / `search_replace_apply` + `_search_files` 分支 + 协议说明 | 高 | ✅ |
| **E** | UI：远程标注、远端打开分支、只读禁用；测试 `tests/test_remote_search_replace.py` + 全量回归 | 中 | ✅ |
| **F** | 收口：ADR-053 + README M24 段 + `docs/M24-PLAN.md` §5 实测 | 中 | ✅ |

### 1.1 已定档的边界

1. **零新增依赖**：只增 Python stdlib 与原生 DOM（ADR-003）。
2. **零新增 HTTP 路由**：三条既有 `/api/search*` 原样复用；`host/server.py` 只确认异常映射覆盖远端错误，不注册新路径。
3. **零新增 config / `.env.example` 条目**：上限沿用 M23 的 `search_max_results` / `search_context_lines` / `replace_max_files`。
4. **零新增审计事件**：搜索与预览不写审计；应用逐文件写 `remote.file`（`action="save"`），`hits` 只进响应。
5. **本机模式不变**：远程分支以 `_is_remote_workspace()` 为唯一条件；关闭 `VIBE_REMOTE` 时行为与 M23 完全一致。
6. **候选发现只做筛选**：grep / 远端 python 的输出只用于缩小读取范围；命中行、列号、上下文、截断标记全部在本地复核时生成。
7. **顺序降级**：
   - 字面量查询 → `grep -rlF -I`（无 shell 能力时改用远端目录遍历 + 逐文件读，并如实标注 `truncated`）；
   - 正则查询 → 远端有 `python3` 时用一段内联脚本按 `re` 精确筛候选；无 `python3` 时退回 `grep -rlE`，并在响应里带 `degraded:"grep-e"`，说明「Python 专有正则语法可能漏检」。
8. **写回保真**：替换落盘沿用读回时的 `encoding` / `had_bom` / `newline` / `trailing_newline`；`TextDoc.render()` 负责还原。
9. **批量原子性**：先全量预检（读 + 匹配 + `expectedHits` 核对），全部通过才进入写阶段；写阶段任一文件失败 → 用内存中的 `oldBytes` 逐文件 best-effort 写回，并如实报告恢复结果。
10. **回退口径**：远端无检查点，批量替换**不支持一键回滚**；但逐文件已在本机留底，`backed_up` 如实置 `true`，界面提示「改动前的副本已留在本机」。`checkpointId` 返回空串。

### 明确不做（本轮）

- ❌ **远端检查点 / 一键回滚** —— 逐文件留底，回退走既有「连接级快照目录 + 远端改动面板」
- ❌ **`.gitignore` / 远端忽略文件解析** —— 沿用 `DEFAULT_IGNORED_DIRS` 固定忽略集
- ❌ **远端二进制 / 超大文件搜索或替换** —— 一律跳过（2 MiB / NUL 判定）
- ❌ **捕获组替换** —— 替换词仍按字面量写入（M23 语义不变）
- ❌ **跨连接批量替换** —— 只作用于当前活动连接的活动工作区
- ❌ **远端行内定位** —— 远程命中点击打开远端面板文件视图，不伪造本机编辑器跳行
- ❌ **新增审计事件 / 新增门控 / 新依赖 / 新 HTTP 路由**
- ❌ **Agent 工具的 `grep` / `edit_files` 语义变更**

---

## 2. 任务分解

> 通用约束（全程适用）：核心链路**零强制依赖**；`Config` 是 frozen dataclass，本轮不改配置；
> 新增函数不新增审计事件；**不配置/不切远端时行为与改造前一致**；正文与 diff 只走端点响应。

### A 契约（定档 + ADR 骨架）

| 子任务 | 内容 |
|---|---|
| A1 | 定档「透明路由」：`_is_remote_workspace()` 为真 → 三条端点走远端臂；否则原样走本机臂。响应在本机形状上**仅追加** `connection`（本机模式不出现该字段） |
| A2 | 定档「候选发现降级矩阵」：literal→`grep -F`；regex→`python3` 精确筛 / 无 python3 时 `grep -E` + `degraded` 标记；无 shell → 目录遍历 + 上限截断 |
| A3 | 定档「零新增审计」：搜索/预览不写；应用逐文件 `remote.file(action="save")`；`hits` 不进审计 |
| A4 | ADR-053 要点定档：透明路由、候选可降级、写回保真、逐文件留底、无批量回滚；正式条目 F 阶段补全 |

**验收**：口径写入本文件；未改任何运行时代码；`grep -rn "connection" protocol.py` 能看出仅追加语义。

---

### B 远端搜索核心（`agent_core/remote/search.py`，新建）

| 子任务 | 内容 |
|---|---|
| B1 | `tools/search.py` 抽出 `looks_binary_bytes(data: bytes) -> bool`（`> MAX_SCAN_BYTES` 或前 2048 字节含 NUL）；`looks_binary(path)` 改为调用它，**行为与返回值不变** |
| B2 | `remote/search.py::_read_for_search(workspace, rel)`：`workspace.read(rel, max_bytes=MAX_SCAN_BYTES)`；捕获 `RemoteError` / `OSError` → 返回 `None`（逐文件跳过，与本地 `OSError` 跳过同口径） |
| B3 | `remote/search.py::search_workspace(workspace, query, *, glob="", regex=False, case_sensitive=False, context_lines=2, max_results=200, max_candidates=2000)`：先 `compile_query`（非法/空 → 与本机同形状的 `ok:false`）；再按 A2 取候选；逐个本地复核（`split("\n")` + `finditer`，每文件 ≤ `MAX_FILE_HITS`、每行 ≤ 300 字符、上下文 0..5）；返回 `{ok, query, regex, files, filesScanned, hits, truncated, connection, degraded?}` |
| B4 | 远端不存在的路径 / 空查询 / 非法正则 → 与本机**逐字段同形**的失败结构，只多 `connection` |
| B5 | `remote/search.py::plan_remote_replace(workspace, rel, query, replacement, *, regex=False, case_sensitive=False)`：`workspace.read` → `looks_binary_bytes` 拒绝二进制 → `apply_replace_text` → `_diff`；返回 `{ok, path, changed, hits, added, removed, diff, oldText, newText, oldBytes, digest, encoding, had_bom, newline, trailingNewline, reason}`；无命中 / 超大 / 二进制 / 越界 → `ok:false + reason` |
| B6 | 纯计算：B 阶段不写远端、不发事件；`workspace.guard.check_read/check_write` 负责路径边界 |

**验收**：字面量/正则/大小写/glob/忽略目录/二进制/超大/候选截断/远端读失败九类分支均有可断言结果；结果字段与本机 `search_text` 对齐（仅多 `connection`）。

---

### C 传输与写回保真

| 子任务 | 内容 |
|---|---|
| C1 | `SSHTransport.grep_files(pattern, *, path, fixed=True, ignore_case=False, max_files=2000)`：`grep -rl -I` + `-F`/`-E` + 26 个 `--exclude-dir` + `-i`；rc=1 → `[]`，rc>1 → `_raise_remote_failure`；stdout 按行切、去重、封顶 `max_files`。**不改既有 `grep()`** |
| C2 | `SSHTransport.python_search(pattern, *, path, ignore_case=False, max_files=2000)`：`run(["python3","-c",_SEARCH_SCRIPT, base64(query), flags, max_files], cwd=path)`；脚本用 `os.walk` 剪 `DEFAULT_IGNORED_DIRS`、跳过 > 2 MiB 与含 NUL 文件、按 `re` 精确匹配，逐行打印相对路径；rc=1 视为无匹配，rc>1 报错。query 经 base64 传参，**不拼进脚本文本** |
| C3 | `RemoteWorkspace.write(rel, content, *, newline="\n", encoding="utf-8", had_bom=False, trailing_newline=None)`：用 `TextDoc(text=..., encoding=..., had_bom=..., newline=..., trailing_newline=...)` 渲染；三个新参数默认值保持既有调用行为不变 |
| C4 | `capabilities()` 复用：`python_version` 非空 → 走 `python_search`；`conn.executable` 为假 → 走 `find_files` 遍历降级 |

**验收**：`grep_files` 对 rc=1 返回空而不是异常；`python_search` 的 query 不能改变脚本结构（base64 断言）；`write` 传入 `had_bom=True` + CRLF 时字节保真；既有 `grep` 测试与远端保存测试全绿。

---

### D 宿主透明路由（`host/session.py`）

| 子任务 | 内容 |
|---|---|
| D1 | `search_text`：`_is_remote_workspace()` 为真 → `remote_sessions().require_workspace()` → `remote_search.search_workspace(...)`，上限与夹紧沿用现逻辑；结果追加 `connection`；`RemoteConfigError` 原样抛（400），`RemoteError` 原样抛（502） |
| D2 | `_search_files`：远程分支改用 `workspace.guard.check_write/relative` 校验（`../` → `SandboxViolation` 403），其余去重/上限逻辑共用 |
| D3 | `search_replace_preview`：远程分支逐文件 `plan_remote_replace`；响应形状与本机一致，追加 `connection` |
| D4 | `search_replace_apply`：保留 `BusyError`（409）与 `_ensure_write_enabled()`（400）；远程再校验 `conn.allow_write`（400，文案与 `remote_save` 一致）；全量预检（重读 + 命中数核对，不符 → `StaleFileError` 409）；写阶段逐文件 `_backup_before_write` → `workspace.write`（保真参数）→ 回读 sha256 → `sessions.note_change(ChangeEntry)` → `_remote_file_audit("save", ...)` → 发布 `REMOTE_EDIT(strategy="replace", diff)`；最后 `_publish_remote_state()` |
| D5 | 写阶段失败：用预检时留在内存的 `oldBytes` 逐文件写回（best-effort），收集 `restored[]` / `failed[]`，抛 `RemoteError`，文案列出「已恢复 / 未恢复」文件；**绝不静默** |
| D6 | 响应：本机分支不变；远程分支 `checkpointId=""`、`backedUp:true`、`checkpoint:false`，`notice` 明说「远端不支持检查点回滚，改动前副本已留在本机」 |
| D7 | `host/protocol.py`：在既有三条 `/api/search*` 契约行补「远端工作区透明路由 / 响应追加 connection / 远端无检查点」说明，**不新增行、不新增路由** |
| D8 | `host/server.py`：核对中央异常映射已覆盖 `RemoteConfigError`→400、`RemoteError`→502；若缺口只在 remote 前缀分支，则把映射提到共用入口，**不新增路由** |

**验收**：远程工作区下 `GET /api/search` 返回远端命中；预览不写远端；应用后远端内容变化且台账/审计各一条；命中数不符 409 且远端零改动；`allow_write=off` 400；越界 403；运行中 409；中途失败能报告恢复结果。

---

### E UI + 测试

| 子任务 | 内容 |
|---|---|
| E1 | `app.js`：`renderSearchResults` 在 `data.connection` 存在时，汇总行加 `远程 <连接名>` 徽标；命中点击分支到 `remoteOpenFile(file.path)`（远端面板），本机仍 `openFile(path, null, hit.line)`；点击提示文案区分「远端打开」 |
| E2 | `openReplacePreviewTab`：`data.connection` 存在时标签头加连接名与「远端」徽标；`allow_write=off` 时禁用「应用替换」并显示原因；成功提示改为「远端已替换 N 个文件，副本留在本机」 |
| E3 | `styles.css`：复用 `chip` / `search-summary`，只加 `.search-remote-badge` 一个小类；`index.html` 不动 |
| E4 | 新建 `packages/agent-core/tests/test_remote_search_replace.py`：`FakeSearchTransport`（实现 `capabilities`/`read_bytes`/`write_bytes`/`exists`/`list_dir`/`realpath`/`grep_files`/`python_search`/`delete_file`）+ `_HostCase` 同款 host 脚手架（`port=0` + `transport_for` patch） |
| E5 | `RemoteSearchCoreTests`（约 9 例）：字面量 / 正则 / 大小写 / glob / 忽略目录 / 二进制 / 超大跳过 / 非法正则 / 候选截断与 `degraded` |
| E6 | `RemoteReplaceTests`（约 5 例）：只替换匹配段 / 替换词字面量 / BOM+CRLF 保真 / 无命中 / 越界拒绝 |
| E7 | `RemoteEndpointTests`（约 8 例）：搜索带 `connection` / 预览不写 / 应用成功（留底 + `remote.file` + `REMOTE_EDIT`） / 命中数不符 409 / 应用后远端零改动 / `allow_write=off` 400 / 越界 403 / 中途写失败回滚报告 |
| E8 | 全量回归三包，记录实测；确认 `test_chain_compat` 在零新增事件下仍绿；`node --check` 脚本与 `.mjs` 双模式 |

**验收**：新增约 22 例全绿；远程分支与降级分支都有断言；全量回归无回退；`.mjs` 双模式通过。

---

### F 收口

| 子任务 | 内容 |
|---|---|
| F1 | `docs/ARCHITECTURE.md` 补 ADR-053，演进路线推进到 M24 |
| F2 | `README.md` 新增「M24 远端搜索替换」能力段；文档列表补 `docs/M24-PLAN.md` |
| F3 | 复制本文件为 `docs/M24-PLAN.md`，§5 填实测记录与偏差说明 |
| F4 | 交付物清单核对 |

---

## 3. DoD（完成定义）

1. A–F 全部落地，每阶段有测试或命令证据。
2. 远端工作区下三条搜索端点可用，界面行为与本机一致（同一搜索框、同一预览标签）。
3. 本机模式逐字节不变：未设 `remote_workspace` 时响应不含 `connection`，既有 35 例 M23 测试全绿。
4. 候选发现降级可见：无 `python3` 时响应带 `degraded:"grep-e"`，UI 有提示。
5. 搜索跳过忽略目录、二进制、> 2 MiB 文件；命中按文件分组并带行列号。
6. 预览不写远端、不写审计；应用前后 diff 与增删计数一致。
7. 应用前重读并核对 `expectedHits`，不符 → 409 且远端零改动。
8. 落盘逐文件留底（`backed_up=true`），审计只写 `remote.file`，**零新增事件/字段**；治理链回归全绿。
9. 中途写失败能 best-effort 恢复并如实报告「已恢复 / 未恢复」清单。
10. `allow_write=off` 400、越界 403、运行中 409、超文件数 400 均有端点断言。
11. `node --check` 脚本与 `.mjs` 双模式通过。
12. ADR-053、README、`docs/M24-PLAN.md` §5 三处同步。

---

## 4. 执行顺序与命令

| 顺序 | 阶段 | 回归命令（在 `packages/agent-core` 下） |
|---|---|---|
| 1 | A 契约 | 无需运行；口径写入本文件 |
| 2 | B + C 核心 | `python -m unittest tests.test_remote_search_replace.RemoteSearchCoreTests tests.test_remote_search_replace.RemoteReplaceTests -v` |
| 3 | D 宿主路由 | `python -m unittest tests.test_remote_search_replace.RemoteEndpointTests -v` |
| 4 | E UI | `node --check agent_core/host/ui/app.js`；复制为 `.mjs` 再查 |
| 5 | E 测试 | `python -m unittest tests.test_remote_search_replace -v` |
| 6 | F 收口 | `python -m unittest discover -s tests -t .`；`apps/server` 同命令；`apps/desktop` `node --test tests\*.test.js` |

---

## 5. 落地记录（实测）

> 2026-11-17 交付。以下计数均为本机实跑结果。

### 5.1 分阶段结果

| 阶段 | 结果 | 证据 |
|---|---|---|
| A | ✅ | 透明路由 / 降级矩阵 / 零新增事件口径写入本文件；未改 config、`.env.example` 与路由表 |
| B | ✅ | 新增 `agent_core/remote/search.py`（`search_workspace` / `plan_remote_replace`）；`looks_binary_bytes` 抽出后 `looks_binary` 行为不变 |
| C | ✅ | `SSHTransport.grep_files` / `python_search`（查询词 base64 走 argv）；`RemoteWorkspace.write` 增加 `encoding` / `had_bom` / `trailing_newline` |
| D | ✅ | `search_text` / `_search_files` / `search_replace_preview` / `search_replace_apply` 四处分叉；`server.py` 补 `RemoteError` 与 `AgentError` 映射；`protocol.py` 三条契约行补远端语义 |
| E | ✅ | `tests/test_remote_search_replace.py` **20 例**全绿；`app.js` 远程徽标 / 远端打开 / 只读禁用；`node --check` 与 `.mjs` 双模式通过 |
| F | ✅ | ADR-053、README M24 段、本文件 §5 |

### 5.2 全量回归

| 包 | 结果 | 基线 |
|---|---|---|
| `packages/agent-core` | **1892 passed / 3 skipped** | 1872 passed / 3 skipped（+20 新增） |
| `apps/server` | **459 passed / 25 skipped** | 459 passed / 25 skipped |
| `apps/desktop` | **16 passed** | 16 passed |
| `tests.test_search_replace`（M23 本机） | **35 passed** | 35 passed（零回退） |
| `agent_core/host/ui/app.js` | `node --check` + `.mjs` 双模式通过 | — |

### 5.3 偏差说明

1. **无 shell 降级未实现**：方案原写「`allow_shell=off` 时用 `find_files` 遍历」。实测
   `list_dir` 本身也走 `run`，没有 shell 就没有任何远端目录能力；宿主既有的
   `/api/remote/file` 读文件同样不校验 `allow_shell`。因此 M24 与既有远端端点保持一致，
   不额外引入一条无效降级分支。
2. **中途失败的状态码**：写阶段失败在宿主重新包装为 `RemoteError(kind="remote")`，
   因此回 400 而不是 502；错误正文包含「已恢复 / 未恢复」清单。链路级错误仍由
   `_remote_error_status` 回 502。
3. **`filesScanned` 口径**：远端只统计「候选文件里真正读成功」的数量，
   不是整棵树的文件数 —— 后者需要额外全树遍历，代价与收益不匹配。
4. **正则无 python3 降级**：`degraded:"grep-e"` 是**显式**标记，界面会提示
   「远端无 python3，正则可能漏检」；不静默假装完整。
5. **远端命中不跳行**：远端面板没有行内定位能力，点击命中只打开文件视图，
   不伪造行号；本机仍走 M23 的 `openFile(path, null, line)`。

---

## 6. 风险与应对

| 风险 | 应对 |
|---|---|
| grep 与 Python 正则语义不一致导致漏检 | 字面量走 `-F`；正则优先远端 `python3` 精确筛；无 python3 才降级 `-E` 并在响应显式 `degraded` |
| 远端大仓库逐文件读太慢 | 先用 grep/python 缩候选；`max_candidates` 封顶并回 `truncated`；超大文件直接跳过 |
| 预览与应用之间远端文件被改（TOCTOU） | 应用前重读并核对 `expectedHits`；不符 409，零改动 |
| 批量写中途网络/磁盘失败导致半写 | 全量预检后才写；失败用内存 `oldBytes` best-effort 写回并如实报告 |
| BOM / CRLF / 末尾换行被写坏 | `write()` 新增保真参数，落盘用读回的原值渲染；测试断言字节级一致 |
| 远端写把正文带进审计 | 只写 `remote.file` 既有字段；`hits` 只进响应；治理链回归兜底 |
| 远端只读连接被误写 | `_ensure_write_enabled()` + `conn.allow_write` 双闸；端点断言 400 |
| 路径越界（软链逃逸） | 复用 `RemotePathGuard` + `_assert_realpath_inside`；预览阶段即 403 |
| 界面把远程命中当本机文件打开 | `data.connection` 分支到 `remoteOpenFile`，并加「远程」徽标 |
| 远端无检查点被误认为可回滚 | 响应 `checkpoint:false` + `checkpointId=""`；文案明确「副本留在本机」 |

---

## 7. 验证方式（端到端）

1. **本机不回退**：不设远端，执行 M23 的搜索/预览/应用三连，响应无 `connection`，35 例既有测试全绿。
2. **远端只读搜索**：连接一条远端工作区，搜索一个已知字符串 → 结果带 `connection` 与正确行列；点击命中打开远端面板。
3. **远端预览不写**：预览后 `sha256` 与远端原文件一致；应用后内容变化、台账新增、审计各一条。
4. **冲突与只读**：预览后手工改远端文件再应用 → 409；`allow_write=off` 连接 → 400。
5. **降级可见**：模拟无 `python3` 的 capabilities → 正则搜索响应带 `degraded:"grep-e"`，界面有提示。
6. **全量回归**：三包命令与 §5.2 基线对齐。
