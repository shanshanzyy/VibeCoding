# M22 里程碑：Git 历史深挖 —— 逐行归属 / 文件历史（追改名）/ 修订对比 / 分支拓扑

| 项 | 内容 |
|---|---|
| 版本 | v1.0（2026-11-16） |
| 前置 | M0–M21 已交付。收尾基线（M22 实测）：`packages/agent-core` **1837 passed / 3 skipped**；`apps/server` **459 passed / 25 skipped**；`apps/desktop` **16 passed** |
| 定位 | 在 M21 已建好的「提交列表 + 提交详情」只读基座上，把历史从「能翻」推进到「能查清来源」：某一行是谁写的（blame）、一个文件跨改名的完整历史、任意两个修订之间的差异、分支拓扑的文本图形 |
| 上游文档 | `docs/ARCHITECTURE.md`（ADR-003 零依赖 / ADR-006 审计只记元数据 / ADR-011 用户本人动作 / ADR-014 只连本机 / ADR-050 历史只读）、`docs/M21-PLAN.md`（本文档模板与 Git 只读范式） |
| 编号说明 | ADR 已到 **ADR-050** → 本里程碑新增 **ADR-051（历史衍生视图全部只读且不接收任意 git 选项）** |
| 规模估算 | 不写工期；按 A→F 顺序交付，每阶段独立可回归、可验收 |
| 已定档的范围决策 | ① **零新增审计事件**：blame / 文件历史 / 修订对比 / 拓扑图全部只读，与 status/diff/log/show 同口径；② **零新增门控**：不引入新的 `VIBE_*` 开关，四条端点始终可用（非仓库如实降级）；③ **不接受任意 git 选项**：所有 ref 过既有 `valid_revision`，路径过 `PathGuard.check_read`，argv 固定；④ blame 只做**整文件**，不做行区间；⑤ 拓扑图只回**等宽文本行**，不做可交互提交树；⑥ 全部为只读，不新增任何写盘路径 |

---

## 0. 调研结论：M21 已有什么、M22 补什么

### 0.1 已落地可复用（**本轮一律复用、不改语义**）

| 能力 | 位置 | 本轮怎么用 |
|---|---|---|
| 固定 argv + `shell=False` + `scrub_env()` 的 git 调用 | `agent_core/gitinfo.py` `_git()` | 四个新函数全部走同一入口 |
| 修订号白名单 | `gitinfo.valid_revision()`（`_HEAD_REV_RE` / `_HEX_REV_RE` / `valid_refname`） | blame / 文件历史 / 对比 / 拓扑全部先过它，非法 400 |
| 历史列表格式与分页 | `gitinfo.history()` + `_HISTORY_FMT`（`%x1f` 分隔） | 文件历史复用同一格式与 `limit+1` 判 `hasMore` 的做法 |
| 提交详情与重命名解析 | `gitinfo.show()` + `_split_rename()` | 修订对比的 numstat 解析直接复用 |
| 非仓库降级 | `gitinfo._repo_reason()` / `_unavailable()` | 四个新函数同一降级形状，绝不抛异常 |
| 宿主只读方法范式 | `host/session.py` `git_history()` / `git_show()` | 新方法照抄参数校验与夹紧写法 |
| 四条只读 GET 路由范式 | `host/server.py` 1065–1106（conflict/log/show） | 新路由照抄 `SandboxViolation→403` / `ValueError→400` / 未知修订→404 |
| Git 端点契约表 | `host/protocol.py` 92–105 | 补四行，写清降级语义 |
| 历史列表与提交详情 UI | `host/ui/app.js` `loadGitHistory()` / `renderGitHistory()` / `openCommitTab()` / `renderCommitDetail()` | 三个新入口挂在其上，不新造查看器 |
| 编辑标签机制 | `host/ui/app.js` `openEditor(id, icon, title, host, meta)` | 新标签沿用，`kind` 取 blame / filelog / compare / graph |
| 真仓库测试夹具 | `tests/test_git_history.py` `GitRepoCase` / `_git()` | 新测试文件直接 `from tests.test_git_history import GitRepoCase` |

### 0.2 本轮真正的缺口（**均有代码证据**）

| # | 缺口 | 证据 |
|---|---|---|
| 1 | **没有 blame**：`gitinfo` 只有 status/diff/log/history/show，全仓无 `blame` 调用 | [gitinfo.py](file:///e:/VibeCoding/packages/agent-core/agent_core/gitinfo.py#L748-L1001) 函数清单无 blame |
| 2 | **文件历史不追改名**：`history(path=...)` 只用 `git log -- path`，文件改名前的提交会断档 | [gitinfo.py](file:///e:/VibeCoding/packages/agent-core/agent_core/gitinfo.py#L798-L799) |
| 3 | **没有任意两修订对比**：只有工作区 `diff(ref)` 与单提交 `show(ref)`，无法比较 `A..B` | [gitinfo.py](file:///e:/VibeCoding/packages/agent-core/agent_core/gitinfo.py#L614-L666)、`show()` |
| 4 | **没有分支拓扑**：全仓无 `--graph` 调用 | 全仓 grep `--graph` 零命中 |
| 5 | **端点表无这四项** | [protocol.py](file:///e:/VibeCoding/packages/agent-core/agent_core/host/protocol.py#L92-L105) |
| 6 | **界面无入口**：历史区只有「刷新 / 加载更多」，提交详情文件行只有状态、路径、计数 | [index.html](file:///e:/VibeCoding/packages/agent-core/agent_core/host/ui/index.html#L222-L231)；[app.js](file:///e:/VibeCoding/packages/agent-core/agent_core/host/ui/app.js#L5874-L5885) |

### 0.3 既有范式（**不新造轮子**）

- **不可用就如实降级**：非仓库 / unborn HEAD / 未跟踪文件 / 未知修订，一律回 `available:false` 或 `ok:false + reason`，不抛 500。
- **只读不写审计**：与 status/diff/log/show 同口径，四条新端点**一个事件都不写**。
- **不接受任意选项**：ref 只能过 `valid_revision`；路径只能过 `PathGuard.check_read`；不接收 `-L`、`--since`、`-S` 之类自由参数。
- **上限与截断显式**：blame 与对比补丁都有字符上限，超限回 `truncated:true`，不静默丢数据。
- **零依赖、零构建**：仍用 stdlib 固定 argv 调 git；前端纯 DOM，`node --check` 必须通过（脚本 + `.mjs` 两模式）。
- **审计只记元数据**：本轮无新事件；blame 的代码正文、补丁正文只走端点响应。

---

## 1. 范围

| 阶段 | 内容 | 风险 | 状态 |
|---|---|---|---|
| **A** | 契约：config 两字段 + `.env.example`；明确零新增审计事件；ADR-051 骨架 | 低 | ✅ |
| **B** | gitinfo 只读层：`blame` / `file_history`（`--follow`）/ `compare` / `graph` | 中 | ✅ |
| **C** | 宿主四条只读端点 + 协议文档 | 中 | ✅ |
| **D** | UI：历史区「拓扑图」；提交详情「与父提交对比」；文件行「历史 / 归属」；三个新标签 | 中 | ✅ |
| **E** | 测试：新建 `test_git_deep.py`（32 例，复用 `GitRepoCase`） | 中 | ✅ |
| **F** | 收口：全量回归 + ADR-051 + README + §5 实测 | 中 | ✅ |

### 1.1 已定档的边界

1. **零新增依赖**：固定 argv 调本机 `git`；前端零第三方库、零构建（ADR-003）。
2. **零新增审计事件**：`gitinfo.blame/file_history/compare/graph` 与四条新端点都不调用 `audit.record`；不改 `vocabulary.py` / `redaction.py` / `test_chain_compat.py`。
3. **零新增门控**：不引入 `VIBE_GIT_*` 开关；能力随 Git 面板常驻。仅新增两个**体积上限**配置项。
4. **ref 与路径双白名单**：ref 必须过 `valid_revision`（比较的两端都要过）；路径必须过 `paths.check_read` 再转相对路径；任何一项不过即 400/403。
5. **blame 只做整文件**：不做 `-L start,end` 行区间；不接收作者/时间过滤。
6. **文件历史必须追改名**：只用单路径 `git log --follow`，不与多路径混用（git 限制）。
7. **拓扑图只回文本行**：服务端不做图形解析、不建提交对象；前端用 `<pre>` 等宽渲染，不做点选/折叠。
8. **对比只读**：只做 `git diff base head`，不 checkout、不 merge、不生成补丁文件。
9. **上限**：blame 输出 4 KiB..1 MiB（默认 200 KiB）、对比补丁 4 KiB..1 MiB（默认 400 KiB）、拓扑行数复用 `git_history_limit`（1..500，默认 50）；超限显式 `truncated`。
10. **前端纪律**：只改 `data-body="git"` 内部 DOM、`app.js` 渲染函数与 `styles.css`；文案中文；`node --check` 同时检查脚本与 `.mjs`。

### 明确不做（本轮）

- ❌ **blame 行区间 / 作者过滤 / `-S` pickaxe / `-G`** —— 只做整文件逐行归属
- ❌ **可交互提交树 / 分支拓扑折叠与点选** —— 只回等宽文本图
- ❌ **reflog / 悬空提交 / 丢失提交恢复** —— 历史仍只读
- ❌ **checkout / reset / revert / cherry-pick / merge / rebase / stash / tag** —— 零写操作
- ❌ **改名相似度阈值可调 / 跨文件复制追踪（`-C`）** —— 用 git 默认
- ❌ **提交差异的三方合并或「应用我的版本」** —— 对比仅展示
- ❌ **远端托管平台 API（GitHub / GitLab / Gitea）** —— 仍只操作本机仓库（ADR-014）
- ❌ **Agent 工具或审批通道** —— 只服务用户本人界面（ADR-011/028）
- ❌ **新增审计事件 / 新增门控** —— 本轮两者都为零

---

## 2. 任务分解

> 通用约束（全程适用）：核心链路**零强制依赖**；`Config` 是 frozen dataclass，改字段用 `replace()`；
> 新增函数**不得**调用 `audit.record`；**不配置时行为与改造前一致**；代码正文与补丁只走端点响应。

### A 契约（config + 环境变量 + 边界定档）

| 子任务 | 内容 |
|---|---|
| A1 | `config.py` 新增两字段：`git_blame_chars: int = 200_000`（`VIBE_GIT_BLAME_CHARS`，夹紧 4_096..1_000_000）、`git_compare_chars: int = 400_000`（`VIBE_GIT_COMPARE_CHARS`，夹紧 4_096..1_000_000）；`load()` 按既有写法接线并夹紧；拓扑行数复用 `git_history_limit`，不新增字段 |
| A2 | `packages/agent-core/.env.example`：在 M21 的 Git 小节后登记两项，写清默认值、范围，以及「只影响 blame 输出与修订对比补丁长度，不影响 git 行为」 |
| A3 | **零新增审计事件定档**：本轮不新增 `audit.record` 调用点，`vocabulary.py` / `redaction.py` / `test_chain_compat.py` 不做事件新增；E 阶段以回归证明治理链仍绿 |
| A4 | ADR-051 要点先定档：历史衍生视图全部只读、ref/路径白名单、不接收任意 git 选项、blame/对比正文只走端点响应；正式条目在 F 阶段补全 |

**验收**：未设新环境变量时两项取默认值且夹紧生效；M21 既有三个 Git 配置项与所有端点的请求/响应形状不变；`git_blame_chars=1` 时夹到 4096。

**红线核对**：新增依赖为零；新增写盘路径为零；新增审计事件为零；新增门控为零。

---

### B gitinfo 只读层（blame / 文件历史 / 对比 / 拓扑）

| 子任务 | 内容 |
|---|---|
| B1 | 抽出 `_parse_history(out)`：把 `history()` 内「按 `\x1f` 拆 8 字段」的循环提取为私有函数，`history()` 与 `file_history()` 共用；**`history()` 的入参、返回值、分页语义一字不变** |
| B2 | `blame(root, rel, ref="HEAD", max_chars=200_000)`：`git -c core.quotePath=false blame --no-color --line-porcelain <ref> -- <rel>`；逐行解析：40 位 hash 头 → 当前条目，`author ` / `author-mail ` / `author-time ` / `summary ` 缓存到该 hash 元数据，`\t` 开头为代码行；回 `{available, ok, path, ref, lines:[{line, hash, short, author, email, date, summary, code}], truncated, chars}`；`author-time` 用 stdlib `datetime` 转 ISO；二进制 / 未跟踪 / git 失败回 `ok:false + reason` |
| B3 | `file_history(root, rel, limit=50, skip=0, ref="HEAD")`：`git log --follow --no-color --date=iso-strict --pretty=format:_HISTORY_FMT -n <limit+1> --skip <skip> <ref> -- <rel>`；复用 B1 的解析；回 `{available, commits[], limit, skip, nextSkip, hasMore, follow:true}`；unborn / 无历史回空列表 + `reason` |
| B4 | `compare(root, base, head, max_chars=400_000)`：两端先过 `valid_revision`，再过 `git rev-parse --verify --quiet <ref>^{commit}`；`--name-status` 取清单、`--numstat` 取计数（复用 `_split_rename`）、完整 diff 取补丁并按 `max_chars` 截断；回 `{available, ok, base:{ref,short}, head:{ref,short}, files[], patch, truncated, added, removed, same}`；`same` 在两端提交相同时为 true 且补丁为空 |
| B5 | `graph(root, limit=50, ref="HEAD")`：`git log --graph --no-color --date=short --pretty=format:'%h %ad %d %s' -n <limit> <ref>`；按原样行回 `{available, lines[], limit, ref, reason?}`；不做字段解析、不做图形语义化 |
| B6 | 四个函数统一：非仓库 / unborn / 未跟踪 / 非法修订 / 超时，一律结构化降级，不抛异常；不新增任何写操作、不发事件、不改工具清单 |

**验收**：blame 行数与被 blame 文件行数一致，作者与短 hash 正确；改名前后的文件历史能通过 `--follow` 追到旧名提交；对比两提交的文件清单与增删计数自洽；`same` 时补丁为空；拓扑行包含提交短 hash 且行数受 `limit` 约束。

**红线核对**：全部只读；不写文件、不发事件、不改工具清单；所有文本都有上限。

---

### C 宿主只读端点（四条 + 协议文档）

| 子任务 | 内容 |
|---|---|
| C1 | `Session.git_blame(path, ref="HEAD")`：`paths.check_read` 校验并转相对路径；`valid_revision` 校验 ref；调 `gitinfo.blame(..., max_chars=config.git_blame_chars)`；路径合法但文件未跟踪 / 二进制回 200 + `ok:false` |
| C2 | `Session.git_file_history(path, limit=None, skip=0, ref="HEAD")`：`check_read`；`limit` 取 `config.git_history_limit` 并夹 1..500；`skip` 必须为非负整数；ref 过白名单；调 `gitinfo.file_history` |
| C3 | `Session.git_compare(base, head)`：两端都必填且过 `valid_revision`（否则 400）；调 `gitinfo.compare(..., max_chars=config.git_compare_chars)` |
| C4 | `Session.git_graph(limit=None, ref="HEAD")`：`limit` 取 `config.git_history_limit` 夹 1..500；ref 过白名单；调 `gitinfo.graph` |
| C5 | `server.py` 新增四条 GET 路由：`/api/git/blame?path=&ref=`、`/api/git/file-log?path=&limit=&skip=&ref=`、`/api/git/compare?base=&head=`、`/api/git/graph?limit=&ref=`；照抄既有的 `SandboxViolation→403` / `ValueError→400`；`compare` 未知修订 → 404；四条都**不写审计** |
| C6 | `host/protocol.py` Git 端点表补四行，写清只读、上限、非仓库 / unborn / 未跟踪 / 未知修订的降级语义 |

**验收**：非仓库时四条端点都如实降级（不是 500）；`compare` 未知修订 404；路径越界 403；四条在浏览器可直接取到 JSON。

**红线核对**：不落盘；不新增外发；不写审计；不改工具清单。

---

### D UI（四个入口 + 三个新标签）

| 子任务 | 内容 |
|---|---|
| D1 | `index.html` Git 面板：历史区标题加「拓扑图」按钮 `btn-git-graph`；提交详情由 JS 动态生成，文件行加「历史 / 归属」两个小按钮，详情头部加「与父提交对比」按钮（无父提交时隐藏） |
| D2 | `app.js` 新增 `openGraphTab()`：`/api/git/graph`，`<pre class="git-graph">` 等宽渲染 `lines`；非仓库显示 `reason` |
| D3 | `app.js` 新增 `openBlameTab(path, ref)`：`/api/git/blame?path=&ref=`，表格四列（行号 / 短 hash / 作者·时间 / 代码）；点短 hash 打开提交详情；`truncated` 时顶部提示；二进制 / 未跟踪显示 `reason` |
| D4 | `app.js` 新增 `openFileHistoryTab(path, ref)`：`/api/git/file-log`，复用历史行样式（提交标题 / 短 hash·作者·时间 / refs 标签），点行打开提交详情；标题显示「文件历史 · 已追改名」 |
| D5 | `app.js` 新增 `openCompareTab(base, head)`：`/api/git/compare`，复用 `renderCommitDetail` 的文件清单结构 + 既有 `renderDiff(patch)`；`same` 时提示「两个修订没有差异」；超限提示截断 |
| D6 | `styles.css`：`.git-graph`（等宽、横向滚动、不折行）、`.blame-table`（紧凑行高、代码列等宽）、`.commit-actions`；全部复用既有颜色变量 |
| D7 | 所有新标签走既有 `openEditor(id, icon, title, host, {kind, path})`；关闭 / 重开幂等；`node --check` 脚本与 `.mjs` 两模式均通过 |

**验收**：拓扑图能打开且等宽不错位；blame 行号与代码对照正确；文件历史能点进提交详情；与父提交对比能显示文件清单与补丁；非仓库时四个入口都不炸。

**红线核对**：零第三方库、零构建；只读展示，无任何写操作按钮。

---

### E 测试

| 子任务 | 内容 |
|---|---|
| E1 | 新建 `packages/agent-core/tests/test_git_deep.py`，`from tests.test_git_history import GitRepoCase, _git` 复用真仓库夹具 |
| E2 | `BlameTests`（6）：整文件行数一致 / 作者与短 hash / 指定旧提交 ref / 未跟踪文件 `ok:false` / 二进制 `ok:false` / 超限截断 |
| E3 | `FileHistoryTests`（5）：改名后 `--follow` 追到旧名提交 / 分页 `hasMore` / limit 夹紧 / 非法 ref / 无历史空列表 |
| E4 | `CompareTests`（7）：文件清单与计数 / 补丁 / 相同修订 `same:true` / 未知修订 `ok:false` / 非法修订拒绝 / 重命名识别 / 截断 |
| E5 | `GraphTests`（4）：行含短 hash / `limit` 生效 / unborn 空 / 非仓库降级 |
| E6 | `DeepEndpointTests`（6）：四条端点 200 / 400 / 403 / 404 分支、非仓库降级、越界路径 |
| E7 | 全量回归：`packages/agent-core`、`apps/server`、`apps/desktop` 按既有命令跑，记录实测计数；确认 `test_chain_compat` 在零新增事件下仍全绿 |

**验收**：新增用例全绿、全量回归无回退；三条降级路径都有断言；治理链兼容测试不受影响。

---

### F 收口

| 子任务 | 内容 |
|---|---|
| F1 | `docs/ARCHITECTURE.md` 补 ADR-051，并更新演进路线到 M22 |
| F2 | `README.md`：新增「## M22 Git 历史深挖」能力段与两项环境变量；「文档」列表补 `docs/M22-PLAN.md` 链接 |
| F3 | `docs/M22-PLAN.md` §5 填实测记录、分阶段用例分布与偏差说明 |
| F4 | 交付物清单核对：四项能力、四条端点、两个配置项、约 28 个新用例、ADR-051、README |

**验收**：ADR / README / 实现三者一致；实测计数与命令可复现。

---

## 3. DoD（完成定义）

1. A–F 六阶段全部落地，每阶段验收项有测试或命令证据。
2. 非仓库 / unborn HEAD / 未跟踪文件 / 未知修订时，四条新端点都如实降级，不抛 500。
3. blame 只做整文件，行号与被 blame 文件逐行对应；作者、短 hash、时间正确。
4. 文件历史必须使用 `--follow`，改名前的提交不丢；分页 `hasMore` / `nextSkip` 正确。
5. 修订对比两端都过 `valid_revision`；`same` 时补丁为空；文件清单与增删计数自洽。
6. 拓扑图只回文本行，行数受 `limit` 约束，不做交互。
7. **零新增审计事件**：四条新端点与四个新 gitinfo 函数均无 `audit.record`；`test_chain_compat` 回归全绿。
8. 所有上限可配且夹紧；超限显式回 `truncated`；代码正文与补丁不进审计。
9. `node --check` 脚本与 `.mjs` 模块两种模式都通过。
10. 文档同步：ADR-051、README、`docs/M22-PLAN.md` §5 实测记录。

---

## 4. 执行顺序与命令

| 顺序 | 阶段 | 回归命令 |
|---|---|---|
| 1 | A 契约 | `python -m unittest tests.test_git_deep.ConfigGitDeepLimitsTests -v`（`packages/agent-core`） |
| 2 | B gitinfo 只读层 | `python -m unittest tests.test_git_deep.BlameTests tests.test_git_deep.FileHistoryTests tests.test_git_deep.CompareTests tests.test_git_deep.GraphTests -v` |
| 3 | C 宿主只读端点 | `python -m unittest tests.test_git_deep.DeepEndpointTests -v` |
| 4 | D UI | `node --check agent_core/host/ui/app.js`；复制为 `.mjs` 后再 `node --check` |
| 5 | E 测试 | `python -m unittest tests.test_git_deep -v` |
| 6 | F 收口 | `python -m unittest discover -s tests -t .`（`packages/agent-core`、`apps/server`）；`node --test tests\*.test.js`（`apps/desktop`） |

---

## 5. 落地记录

### 5.1 分阶段实测（2026-11-16）

| 阶段 | 落地内容 | 验证 |
|---|---|---|
| A | `config.py` 新增 `git_blame_chars`（默认 200000，夹紧 4096..1000000）与 `git_compare_chars`（默认 400000，夹紧 4096..1000000）；`.env.example` 登记两项 | `ConfigGitDeepLimitsTests` 2 例 |
| B | `_parse_history` 抽出复用（`history()` 语义不变）；新增 `blame` / `file_history` / `compare` / `graph` | `BlameTests` 7 + `FileHistoryTests` 6 + `CompareTests` 7 + `GraphTests` 4 |
| C | `Session.git_blame/git_file_history/git_compare/git_graph` + 四条 GET + 协议四行 | `DeepEndpointTests` 6 |
| D | 历史区「拓扑图」；提交详情「与父提交对比」；文件行「历史 / 归属」；四个新标签 + 样式 | `node --check` 脚本与 `.mjs` 双模式通过 |
| E | 新建 `tests/test_git_deep.py`，共 **32 例** | `python -m unittest tests.test_git_deep` → **32 OK** |
| F | ADR-051、README M22 段、本文件 §5 | 见下 |

### 5.2 全量回归（实测）

| 包 | 结果 |
|---|---|
| `packages/agent-core` | **1837 passed / 3 skipped**（M21 基线 1805，+32 恰为新增用例） |
| `apps/server` | **459 passed / 25 skipped**（与基线一致；零新增审计事件，治理链兼容测试照常通过） |
| `apps/desktop` | **16 passed** |

### 5.3 安全验证

- 四条新端点与四个新函数均无 `audit.record` 调用点；`apps/server` 回归确认治理词表未变。
- `blame` / `file-log` 的路径越界返回 403（`DeepEndpointTests.test_blame_endpoint_rejects_escape_and_bad_ref`）。
- `compare` 未知修订返回 404；`base` / `head` 缺失或非法返回 400。
- `blame` 对含 NUL 的二进制文件返回 `ok:false`，不把二进制内容当文本回传。

### 5.4 偏差说明

1. **`git blame` 不接受 `--no-color`**（会与 `--no-color-lines` 歧义），改为在 argv 前置 `-c color.ui=false`。
2. **`git log --follow` 与 `--skip` 组合会丢分页**（`skip=2` 直接回空），改为多取 `1+limit+skip` 条后在本地切片；响应形状与 `nextSkip` 语义不变。
3. **`git blame` 对二进制不报错**，改为在 porcelain 输出中检测 NUL 后判定 `ok:false + reason`。
4. 文件历史本轮只回「还有更多提交」提示，未做前端分页按钮（后端已支持 `limit/skip`，方案 D4 未要求分页 UI）。

---

## 6. 风险与应对

| 风险 | 应对 |
|---|---|
| `git log --follow` 与 `--skip` 组合时跳过量与预期不同（git 只对单路径做简化历史） | 只用单路径；E 阶段用「改名 + 多次提交」真仓库夹具验证分页；不承诺与普通 `log` 完全同序 |
| `--line-porcelain` 输出体积大（每行含多行元数据） | 按完整行累计字符截断，保证不切半行；默认 200 KiB；超限回 `truncated` |
| 大文件 blame 超过 20 秒 `_TIMEOUT` | 超时回 `ok:false + reason`，前端提示「文件过大或仓库繁忙」，不阻塞面板 |
| 拓扑图在窄面板折行错位 | `<pre>` 横向滚动、不折行；不解析图形，避免误判 |
| 新旧 `history()` 解析被重构改坏 | B1 只抽函数不改语义；M21 的 `test_git_history` 原样保留并全量回归 |
| 前端标签 id 冲突（`blame:` / `filelog:` / `compare:` / `graph:`） | id 带 `kind` 前缀；`S.editors` 命中即激活，不重复创建 |

---

## 7. 交付物清单

| 类别 | 文件 / 内容 |
|---|---|
| 配置 | `agent_core/config.py`（两字段 + 夹紧）、`.env.example`（两项） |
| 只读层 | `agent_core/gitinfo.py`（`blame` / `file_history` / `compare` / `graph` / `_parse_history`） |
| 宿主 | `agent_core/host/session.py`（四个只读方法）、`host/server.py`（四条 GET）、`host/protocol.py`（四行契约） |
| 前端 | `host/ui/index.html`、`host/ui/app.js`、`host/ui/styles.css` |
| 测试 | `tests/test_git_deep.py`（32 例） |
| 文档 | `docs/ARCHITECTURE.md`（ADR-051）、`README.md`（M22 段）、`docs/M22-PLAN.md`（§5 实测） |
