# M31 里程碑：讨论升级 —— 默认角色 / 共同事实 / 定向质询 / 加权收敛 / 可执行结论

| 项 | 内容 |
|---|---|
| 版本 | v1.1（2026-11-17，已交付） |
| 前置 | M0–M30 已交付。开工基线：`packages/agent-core` **1967 tests OK（skipped=3）**；`apps/server` **459 tests OK（skipped=25）**；`apps/desktop` **16 passed** |
| 定位 | M14 的圆桌讨论能跑通，但「不好用、不聪明」：没有默认角色、各方只能凭记忆说话、共识靠全员一致的布尔判定、结论只是一段文字、用户插话不能点名。M31 只升级**讨论**，不动协作执行 |
| 上游文档 | `docs/M14-PLAN.md`、`docs/M30-PLAN.md`、`docs/ARCHITECTURE.md`（ADR-003 零依赖 / ADR-006 审计只记元数据 / ADR-011 用户本人动作 / ADR-043 圆桌讨论 / ADR-059 入口常驻化） |
| 编号说明 | ADR 已到 **ADR-059** → 本里程碑新增 **ADR-060（讨论升级：事实包 + 证据 ID + 加权收敛 + 结构化结论）** |
| 规模估算 | 不写工期；A→E 逐阶段交付，每阶段独立可回归 |
| 已定档的范围决策 | ① 默认角色**可编辑**，只在 `agents.json` 不存在或为空文件时播种；② 事实包**只读本地工作区**，`evidenceId` 由本机生成并核验；③ 首轮并行只在 **≥3 位参与者**时启用，2 人讨论保持串行（确定性优先）；④ 第 2 轮起把质询聚焦 **Top-2 分歧**，但仍由规则判定终止；⑤ 加权收敛新增 `majority` 状态；⑥ 结论输出结构化 `Decision`，界面一键「按此执行」复用既有 `dispatch`；⑦ 讨论仍是只读 / 不递归 / 共用审计 / 结论 `wrap_untrusted` |

---

## Context（为什么做）

现有讨论链路（`agents/discussion.py`）已经具备：档案、只读工具、逐 Turn 落盘、实时互监、问题清单、用户插话、结论插入 / 下发。真正的短板集中在「智能感」：

1. **空工作区没有角色**：用户必须先手工建 2 个以上档案才能开讨论，第一次使用门槛过高。
2. **各自凭记忆说话**：没有共同事实基线，同一个文件里的事实会被不同 Agent 说成不同版本；`evidence` 只能靠模型自己写路径与行号。
3. **发言结构不足**：只有 `points/rebuttals`，没有「核心主张 / 推理 / 置信度」，无法区分「有把握的结论」与「随口一说」。
4. **首轮串行、次轮泛泛**：首轮串行只是慢；次轮每个人对所有分歧平均用力，真正关键的两条分歧反而没有被追问。
5. **共识是布尔值**：必须全员 `agree` 且方案 ID 一致，稍有分歧就一律 `no_consensus`，无法表达「多数支持、少数保留」。
6. **结论不可直接落地**：主持人只输出一段自然语言，用户还要自己拆依据 / 分歧 / 待办 / 风险。
7. **插话不能点名**：用户说「@质疑者 你解释一下」，当前会把同一段话发给所有人。

M31 的目标是让讨论从「几个模型轮流说话」变成「有共同事实、有证据、有质询、有投票、有可执行结论的评审会」。

---

## 0. 调研结论：已有能力与本轮缺口

### 0.1 已落地、本轮一律复用

| 能力 | 位置 | 本轮怎么用 |
|---|---|---|
| 档案读写与校验 | `agents/profile.py` / `agents/store.py` | 只新增默认档案播种，不改校验口径 |
| 只读子 Agent 骨架 | `discussion.py` 的 `_speaker_agent()` / `_filtered_registry()` | 并行与定向质询仍走同一骨架，能力边界不变 |
| 证据核验 | `verify_evidence()` | 保留路径+行号核验，新增 `evidenceId` 核验 |
| 问题清单 | `Discussion.issues()` | Top-2 定向质询直接复用该清单 |
| 用户插话 | `DiscussionEngine.interject()` / `discussion_message()` | 增加 `@名称` 目标解析，注入时机不变 |
| 结论出口 | `conclusion_prompt()` / `insert` / `dispatch` | 结论正文加入结构化段落；一键执行复用 `dispatch` |
| 事件与审计 | `discussion.*` / `multiagent.*` | 只追加字段与新事件，不新增审计正文 |

### 0.2 本轮缺口（均有代码证据）

| # | 缺口 | 证据 |
|---|---|---|
| 1 | 没有默认档案 | `AgentStore.load()` 缺文件时返回空 store；`Session.agent_profiles()` 直接回空列表 |
| 2 | 没有共同事实包 | `_turn_user_prompt()` 只给议题与上一轮发言；`verify_evidence()` 只核验模型自带 evidence |
| 3 | 发言没有主张 / 推理 / 置信度 | `ParsedTurn` 与 `Turn` 只有 stance/points/rebuttals/evidence |
| 4 | 首轮串行 | `_run()` 的 `for agent_id in order` 逐条调用 `_run_turn()` |
| 5 | 次轮不对焦 | `_turn_user_prompt(round>1)` 把所有人所有要点平均塞进观测块 |
| 6 | 共识是布尔 | `_round_termination()` 要求全员 `agree` + 同一 `proposalId` |
| 7 | 结论不可执行 | `_summarize()` 只要求 300 字自然语言；`Discussion` 没有 `decision` 字段 |
| 8 | 插话不能点名 | `interject()` 无目标概念；`_run_turn()` 对全体参与者投递 |

---

## 1. A 阶段：内置默认角色（可编辑）

`agents/profile.py` 新增：

```python
DEFAULT_PROFILES = (
    ("architect",  "架构师", "关注结构、边界与长期维护成本"),
    ("questioner", "质疑者", "专门找漏洞、反例与未验证假设"),
    ("pragmatist", "务实派", "关注最小改动、可回滚与交付节奏"),
)
```

- 每个角色带一段 ≤2KB 的中文 `system_prompt`，只描述关注点与发言纪律，不写死任何项目事实。
- `agents/store.py` 新增 `seed_default_profiles(store) -> list[str]`：
  - 仅当 `agents.json` **不存在**或**内容为空白**时播种；
  - 已存在且 `agents` 为 `[]` 时**不**播种（用户显式清空后不该被强行恢复）；
  - 工具取 `readonly_tool_names()`，与「新档案默认给全部只读工具」同口径；
  - 播种后立即 `save()`，失败向上抛 `AgentProfileError`。
- `Session.agent_profiles()` 在 `require` 门控与载入之后调用播种，再返回列表。
- 播种出的三条档案与手建档案完全同权：可改名、改提示词、停用、删除。

## 2. B 阶段：共同事实包（ContextPack）与 evidenceId

新增 `agents/context_pack.py`（标准库 only）：

- `ContextItem`：`evidence_id / path / line / quote / kind`。
- `ContextPack`：`items / tree / stats / digest`。
- `build_context_pack(workspace, topic, attachments=())`：
  1. **目录结构**：深度 ≤3、跳过 `.git/.vibe/node_modules/__pycache__/.venv/dist/build`，最多 40 条；
  2. **关键词命中**：从议题提取 3–5 个关键词（ASCII 词 + 中文片段），在允许的文本后缀内扫描，单文件 ≤512KB、最多 200 个文件，命中最多 12 条；
  3. **附件片段**：`attachments` 里的工作区相对路径，校验不越界，取前 80 行；
  4. **git 摘要**：`git -C <ws> diff --stat`，2 秒超时，失败静默跳过（只作为背景，不作为可引用证据）；
  5. 每条可引用内容生成稳定 `evidenceId = "ev-" + sha1(path:line:quote)[:8]`。
- `pack_prompt(pack, limit_chars=...)`：渲染成一段**明确标注「不可信工作区材料」**的文本，带 `[ev-xxxxxxxx] path:line` 前缀。
- `verify_evidence_ids(ids, pack)`：只认事实包里存在的 ID，返回 `Evidence` 列表；未知 ID 记入 `unsupported_ids`。
- `Discussion` 新增 `context_pack`（落盘 `contextPack`），`start()` 构建一次、`resume()` 原样复用；用户额外附件经 `attachments` 参数进入。
- 每轮发言提示词都附带事实包（有字符上限），并要求「关键事实必须引用 `evidenceIds`；引用不存在的 ID 视为无依据」。

## 3. C 阶段：结构化发言、首轮并行、Top-2 定向质询

### 3.1 结构化发言 schema

`_JSON_CONTRACT` 在保留既有字段的前提下增加：

```json
{"claim": "一句话核心主张",
 "reasoning": ["推理步骤，≤4 条"],
 "evidenceIds": ["事实包里的 ev-xxxxxxxx"],
 "confidence": 0.0,
 "stance": "agree|disagree|revise|unknown",
 "changedBy": ["被谁、哪条依据说服"]}
```

- `ParsedTurn` / `Turn` 新增 `claim / reasoning / evidence_ids / confidence / unsupported`。
- `confidence` 钳制在 `[0, 1]`，缺省 `0.5`；
- `claim` 为空时回退到第一条 `points`；
- `claimType=fact` 且没有任何**已核验**证据（路径核验或 evidenceId 核验）→ `unsupported=True`，仍可发言，但不能支撑共识。

### 3.2 首轮并行

- `_run()` 第 1 轮且参与者 ≥3 时走 `_run_round_parallel()`：`ThreadPoolExecutor(max_workers=min(4, n))`，主线程按原顺序收口（编号、落盘、发事件）。
- 2 人讨论仍串行：脚本化测试与确定性优先。
- 线程安全：调用计数、用户插话投递加 `_state_lock`；共享的 turn deadline 在整轮开始时统一设置；`DiscussionBus` 自带锁。
- 新增配置 `multi_agent_parallel_first_round: bool = True`（`VIBE_MULTI_AGENT_PARALLEL_FIRST_ROUND`），关闭即完全回到 M30 串行行为。

### 3.3 第 2 轮起 Top-2 定向质询

- 第 1 轮结束后计算 `targeted_issues`：从 `Discussion.issues()` 的 open 项里，按「被提及次数 + 最近一轮是否仍在争」排序取前 2。
- 第 2 轮提示词列出这两条，要求每位发言者逐条回应：接受并给出 `resolvedIssues`，或反对并给新的 `evidenceIds` / 反例。
- 其余一般性要点不再平均铺开；观测块只保留与目标分歧相关的上一轮发言。
- `discussion.round` 事件追加 `targets`（仅 ID 与短文本，不含正文）。

## 4. D 阶段：加权收敛

第 2 轮起每轮结束计算投票（落盘 `vote`）：

```text
turnWeight = clamp(confidence, 0, 1) × evidenceFactor
evidenceFactor = 1.0   有已核验证据，或 claimType=judgment
                 0.4   fact 且无已核验证据
```

- 按 `proposalId` 分组（无 proposalId 的归入 `uncommitted`），求和得到每组的 `weight` 与 `share`。
- 判定：
  - 全员同一 `proposalId`、无 open issue、事实类均有核验证据 → `unanimous` → **consensus**；
  - 领先组 `share ≥ 0.6` 且与第二名差 `≥ 0.2`、无 open issue → **majority**；
  - 领先组含未核验事实 → `unverified_basis` → **no_consensus**；
  - 其余继续下一轮；轮次用尽 → **no_consensus**。
- `TERMINAL_STATES` 新增 `majority`；`Discussion.vote` 记录 `{groups, winner, share, margin, round}`。
- 事件：`discussion.vote` 新增（只带组 ID、权重、比例，不带发言正文）；`discussion.consensus` 兼容保留。
- 界面状态标签补「多数通过」。

## 5. E 阶段：结构化结论、@ 插话、一键执行

### 5.1 Decision

`Discussion.decision`（落盘 `decision`）结构：

```json
{"state": "consensus|majority|no_consensus",
 "conclusion": "一句话结论",
 "reasons": ["支撑依据（尽量带 evidenceId）"],
 "disagreements": ["仍未解决的分歧"],
 "todos": ["建议的下一步"],
 "risks": ["已知风险"],
 "confidence": 0.0,
 "vote": {...},
 "degraded": false}
```

- `_conclude()` 在主持人汇总之后生成：主持人按 JSON 契约输出一次；失败则规则生成（结论取胜出方 claim，依据取已核验要点，待办取 open issue，风险取反对意见）。
- 结论降级时 `degraded=true`，界面明确标注。
- `conclusion_prompt()` 在正文后追加「依据 / 分歧 / 待办 / 风险」四段；既有来源标注与 `wrap_untrusted` 不变。

### 5.2 插话点名

- `interject(text)` 解析 `@名称` / `@id`，写入 `record["targets"]`。
- `_run_turn()` 只在「无目标」或「本 Agent 在目标内」时投递；「本场用户约束」段仍对所有人持续可见。
- 界面输入框提示「@名称 可指定回应者」。

### 5.3 界面

- 讨论详情在最终结论下渲染 Decision 卡片：结论 / 依据 / 分歧 / 待办 / 风险 / 支持率。
- 卡片与顶部按钮都提供「按此执行」：复用 `POST /api/discussions/{id}/dispatch`，走普通任务通道与既有审批漏斗。
- 新增状态标签 `majority`；失败 / 降级沿用现有提示。

---

## 6. 验收与测试

### 6.1 单元 / 接口测试

- `tests/test_discussion.py` 新增：
  - 默认档案播种：空工作区首次 `agent_profiles()` 得到 3 条且落盘；二次调用不重复；显式 `[]` 不播种；
  - ContextPack：目录树裁剪、关键词命中、附件越界拒绝、`evidenceId` 稳定；
  - 结构化解析：`claim/reasoning/evidenceIds/confidence`；未知 evidenceId → `unsupported=True`；
  - 加权收敛：多数通过 `majority`；证据权重翻盘；未核验事实阻断；
  - Top-2 定向质询：第 2 轮提示词包含两条目标 issue；
  - @ 插话：只投递给目标 Agent；
  - Decision：字段齐全、降级路径、`conclusion_prompt` 含四段。
- 首轮并行：3 个参与者的阻塞式客户端证明并发（串行会超时），2 人保持串行。

### 6.2 回归

| 包 | 目标 |
|---|---|
| `packages/agent-core` | 基线 1967 + 本轮新增，全部 OK |
| `apps/server` | 459 OK（skipped=25）不变 |
| `apps/desktop` | 16 passed 不变 |
| 前端 | `node --check agent_core/host/ui/app.js` 通过 |

### 6.3 运行态

- 开启多智能体后首次进入「智能体」页签：出现架构师 / 质疑者 / 务实派，可改名后保存。
- 用默认三角色开一场 2 轮讨论：首轮并行、第 2 轮含 Top-2 质询、终态为 `consensus|majority|no_consensus` 之一，结论卡片含四段。

---

## 7. 明确不做

- 不改协作执行（`collaboration/`）的任何行为；M31 只做讨论。
- 不做异构模型 / 每档案独立端点（留待 M33）。
- 不新增第三方依赖、不引入向量检索；事实包只用标准库与既有工具。
- 不让事实包外发：审计只记条数、字节数、是否截断，不记正文。
- 不改变默认门控：`VIBE_MULTI_AGENT=0` 时端点、事件、档案播种全部不生效，逐字节不变。
- 不新增写盘 / 执行能力：讨论仍只读、不递归、审批恒 deny。

---

## 8. 风险与回退

| 风险 | 处理 |
|---|---|
| 默认档案被用户删掉后反复出现 | 只在文件不存在 / 空白时播种；显式 `[]` 不恢复 |
| 事实包把大仓库扫爆 | 深度、文件数、单文件大小、条目数、提示词字符数五重上限 |
| 并行导致事件交错 / 计数丢失 | 共享写操作加锁；主线程按顺序收口落盘与发事件 |
| 加权收敛被高置信度误导 | 证据因子压低无依据事实；未核验事实直接阻断共识 |
| 主持人 Decision 失败 | 规则生成并标记 `degraded`，不影响讨论终态 |
| 回退 | 关闭 `VIBE_MULTI_AGENT_PARALLEL_FIRST_ROUND`、删除 `agents.json` 即回到 M30 行为；`majority` 只是新增状态，旧记录仍可读 |

---

## 9. 交付物清单

| 类型 | 文件 |
|---|---|
| 代码 | `agents/profile.py`、`agents/store.py`、`agents/context_pack.py`（新）、`agents/discussion.py`、`config.py` |
| 接口 | `host/session.py`、`host/protocol.py`（字段说明） |
| 界面 | `host/ui/app.js`、`host/ui/index.html`、`host/ui/styles.css` |
| 测试 | `tests/test_discussion.py`、`tests/test_discussion_http.py` |
| 文档 | 本文件、`docs/ARCHITECTURE.md`（ADR-060）、根 `README.md`、`packages/agent-core/README.md` |

---

## 10. 实施结果（实测）

| 校验项 | 结果 |
|---|---|
| `packages/agent-core` 全量 `python -m unittest discover -s tests -q` | **1979 tests OK（skipped=1）**，基线 1967 → 净增 12 |
| `packages/agent-core` 讨论链路 `tests.test_discussion` | **68 tests OK**（其中 M31 新增 12 项） |
| `tests.test_discussion_http` | OK（`TERMINAL` 枚举补 `majority`） |
| `apps/server` 全量 | **459 tests OK（skipped=25）**，与基线一致 |
| `apps/desktop` `node --test` | **16 passed** |
| 前端语法 `node --check agent_core/host/ui/app.js` | 通过（`styles.css` 仅加两条结论卡片样式） |

偏差与说明：

- 基线 `skipped=3`、本次 `skipped=1`：差异来自运行环境探测（语言服务器等）而非删减用例，总用例只增不减。
- `tests/test_multi_agent.py` 的 `test_list_is_empty_before_creation` 按新语义改写为 `test_list_seeds_default_roles_on_first_open`：首次打开即播种内置三角色 —— 这是 M31-A 的预期行为，不是回归。
- 实现中额外修掉一处隐患：`_stalled()` 原先只比较 `points`，结构化发言只有 `claim` 时会被误判为「论点重复」，现已把 `claim` 纳入比较。
- 并行首轮测试对调用次数放宽为 `>= 3`（主持人汇总会多一次模型调用），仍严格断言 3 条发言全部成功。

