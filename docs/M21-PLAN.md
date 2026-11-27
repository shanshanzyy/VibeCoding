# M21 里程碑：Git 冲突解决与提交历史 —— 三方冲突视图 / 逐块取舍 / 提交列表与详情

| 项 | 内容 |
|---|---|
| 版本 | v1.0（2026-11-16） |
| 前置 | M0–M20 已交付。开工基线（M20 收尾实测）：`packages/agent-core` **1755 passed / 3 skipped / 196 subtests**；`apps/server` **434 passed / 25 skipped / 688 subtests**；`apps/desktop` **16 passed** |
| 定位 | 把 Git 面板从「看改动 + 提交 + 推拉」推进到**可读历史、可解冲突**：提交列表与提交详情只读可查；冲突文件给出三方内容、逐块取舍，并由服务端安全重组后暂存 |
| 上游文档 | `docs/ARCHITECTURE.md`（ADR-003 零依赖 / ADR-006 审计只记元数据 / ADR-011 用户本人动作 / ADR-014 只连本机 / ADR-028 Git 写操作=用户动作）、`docs/M19-PLAN.md`（安全写路径范式）、`docs/M20-PLAN.md`（本文档模板） |
| 编号说明 | ADR 已到 **ADR-049** → 本里程碑新增 **ADR-050（冲突解决只在冲突文件内重组文本；历史只读）** |
| 规模估算 | 不写工期；按 A→F 顺序交付，每阶段独立可回归、可验收 |
| 已定档的范围决策 | ① 冲突解决**只处理当前处于冲突状态的文件**，服务端重新读取工作区标记并解析，**绝不信任前端回传正文**；② 手工解决只做「标记已解决」= 校验无冲突标记后 `git add`，服务端不生成正文；③ 提交历史与提交详情**全部只读、不写审计**；④ 新增恰好两个审计事件 `git.conflict.resolve` / `git.conflict.stage`，只记路径指纹与计数；⑤ **不做** merge / rebase / cherry-pick / abort，不自动合并 |

---

## 0. 调研结论：Git 已有什么、M21 补什么

### 0.1 已落地可复用（**本轮一律复用、不改语义**）

| 能力 | 位置 | 本轮怎么用 |
|---|---|---|
| 固定 argv + `shell=False` + `scrub_env()` 的 git 调用 | `agent_core/gitinfo.py` `_git()` | 历史、详情、冲突解决全部走同一入口，不新写子进程封装 |
| 冲突识别与冲突清单 | `gitinfo.status()` 的 `_CONFLICT_CODES` / `conflicts`、`gitinfo.unmerged()` | 冲突详情与解决前先确认「确实在冲突状态」，不做猜测 |
| diff 截断与增删统计 | `gitinfo.diff()` `_MAX_OUTPUT` / `_summarize()` | 提交详情的 patch 截断沿用同一口径 |
| 最近提交短摘要 | `gitinfo.log()`（`short + subject`，上限 50） | 不改其语义；新增独立的 `history()` / `show()`，避免影响「生成提交信息」 |
| 会话写校验与运行中守卫 | `host/session.py` `_git_guard_idle()` / `_git_rel_paths()` | 冲突解决与标记已解决照抄：运行中 409、越界/敏感/`.vibe` 400 |
| 破坏性动作前置检查点 | `host/session.py` `git_discard()` + `agent.checkpoints.begin()/commit()` | 冲突解决覆盖文件前落检查点，可从「回滚」面板找回 |
| 安全落盘事务 | `host/session.py` `lsp_rename_apply()` + `EditTransaction` / `ctx.snapshot_before()` | 冲突重组结果用整文件 `add_overwrite` 提交，失败可回滚 |
| diff 标签与统一 diff 渲染 | `host/ui/app.js` `openDiffTab()` / `renderDiff()` | 提交详情直接复用同一标签与渲染器，不新造代码查看器 |
| 面板注册范式 | `host/ui/index.html` `data-body="git"` + `PANEL_TITLES` + `switchPanel` | 只在既有 Git 面板内加分节，不新增活动栏入口 |
| 真仓库测试夹具 | `tests/test_gitinfo.py` / `tests/test_git_write.py` | 冲突与历史测试沿用临时仓库、`file://` 远端、无网络 |

### 0.2 本轮真正的缺口（**均有代码证据**）

| # | 缺口 | 证据 |
|---|---|---|
| 1 | **冲突只有一行提示，没有内容**：界面只显示「需在终端解决冲突」，解决动作被禁用 | [app.js](file:///e:/VibeCoding/packages/agent-core/agent_core/host/ui/app.js#L5588) `git-conflict-hint`；冲突行不渲染 stage/unstage 按钮 |
| 2 | **没有冲突解决写路径**：端点表只有 status/branches/diff/stage/unstage/discard/commit/push/pull/branch | [protocol.py](file:///e:/VibeCoding/packages/agent-core/agent_core/host/protocol.py#L92-L102) 无 conflict 端点 |
| 3 | **没有冲突标记解析与重组**：`gitinfo` 只汇总冲突路径，不读文件、不解析 `<<<<<<<`/`=======`/`>>>>>>>`/`|||||||` | [gitinfo.py](file:///e:/VibeCoding/packages/agent-core/agent_core/gitinfo.py#L207-L230) 仅路径清单 |
| 4 | **没有提交历史端点**：`log()` 只服务「生成提交信息」，最多 50 条且只回 `short + subject` | [gitinfo.py](file:///e:/VibeCoding/packages/agent-core/agent_core/gitinfo.py#L350-L370)；无 `/api/git/log` |
| 5 | **没有提交详情**：无作者/时间/父提交/文件清单/逐文件增删/补丁 | `gitinfo` 无 `show` / `numstat` / `name-status` 调用 |
| 6 | **没有分页与路径历史**：`log()` 无 `skip`、无 `path`、无 `hasMore` | [gitinfo.py](file:///e:/VibeCoding/packages/agent-core/agent_core/gitinfo.py#L350-L370) 仅 `limit` |
| 7 | **Git 面板无历史区**：提交条之后直接结束 | [index.html](file:///e:/VibeCoding/packages/agent-core/agent_core/host/ui/index.html#L187-L217) `data-body="git"` 无历史容器 |

### 0.3 既有范式（**不新造轮子**）

- **不可用就如实降级**：非仓库 / unborn HEAD 回 `available:false` 或 `commits:[]`，不是 500。
- **只读不写审计**：历史、详情、冲突预览都不 `audit.record`，与 status/diff 同口径。
- **写操作=用户本人动作**：冲突解决与标记已解决只由界面按钮触发，不进 Agent 工具面、不进审批浮层（ADR-011/028）。
- **落盘必须可回滚**：覆盖冲突文件前落检查点，写入走 `EditTransaction`。
- **上限与截断显式**：所有文本都有字符上限，超限回 `truncated:true`，不静默丢数据。
- **零依赖、零构建**：仍是自写 stdlib；前端纯 DOM，`node --check` 必须通过。
- **审计只记元数据**：路径只记指纹，正文/补丁/提交信息一个字符都不进审计（ADR-006）。

---

## 1. 范围

| 阶段 | 内容 | 风险 | 状态 |
|---|---|---|---|
| **A** | 契约：config 三字段 + `.env.example`；两个审计事件先定档；ADR-050 骨架 | 低 | ✅ |
| **B** | gitinfo 只读层：冲突标记解析 / 冲突详情 / 历史分页 / 提交详情 / 修订号校验 | 中 | ✅ |
| **C** | 宿主只读端点：冲突详情、历史列表、提交详情 + 协议文档 | 中 | ✅ |
| **D** | 冲突写路径：逐块重组 + 安全落盘 + 暂存；手动标记已解决；审计治理登记 | 高 | ✅ |
| **E** | UI：Git 面板冲突区与历史区；冲突解决标签；提交详情标签 | 中 | ✅ |
| **F** | 测试与收口：两个新测试文件 + 全量回归 + ADR-050 + README + §5 实测 | 中 | ✅ |

### 1.1 已定档的边界

1. **零新增依赖**：仍用固定 argv 调本机 `git`；前端零第三方库、零构建（ADR-003）。
2. **冲突解决只处理冲突文件**：文件必须出现在 `status.conflicts` / `unmerged()` 中，否则 400。
3. **服务端重解析**：前端只提交「每个冲突块选当前/对方/两者」，正文由服务端重新读取工作区文件后重组；不接收整段替换文本。
4. **手工解决只暂存**：`git.conflict.stage` 先检查文件是否仍有冲突标记；有标记一律 409，不替用户「猜着删」。
5. **写路径仍受三条约束**：运行中 409、`PathGuard.check_write` 校验、落盘前检查点 + `EditTransaction`。
6. **只读端点零审计**：`/api/git/conflict`、`/api/git/log`、`/api/git/show` 不写事件、不改工具清单。
7. **新增恰好两个审计事件**：`git.conflict.resolve` / `git.conflict.stage`；只记 `path_digest / blocks / ours / theirs / both / markers / checkpoint_id / ok` 这类指纹与整数，**不记文件正文、不记冲突内容**。
8. **不改变既有 Git 行为**：status/diff/branches/stage/unstage/discard/commit/push/pull/branch 的请求与响应形状不变；`log()` 仍只服务提交信息生成。
9. **处处有上限**：历史每页 1..500（默认 50）、冲突文件 4 KiB..1 MiB（默认 200 KiB）、提交补丁 4 KiB..1 MiB（默认 400 KiB）；超限回 `truncated`。
10. **前端纪律**：只加 `data-body="git"` 内部 DOM + `app.js` 渲染函数 + `styles.css`；文案中文；`node --check` 同时做脚本与 `.mjs` 模块语法检查（M20 教训）。

### 明确不做（本轮）

- ❌ **merge / rebase / cherry-pick / revert / abort** —— 只解决已经产生的冲突，不发起或中止合并
- ❌ **自动合并 / 自动选边** —— 每个冲突块必须由用户明确选择
- ❌ **三方合并编辑器（像 IDE 那样的三列联动编辑）** —— 只做块级预览 + 取舍，手动精修交给既有文件编辑器
- ❌ **提交的撤销 / revert / reset / amend** —— 历史只读
- ❌ **blame / 逐行历史 / 文件重命名追踪** —— 本轮只做提交列表、提交详情与可选路径过滤
- ❌ **Git 图形化提交树 / 分支拓扑图** —— 列表 + 详情足够
- ❌ **Agent 工具或审批通道** —— 只服务用户本人界面（ADR-011/028）
- ❌ **远端 Git 服务 / 托管平台 API** —— 仍只操作本机仓库（ADR-014）

---

## 2. 任务分解

> 通用约束（全程适用）：核心链路**零强制依赖**；`Config` 是 frozen dataclass，改字段用 `replace()`；
> 审计调用点写事件名字面量；**不配置时行为与改造前一致**；文件正文与补丁只走端点响应，不进审计/事件。

### A 契约（config + 环境变量 + 事件定档）

| 子任务 | 内容 |
|---|---|
| A1 | `config.py` 新增三字段：`git_history_limit: int = 50`（`VIBE_GIT_HISTORY_LIMIT`，夹紧 1..500）、`git_conflict_chars: int = 200_000`（`VIBE_GIT_CONFLICT_CHARS`，夹紧 4_096..1_000_000）、`git_commit_chars: int = 400_000`（`VIBE_GIT_COMMIT_CHARS`，夹紧 4_096..1_000_000）；`load()` 全部接线并夹紧 |
| A2 | `packages/agent-core/.env.example`：在 Git 相关小节登记三项，写清默认值、范围，以及「只影响历史分页、冲突预览、提交补丁长度，不影响 git 行为」 |
| A3 | 两个审计事件先定档：`git.conflict.resolve` / `git.conflict.stage`。**治理面登记推迟到 D 阶段**与 `audit.record` 调用点同批落地 —— 治理词表不允许「有 Rule 但源码无调用点」的死规则（`apps/server/tests/test_chain_compat.py` 会直接判红） |
| A4 | ADR-050 要点先定档：冲突解决只在冲突文件内重组文本 + 历史只读 + 两个新事件；正式条目在 F 阶段补全 |

**验收**：未设新环境变量时三项取默认值且夹紧生效；`Git` 既有端点行为不变；`git_history_limit=1` 时分页仍可用。

**红线核对**：新增依赖为零；新增写盘路径为零；新增审计事件恰好两个且只存元数据。

---

### B gitinfo 只读层（冲突 / 历史 / 详情）

| 子任务 | 内容 |
|---|---|
| B1 | `valid_revision(ref)`：接受 `HEAD`、`HEAD~N`、`HEAD^N`、合法 refname、4..40 位十六进制提交号；拒绝空白、前导 `-`、`..`、`@{`、`\`、`//`、超 200 字符。供 `/api/git/show` 与历史 `ref` 参数使用 |
| B2 | `parse_conflict_markers(text)`：逐行扫描，支持普通合并标记（`<<<<<<<` / `=======` / `>>>>>>>`）与 diff3（额外 `||||||| base`）；输出 `blocks[{index, startLine, endLine, ours, theirs, base, oursLabel, theirsLabel, baseLabel, markersComplete}]`；块内文本原样保留（含行尾）；未闭合 / 嵌套错乱回 `{ok:false, reason}`，不猜 |
| B3 | `markers_left(text)`：统计剩余冲突标记行数（四类标记），供「标记已解决」前置校验 |
| B4 | `conflict_detail(root, rel, max_chars)`：先确认路径在 `unmerged()`；读取工作区文件（UTF-8，含 NUL 视为二进制并回不可自动解决）；按 `max_chars` 截断并回 `truncated`；附带 `operation`（merge / rebase / cherry-pick / revert / 空，基于 `.git` 下 `MERGE_HEAD` / `rebase-merge` / `rebase-apply` / `CHERRY_PICK_HEAD` / `REVERT_HEAD` 的存在性）与 `stages:{base,ours,theirs}`（`git cat-file -e :1:<rel>` 等，判断删除/修改冲突） |
| B5 | `resolve_conflict_text(text, choices)`：`choices` 每项只能是 `ours` / `theirs` / `both`；长度必须等于块数；逐块替换为对应文本（`both` = 当前内容在前、对方内容在后），块外文本原样保留；重组后再次 `markers_left`，非零则拒绝；回 `{ok, text, counts:{ours,theirs,both}}` |
| B6 | `history(root, limit, skip, path=None, ref="HEAD")`：`git log --no-color --date=iso-strict --pretty=format:%H%x1f%h%x1f%an%x1f%ae%x1f%ad%x1f%P%x1f%D%x1f%s -n limit+1 --skip skip [-- path]`；用 `%x1f` 分隔字段，避免提交标题里的空格/制表符破坏解析；回 `commits[{hash, short, author, email, date, parents[], refs[], subject}]`、`hasMore`、`nextSkip`；unborn HEAD 回空列表 |
| B7 | `show(root, ref, max_chars)`：多次只读调用 —— `git show -s --format=...` 取提交元数据与完整 message；`git show --name-status --format=` 取文件状态；`git show --numstat --format=` 取逐文件增删（二进制为 `-`/`-`）；`git show --no-color --no-ext-diff --format=` 取补丁并按 `max_chars` 截断。回 `{commit, files[{path, oldPath, status, added, removed, binary}], patch, truncated, added, removed}` |
| B8 | 所有新函数统一「非仓库 / 无提交 / git 失败」不抛异常，沿用 `available:false + reason` 或空集合；不新增任何写操作 |

**验收**：普通与 diff3 两种冲突都能解析；`both` 组合顺序稳定；历史 `limit+1` 分页正确；提交详情文件清单与 patch 自洽；非法修订号被拒。

**红线核对**：全部只读；不写文件、不发事件、不改工具清单。

---

### C 宿主只读端点（冲突详情 / 历史 / 提交详情）

| 子任务 | 内容 |
|---|---|
| C1 | `Session.git_conflict_detail(path)`：`paths.check_read` 校验 → 转相对路径 → 确认在 `unmerged()` → 调 `gitinfo.conflict_detail` 并按 `git_conflict_chars` 截断；非冲突文件 `ValueError`（400）；二进制回 `{available:true, solvable:false, reason}` |
| C2 | `Session.git_history(limit=None, skip=0, path=None, ref="HEAD")`：`limit` 取 `config.git_history_limit` 并夹紧 1..500；`skip` 必须为非负整数；`path` 有值时走 `check_read`；`ref` 走 `valid_revision`（非法 400）；调 `gitinfo.history` |
| C3 | `Session.git_show(ref)`：`valid_revision` 校验；调 `gitinfo.show` 并按 `git_commit_chars` 截断；未知提交回 `ok:false/reason`，端点转 404 |
| C4 | `server.py` 新增三条 GET 路由：`/api/git/conflict?path=`、`/api/git/log?limit=&skip=&path=&ref=`、`/api/git/show?ref=`；查询参数逐个显式解析，非法值 400；三条都**不写审计** |
| C5 | `host/protocol.py` Git 端点表补三行，写清只读、上限、非仓库/未知修订/二进制冲突的降级语义 |

**验收**：非仓库时三条端点都如实降级；未知修订 404；越界路径 400；历史分页与提交详情在浏览器可直接取到。

**红线核对**：不落盘；不新增外发；不写审计；不新增 Agent 工具。

---

### D 冲突写路径（逐块重组 / 手动标记）

| 子任务 | 内容 |
|---|---|
| D1 | `Session.git_conflict_resolve(path, choices)`：`_git_guard_idle("解决冲突")` → `_git_rel_paths([path])` 写校验 → 重读文件并 `parse_conflict_markers` → 校验 `choices` 长度/取值 → `resolve_conflict_text` 重组 → `checkpoints.begin()` + `ctx.snapshot_before(abs, rel)` → `EditTransaction.add_overwrite(abs, new_text, overwrite=True)` 提交 → `ctx.record_change` → `gitinfo.stage(root, [rel])` 暂存 → 审计 `git.conflict.resolve` |
| D2 | `Session.git_conflict_stage(path)`：`_git_guard_idle("标记已解决")` → 写校验 → 确认在冲突清单 → 读取文件并 `markers_left`；>0 则 `ValueError`/409 并回「还有 N 处冲突标记」；为 0 才 `gitinfo.stage(root, [rel])` → 审计 `git.conflict.stage` |
| D3 | **审计治理登记（与 D1/D2 同批）**：`governance/vocabulary.py` 两条 `Rule`、`apps/server/vibe_server/redaction.py` 两条策略、`apps/server/tests/test_chain_compat.py` 两条期望；字段集合三处完全一致 |
| D4 | **审计字段**：`git.conflict.resolve` = `path_digest / blocks / ours / theirs / both / checkpoint_id / ok`；`git.conflict.stage` = `path_digest / markers / ok`。**不记正文、不记块内容、不记提交信息** |
| D5 | **失败面**：`EditTransaction` 失败整批回滚并记 `ok=false`；`git add` 失败保留已写文件但在响应里明确「文件已写入、暂存失败」；检查点失败则本次解决不执行（与 discard 同一失效安全哲学） |
| D6 | `server.py` 新增两条 POST 路由：`/api/git/conflict/resolve` `{path, choices[]}`、`/api/git/conflict/stage` `{path}`；复用 `_handle_git_write` 的状态码语义（400/409/200 + 最新 status 快照）；成功响应额外带 `{blocks, counts, checkpointId}` 或 `{markers:0}` |

**验收**：只处理冲突文件；`choices` 长度不符或取值非法 400；解决后文件无标记且已暂存；手动标记在仍有标记时 409；审计查不到文件正文；运行中 409；`.vibe`/越界/敏感路径 400。

**红线核对**：不发起 merge/rebase；不执行外部命令；落盘只走事务与检查点；新增审计事件恰好两个且只存元数据。

---

### E UI（Git 面板：冲突区 + 历史区）

| 子任务 | 内容 |
|---|---|
| E1 | `index.html` 的 `data-body="git"` 内新增两块：`#git-conflicts`（仅在 `conflicts.length > 0` 时显示）与 `#git-history`（提交列表 + 加载更多 + 空历史提示）；`PANEL_TITLES` 与 `switchPanel` 不改（Git 面板已存在），`refreshGit()` 追加历史加载 |
| E2 | **冲突行**：不再禁用到底 —— 冲突文件行右侧给「解决冲突」按钮；保留状态码与路径；点击调 `GET /api/git/conflict` 并打开 `conflict:<path>` 标签 |
| E3 | **冲突解决标签**：顶部显示 `operation` 与文件路径；逐块渲染「当前（ours）/ 对方（theirs）/ 基准（base，若有）」只读代码块 + 三选一控件（当前 / 对方 / 两者）；提供「全部当前 / 全部对方 / 全部两者」；底部「应用并暂存」与「在编辑器中手动解决」 |
| E4 | **手动解决**：点「在编辑器中手动解决」打开既有文件标签；保存后回到冲突区点「标记已解决」，服务端有标记则 409 并在 toast 显示剩余标记数 |
| E5 | **历史区**：渲染 `短哈希 · 标题 · 作者 · 时间`；`hasMore` 时显示「加载更多」；unborn 显示「还没有任何提交」；点击提交调 `GET /api/git/show` 打开 `diff:commit:<hash>` 标签 |
| E6 | **提交详情标签**：元数据（作者/时间/父提交/引用）+ 文件清单（状态 + `+n/-n`）+ 用既有 `renderDiff()` 渲染补丁；`truncated` 时显示「补丁已截断」提示；不新增第三方渲染器 |
| E7 | **刷新与门控**：解决成功、提交成功、切回 Git 面板时刷新 status + 历史；非仓库时冲突区与历史区整体隐藏；无自动轮询 |
| E8 | **前端语法**：`node --check agent_core/host/ui/app.js`；再复制为 `.mjs` 跑一次模块语法检查（防 M20 那类重复声明导致整文件解析失败） |

**验收**：`node --check` 两种模式都通过；冲突区只在有冲突时出现；逐块选择与批量选择结果一致；历史分页可加载；提交详情补丁可读；所有失败路径有中文提示。

**红线核对**：零依赖、零构建；不新增请求域名；不做自动轮询；不把文件正文写进 localStorage。

---

### F 测试与收口

| 子任务 | 内容 |
|---|---|
| F1 | 新建 `packages/agent-core/tests/test_git_conflict.py`：`ConflictParseTests`（6）/ `ConflictResolveTests`（8）/ `ConflictHttpTests`（5），约 19 个用例；用临时真仓库构造 `git merge` 冲突 |
| F2 | 新建 `packages/agent-core/tests/test_git_history.py`：`HistoryTests`（7）/ `ShowTests`（6）/ `HistoryHttpTests`（5），约 18 个用例；覆盖分页、unborn、路径过滤、非法修订、补丁截断 |
| F3 | 治理面：`apps/server/tests/test_chain_compat.py` 新增两条事件期望，字段集合与 `vocabulary.py` / `redaction.py` 完全一致 |
| F4 | 全量回归：`packages/agent-core`、`apps/server`、`apps/desktop` 按既有命令跑，记录实测计数 |
| F5 | 文档：`docs/ARCHITECTURE.md` 补 ADR-050；`README.md` 补 Git 历史与冲突解决能力、三项环境变量；`docs/M21-PLAN.md` 的 §5 填实测记录与偏差 |

**验收**：新增测试全绿、全量回归无回退；ADR/README/实现三者一致；审计链兼容测试通过。

---

## 3. DoD（完成定义）

1. A–F 六阶段全部落地，每阶段验收项有测试或命令证据。
2. 非仓库 / unborn HEAD / 无冲突时，新端点都如实降级，不抛 500。
3. 冲突解决只接受冲突文件；`choices` 长度与取值严格校验；服务端绝不接收整段替换正文。
4. 解决后文件无冲突标记、已暂存；写入前有检查点，事务失败可回滚；运行中一律 409。
5. 手动标记已解决在仍有标记时拒绝，并回明确数量；不会替用户删除标记。
6. 提交历史与提交详情只读，不写审计、不改工具清单；分页与路径过滤可用。
7. 两个审计事件的字段集合在源码调用点、`vocabulary.py`、`redaction.py`、`test_chain_compat.py` 四处一致，且不含正文。
8. 所有上限可配且夹紧；超限显式回 `truncated`。
9. `node --check` 脚本与 `.mjs` 模块两种模式都通过。
10. 文档同步：ADR-050、README、`docs/M21-PLAN.md` §5 实测记录。

---

## 4. 执行顺序与命令

| 顺序 | 阶段 | 回归命令 |
|---|---|---|
| 1 | A 契约 | `python -m unittest tests.test_git_history.ConfigGitLimitsTests -v`（`packages/agent-core`） |
| 2 | B gitinfo 只读层 | `python -m unittest tests.test_git_conflict tests.test_git_history -v`（`packages/agent-core`） |
| 3 | C 宿主只读端点 | `python -m unittest tests.test_git_history.HistoryEndpointTests tests.test_git_conflict.ConflictEndpointTests -v` |
| 4 | D 冲突写路径 | `python -m unittest tests.test_git_conflict tests.test_git_write -v`（`packages/agent-core`）；`python -m unittest tests.test_chain_compat -v`（`apps/server`） |
| 5 | E UI | `node --check agent_core/host/ui/app.js`；复制为 `.mjs` 后再 `node --check` |
| 6 | F 收口 | `python -m unittest discover -s tests -t .`（`packages/agent-core`、`apps/server`）；`node --test tests\*.test.js`（`apps/desktop`） |

---

## 5. 落地记录（M21 实测）

### 5.1 分阶段实测

| 阶段 | 实测内容 | 结果 |
|---|---|---|
| A | `Config.load()` 三字段默认值与环境夹紧（`test_git_history.ConfigGitLimitsTests`） | 通过：默认 50 / 200000 / 400000；`9999→500`、`1→4096`、`9999999→1000000` |
| B | 标记解析 / 逐块重组 / 冲突详情 / 历史分页 / 提交详情 / 修订号校验 | 通过：`test_git_conflict` + `test_git_history` 共 47 项 |
| C | 三条只读端点（`/api/git/conflict`、`/log`、`/show`）与非仓库 / unborn / 未知提交降级 | 通过：200 / 400 / 403 / 404 分支均有断言 |
| D | 真仓库合并冲突 → 服务端重读重组 → 检查点 → 暂存；手动「标记已解决」 | 通过：解决后无标记且已暂存；`restore(checkpointId)` 可取回冲突现场 |
| E | 前端脚本与模块两种语法检查 | `node --check app.js` 与复制为 `.mjs` 后 `node --check` 均通过 |
| F | 两个新测试文件 + 治理链兼容 + 全量回归 | 见 5.3 |

分阶段用例分布（实测）：

| 文件 | 测试类 | 用例数 |
|---|---|---|
| `tests/test_git_conflict.py` | `ParseConflictTests` / `ResolveConflictTests` / `ConflictDetailTests` / `ConflictEndpointTests` | 8 + 4 + 7 + 7 = 26 |
| `tests/test_git_history.py` | `HistoryTests` / `ShowTests` / `HistoryEndpointTests` / `ConfigGitLimitsTests` | 7 + 6 + 6 + 2 = 21 |

### 5.2 安全验证（实测断言）

1. **不接收前端正文**：`resolve` 只收 `path + choices[]`，服务端用 `git ls-files -u`
   复核冲突状态并重读文件；块数等于 `choices` 长度才写入。
2. **残留标记零容忍**：重组后再跑一次 `markers_left`，非零拒绝；手动
   「标记已解决」在仍有标记时 HTTP 409，并回标记数。
3. **路径 Jail**：`GET /api/git/conflict?path=../evil.txt` → 403；
   `POST resolve/stage` 越界 → 400（写路径统一口径）；`.vibe/audit.jsonl` → 400。
4. **检查点**：覆盖前经 `EditTransaction` 快照落检查点；`restore()` 后文件重新
   出现冲突标记（用例 `test_resolve_rewrites_stages_and_creates_checkpoint`）。
5. **审计只记元数据**：`git.conflict.resolve` 只含 `path_digest / blocks /
   ours / theirs / both / checkpoint_id / ok`，断言事件 JSON 中不含文件路径文本。
6. **只读零留痕**：历史 / 详情不写审计；非仓库、unborn、未知提交均返回结构化
   降级，不抛 500。

### 5.3 全量回归与偏差

| 范围 | 命令 | 实测 |
|---|---|---|
| `packages/agent-core` | `python -m unittest discover -s tests -t .` | **1805 项通过，跳过 3** |
| `apps/server` | `python -m unittest discover -s tests -t .` | **459 项通过，跳过 25** |
| `apps/desktop` | `node --test tests\*.test.js` | **16 项通过** |
| 前端语法 | `node --check app.js` + `.mjs` 模式 | 通过 |

偏差与修正：

1. **计划里的 `pytest tests/test_config.py` 不存在**：仓库无 pytest 依赖，统一改用
   `python -m unittest`；配置上限并入 `test_git_history.ConfigGitLimitsTests`。
2. **用例数上调**：计划约 19 + 18，实测 26 + 21；增量用于嵌套标记、二进制 /
   非 UTF-8、补丁截断、检查点回滚、审计无正文、配置夹紧。
3. **修复一个真实换行缺陷**：`resolve_conflict_text` 保留原文件 CRLF，而
   `EditTransaction` 的正文域是 LF，`TextDoc.render()` 会把 `\n` 再替换一次，
   Windows 下落成 `\r\r\n`。已在 `session.git_conflict_resolve` 写盘前归一到
   `\n`，由 `render()` 按原文件风格还原。
4. **UI 不新增活动栏入口**：冲突区与历史区挂在既有 Git 面板
   `data-body="git"` 内；新增按钮在初始化区绑定，CSS 追加 M21 小节。
5. **desktop 回归命令**：本机 Node 对 `node --test tests`（目录）不支持，改为显式
   `tests\*.test.js`。

---

## 6. 风险与处理

| 风险 | 处理 |
|---|---|
| 冲突标记在字符串字面量里出现在行首，被误判为冲突块 | 与 git 自身口径一致（只认行首标记）；解析不完整时回 `ok:false`，让用户手动解决，不做猜测 |
| `git log --pretty` 标题含制表符/特殊分隔符 | 字段用 `%x1f` 分隔、记录用换行；解析失败回该提交最小字段，不整批失败 |
| 提交信息含换行（body） | `show` 元数据用 `%s` 与 `%b` 分开取；列表只用 `%s` |
| 冲突文件很大或为二进制 | `git_conflict_chars` 截断；NUL 检测为二进制后回 `solvable:false`，引导手动处理 |
| 解决后 `git add` 失败 | 响应明确「已写入但暂存失败」，检查点仍可回滚；不谎报成功 |
| 前端新增函数与既有函数重名 | 命名统一 `gitConflict*` / `gitHistory*` / `gitCommitDetail*` 前缀；`.mjs` 模块语法检查兜底 |
| 开发机没有 git | 全部新用例 `skipIf(GIT is None)`；降级行为本身也是验收点 |

---

## 7. 交付物

1. `docs/M21-PLAN.md`（本文件，审批后落盘）
2. `agent_core/config.py` + `packages/agent-core/.env.example`
3. `agent_core/gitinfo.py`（冲突解析 / 历史 / 详情 / 修订号校验）
4. `agent_core/host/session.py`（三个只读方法 + 两个写方法）
5. `agent_core/host/server.py` + `agent_core/host/protocol.py`
6. `agent_core/host/ui/index.html` / `app.js` / `styles.css`
7. `packages/agent-core/tests/test_git_conflict.py` / `test_git_history.py`
8. `apps/server/vibe_server/redaction.py` + `apps/server/tests/test_chain_compat.py` + `agent_core/governance/vocabulary.py`
9. `docs/ARCHITECTURE.md`（ADR-050）+ `README.md`
