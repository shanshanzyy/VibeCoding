# M32 里程碑：协作升级 —— 档案绑定 / 共同事实 / 结构化验收 / 失败回流重试 / 计划校验

| 项 | 内容 |
|---|---|
| 版本 | v1.1（2026-11-18，已交付） |
| 前置 | M0–M31 已交付。开工基线：`packages/agent-core` **1979 tests OK（skipped=1）**；`apps/server` **459 tests OK（skipped=25）**；`apps/desktop` **16 passed** |
| 定位 | M15 的协作执行能跑通完整链路，但计划与执行仍「不聪明」：任务角色只是自由文本、协调者看不到仓库事实、验收只靠模型一句话、失败只能整场手动重试、计划允许两个任务声明同一个交付物。M32 只升级**协作执行**，不动圆桌讨论 |
| 上游文档 | `docs/M15-PLAN.md`、`docs/M30-PLAN.md`、`docs/M31-PLAN.md`、`docs/ARCHITECTURE.md`（ADR-003 零依赖 / ADR-006 审计只记元数据 / ADR-011 用户本人动作 / ADR-043 圆桌讨论 / ADR-060 讨论升级） |
| 编号说明 | ADR 已到 **ADR-060** → 本里程碑新增 **ADR-061（协作升级：档案绑定 + 事实包 + 结构化验收 + 失败回流）** |
| 规模估算 | 不写工期；A→E 逐阶段交付，每阶段独立可回归 |
| 已定档的范围决策 | ① 任务角色**可选绑定** M31 档案（`profileId`），未绑定回退到现有 `role` 文本；档案工具面不放开；② 事实包复用 `agents/context_pack.py`，只读本地、有界、不外发；③ `acceptance` 兼容旧字符串，新增结构化 `check` 并在**模型验收前**做本地确定性预检；④ 自动重试默认 **1 次**（总尝试 2 次），上限 3，且只对 `failed` 生效；⑤ 计划校验拒绝跨任务重复交付物；⑥ 关闭协作时端点、事件、库表、工具面与改造前逐字节一致 |

---

## Context（为什么做）

M15 已具备：计划卡确认 / 编辑 / 补充要求、依赖调度、资源互斥、隔离 attempt 目录、独立验收、审批交付、停止与重试、实时进度与子智能体事件转发。真正影响「好不好用」的短板集中在：

1. **角色不可管理**：计划里的 `role` 只是一句自由文本（如「执行者」），与 M31 可编辑的档案体系完全脱节；同一个角色每场计划写法都不一样。
2. **计划凭空写**：协调者只看得到总目标，看不到目录结构、关键文件命中与附件内容，容易把任务写成「待确认」「假设文件存在」。
3. **验收条件不可核验**：`acceptance` 只是字符串，最终全靠验收模型「读一遍、凭感觉判」，无法区分「文件确实存在且包含要求内容」与「模型觉得差不多」。
4. **失败即整场重来**：任一任务验收失败就 `failed`，用户只能修计划再整场重跑；已成功任务的成果虽保留，但没有「带失败原因自动重试一次」的闭环。
5. **计划冲突要跑到一半才暴露**：两个任务可以声明同一个 `outputs` 路径，先完成的成果会被后完成的静默覆盖。
6. **问题不可回溯**：任务只留 `error` 一句话，验收的逐项核对（`checks`）与上次失败原因没有进入下一次尝试的提示。
7. **界面信息不足**：计划卡只有角色文本与验收字符串，看不到绑定档案、可核验条件、当前第几次尝试。

M32 的目标是让协作从「几个子 Agent 按计划各写各的」变成「角色可管理、计划有事实依据、验收有硬条件、失败可带原因自动重试的流水线」。

---

## 0. 调研结论：已有能力与本轮缺口

### 0.1 已落地、本轮一律复用

| 能力 | 位置 | 本轮怎么用 |
|---|---|---|
| 计划校验与 DAG 环检测 | `collaboration/service.py` 的 `validate_plan()` | 在其上增加 `profileId`、结构化 `acceptance`、交付物唯一性 |
| 依赖调度 / 资源锁 / 隔离目录 | `CollaborationService._run()` / `_attempt()` | 不改调度骨架，只加失败回流与预检 |
| 独立验收（单次调用） | `collaboration/agent.py` 的验收段 | 本地预检通过后才进入模型验收 |
| 事件与审计 | `collaboration.state` / `collaboration.tool` / `collaboration.stream` | 只追加 `attempt`、`profileId`、`checks` 等元数据 |
| 档案存储与默认三角色 | `agents/profile.py` / `agents/store.py`（M31-A） | 协作按 `profileId` 读取 `system_prompt` |
| 共同事实包 | `agents/context_pack.py`（M31-B） | 规划、执行、验收三处注入；`evidenceId` 复用同一生成与核验 |
| 界面计划卡 | `host/ui/app.js` 的协作任务渲染 | 追加档案、条件、尝试次数展示 |

### 0.2 本轮缺口（均有代码证据）

| # | 缺口 | 证据 |
|---|---|---|
| 1 | 角色不绑定档案 | `validate_plan()` 只保留 `role` 字符串；`AgentRunner.__call__` 的 system_prompt 写死 |
| 2 | 规划无事实基线 | `AgentRunner.plan()` 只把 `goal` 与附件名发给协调模型 |
| 3 | 验收条件不可核验 | `acceptance` 是 `list[str]`；验收只看模型 JSON `accepted` |
| 4 | 失败不回流 | `_run()` 把 `failed` 直接落盘；`task` 无 `lastFailure` / `maxAttempts` |
| 5 | 交付物可冲突 | `validate_plan()` 不检查跨任务 `outputs` 重复 |
| 6 | 验收明细不落任务 | 仅 `result.json` 内有 `validation`，任务详情不展示 |
| 7 | 失败信息只有一句 | `task["error"]` 截断 2000 字，界面无重试次数 |

---

## 1. A 阶段：任务角色绑定档案

### 目标

计划任务可显式绑定一份可编辑档案；未绑定时保持旧行为。

### 落法

- `validate_plan()` 新增可选字段 `profileId`（沿用 `_ID` 规则，≤48；空串表示不绑定）。
- `AgentRunner` 构造时注入**档案快照**（`dict[profileId, {name, role, systemPrompt}]`，由 `Session` 用 `_agent_store()` 读取；读取失败时为空，不影响协作）。
- `AgentRunner.plan()`：把可用档案的 `id / name / role` 摘要写入协调提示，要求「优先从档案里挑角色，写进 `profileId`；没有合适档案时留空并写 `role`」。
- `AgentRunner.__call()`：若 `profileId` 命中，执行者 system_prompt 用该档案正文 + 固定执行约束；未命中则回退现有通用提示，并在任务上记录 `profileMissing=True`（仅元数据）。
- **权限不放开**：档案的 `tools` 字段在协作里一律忽略；执行者工具面仍是 `read_file/list_dir/find_files/grep + read_source + 受控写入`。

### 验收

- 绑定「质疑者」的任务，执行者提示包含其 `system_prompt` 正文。
- 不存在的 `profileId` 不报错、不阻断，回退通用提示。

---

## 2. B 阶段：共同事实包进入规划 / 执行 / 验收

### 目标

协调者、执行者、验收者看到同一份有界事实基线，减少虚构路径与「材料缺失」误判。

### 落法

- 新增配置 `collaboration_context_pack: bool = True`，环境变量 `VIBE_COLLABORATION_CONTEXT`（默认开；关闭后行为与 M31 完全一致）。
- `Session` 创建草案时（`tasks is None`）构建一次 `build_context_pack(workspace, goal, attachments)`：
  - 作为 `run.context_pack` 传给 `plan()`；
  - 随项目落库 `contextPack`（`to_dict()`，已带上限，不含全文件正文）。
- `AgentRunner.plan()`：提示中追加 `pack.render()`（≤1800 字）与「只能引用其中出现的 `evidenceId`；没有依据就明确写待确认」。
- `validate_plan()` 新增可选 `evidenceIds`（≤12，`ev-` 前缀格式）。
- `AgentRunner.__call()`：按任务取事实包条目（优先 `evidenceIds`，其次 `goal` 关键词命中，最后按包内顺序），≤12 条 / ≤6000 字，作为 `context` 注入执行者提示；要求「引用事实包条目时标注 `evidenceId`」。
- 验收提示同样带上该任务的 `context`，避免验收者要求提供「事实包里已经有的材料」。
- 未知 `evidenceId` 不阻断，只从注入集合里剔除；任务记录 `evidenceMissing` 数量（元数据）。

### 边界

- 事实包只读、有界（沿用 M31 常量）；不写盘、不发网络。
- 审计只记录 `contextItems` / `evidenceMissing` 数量，不记正文。

---

## 3. C 阶段：结构化验收 + 本地预检

### 目标

验收条件从「一句话」升级为「一句话 + 可机器核验的条件」，并在调用模型前先做确定性检查。

### 落法

- `acceptance` 支持两种形态（同一数组内可混用）：
  - 字符串：原样保留（旧计划兼容）；
  - 对象：`{"text": "必须有交付物", "check": {"type": "file_exists", "path": "report.md"}}`。
- 规范化后统一为 `{"text": str, "check": dict | None}`；`text` 必填、≤2000 字。
- 支持的 `check.type`（零依赖、只读 attempt 目录）：
  - `file_exists` — `{path}`
  - `file_min_bytes` — `{path, bytes}`（0–20 MB）
  - `file_contains` — `{path, text}`（字面量、区分大小写）
  - `file_not_contains` — `{path, text}`
  - `regex` — `{path, pattern}`（`re.search`，模式 ≤200 字，必须能编译）
- 校验期约束：`check.path` 必须属于该任务 `outputs`；结构非法的计划直接拒绝（`CollaborationError`），不静默丢条件。
- 新增 `run_local_checks(task, directory) -> {"ok": bool, "checks": [...]}`：
  - 在 `AgentRunner.__call__` 里 **执行者收尾后、验收模型调用前** 调用；
  - 未通过直接返回 `accepted=False`，`reason` 汇总失败条件（文件缺失 / 未命中 / 超限），**不消耗验收调用**；
  - `_attempt()` 在采纳 runner 结果前再复核一次（防 runner 实现被替换后绕过）。
- 任务详情保存 `validation`（`checks` 数组），只含条件与布尔结果，不含交付物正文。

### 验收

- `file_contains` 未命中时任务失败、错误信息包含路径与期望片段。
- 全部本地条件通过后才会发生验收模型调用（用假客户端断言调用次数）。

---

## 4. D 阶段：失败回流自动重试

### 目标

任务失败不再直接终局，而是带着失败原因自动重试有限次数，减少「整场重来」。

### 落法

- 新增配置 `collaboration_retries: int = 1`，环境变量 `VIBE_COLLABORATION_RETRIES`（0–3，默认 1 = 首次 + 自动重试 1 次）。
- `validate_plan(raw, max_attempts=...)`：任务落 `maxAttempts = clamp(1 + retries, 1, 3)`；计划里显式 `maxAttempts` 不允许越过上限。
- `_run()` 收口时，若 `state == "failed"` 且 `attempt < maxAttempts` 且未停止：
  - `lastFailure = task["error"]`（≤2000 字）；
  - `state = "pending"`、`error = ""`；
  - 继续调度循环，资源锁正常释放；
  - `collaboration.state` 事件带 `attempt` 与 `retrying=True`。
- `_attempt()` 把 `lastFailure` 注入执行者提示与验收提示，明确「上一次失败原因如下，逐条修正」。
- 只对 `failed` 重试：`cancelled / blocked / interrupted` 一律不重试，避免用户点了停止又被拉起来。
- 重试仍走审批：写盘审批语义不变（ADR-011）。

### 验收

- 第一次验收失败、第二次成功 → 项目最终 `succeeded`，`attempts == 2`，runner 收到 `lastFailure`。
- 连续失败到上限 → `failed`，`attempt == maxAttempts`，不再调度。

---

## 5. E 阶段：计划校验与界面

### 计划校验

- **交付物唯一**：同一版本内两个任务声明同一 `outputs` 路径 → 直接拒绝（避免静默覆盖）。
- **拒绝自依赖**：`dependsOn` 含自身时给出明确错误（不再只落到「存在循环」）。
- **保留既有**：1–24 任务、ID 唯一、目标非空、依赖存在且无环、超时 10–600 秒、交付物不覆盖 `inputs/` 与 `result.json`。

### 界面

- 计划卡任务行追加：绑定档案名（无则显示角色文本）、结构化条件标记（如「可核验 ×2」）、`第 n/最多次尝试`。
- 任务失败时展示 `lastFailure`（截断）与「将自动重试 / 已用尽重试」。
- `collaboration.state` 事件新增 `attempt`、`profileId`、`retrying`（全部元数据）。
- 不新增页签、不新增接口；`collaboration.tool` / `collaboration.stream` 不变。

---

## 6. 测试口径

沿用既有 `tests/__init__.py` 的环境隔离（自动剥离 `VIBE_*`）。

### 6.1 新增/更新用例

- `tests/test_collaboration.py`：
  - 档案绑定：`profileId` 合法/非法；命中时 system_prompt 进入执行者提示；未命中回退且 `profileMissing`。
  - 事实包：草案落库 `contextPack`；任务 `evidenceIds` 注入提示；未知 ID 只计数量。
  - 结构化验收：字符串兼容；非法 `check` 拒绝；`check.path` 不在 `outputs` 时拒绝。
  - 本地预检：五种 `check` 的正反例；预检失败不触发验收模型调用。
  - 重试：失败一次后成功；上限耗尽；`stop` 后不重试；`lastFailure` 注入下一次提示。
  - 计划校验：跨任务重复 `outputs` 拒绝；自依赖报错。
- `tests/test_collaboration_http.py`：详情返回新增字段；创建草案透传 `contextPack`；关闭配置时响应与改造前一致。

### 6.2 回归

| 包 | 目标 |
|---|---|
| `packages/agent-core` | 基线 1979 + 本轮新增 15 条 = **1994 OK（skipped=1）** |
| `apps/server` | **459 OK（skipped=25）** 不变 |
| `apps/desktop` | **16 passed** 不变 |
| 前端 | `node --check agent_core/host/ui/app.js` 通过 |

### 6.3 运行态

- 默认三角色存在时开一场协作：计划卡能看到档案绑定；执行失败一次后自动重试并成功；任务详情能看到逐项条件结果。
- 关闭 `VIBE_COLLABORATION`：相关端点、事件、数据库与工具面与改造前一致。

---

## 7. 明确不做

- 不改圆桌讨论（`agents/discussion.py`）的任何行为；M32 只做协作执行。
- 不做异构模型 / 每任务独立端点（留待 M33）。
- 不新增第三方依赖、不引入沙箱升级；结构化检查只读 attempt 目录。
- 不让事实包外发：审计只记条数与是否截断。
- 不改变关闭态的逐字节一致性：`VIBE_COLLABORATION=0` 时不建库、不注册端点、不发事件。
- 不新增 shell / MCP / 远程 / 子任务派生能力；执行者工具面不变。
- 不做跨项目并行、持久队列 worker、自动拆分子任务树。

---

## 8. 风险与回退

| 风险 | 处理 |
|---|---|
| 档案被删导致任务无法执行 | `profileId` 未命中回退通用提示，只记 `profileMissing`，不阻断 |
| 事实包拖慢草案创建 | 沿用 M31 五重上限（深度/文件数/单文件/条目/字符），并受 `VIBE_COLLABORATION_CONTEXT` 控制 |
| 本地预检写错导致误杀 | 只支持五种只读检查；结构非法在计划校验期拒绝；预检与模型验收是「与」关系 |
| 自动重试放大成本 | 默认仅 1 次、上限 3；`cancelled/blocked` 不重试；每次仍走审批 |
| 交付物冲突 | 计划校验期直接拒绝重复 `outputs` |
| 回退 | 设 `VIBE_COLLABORATION_RETRIES=0`、`VIBE_COLLABORATION_CONTEXT=0` 即回到 M31 行为；旧库记录（字符串验收、无 `profileId`）仍可读可跑 |

---

## 9. 交付物清单

| 类型 | 文件 |
|---|---|
| 代码 | `collaboration/service.py`、`collaboration/agent.py`、`config.py` |
| 接口 | `host/session.py`、`host/server.py`（草案创建传事实包）、`host/protocol.py`（字段说明） |
| 界面 | `host/ui/app.js`、`host/ui/styles.css` |
| 测试 | `tests/test_collaboration.py`、`tests/test_collaboration_http.py` |
| 文档 | 本文件、`docs/ARCHITECTURE.md`（ADR-061）、根 `README.md`、`packages/agent-core/README.md`、`.env.example` |

---

## 10. 交付与实测记录（2026-11-18）

### 10.1 实测数字

| 检查 | 结果 |
|---|---|
| `python -m unittest discover -s tests -q`（`packages/agent-core`） | **1994 tests OK（skipped=1）**；基线 1979 + 新增 15 |
| `python -m unittest discover -s tests -t . -q`（`apps/server`） | **459 tests OK（skipped=25）**，与开工基线一致 |
| `node --test "tests/*.test.js"`（`apps/desktop`） | **16 passed** |
| `node --check agent_core/host/ui/app.js` | 通过 |

新增测试分布：`tests/test_collaboration.py` 的 `CollaborationUpgradeTests`（9 条）与
`AgentRunnerUpgradeTests`（4 条），`tests/test_collaboration_http.py` 的草案事实包
用例 2 条。

### 10.2 落盘要点

- 新增配置：`collaboration_context_pack`（`VIBE_COLLABORATION_CONTEXT`，默认 `True`）、
  `collaboration_retries`（`VIBE_COLLABORATION_RETRIES`，默认 `1`，服务端夹到 0–3）；
- `CollaborationService` 新增 `retries` 参数（默认 0，宿主按配置传入），旧测试与旧库
  行为不变；任务新增 `profileId` / `profileName` / `evidenceIds` / `maxAttempts` /
  `lastFailure` / `validation`，缺省值保证旧项目可直接运行；
- 验收条件在 `validate_plan()` 统一规范化为 `{text, check}`，旧字符串自动转换；
  跨任务重复 `outputs`、自依赖、非法 `check` 均在计划期拒绝；
- 失败重试只回流 `failed`；`stop` / `blocked` / `interrupted` 不重试，写盘审批语义不变；
- 事件 `collaboration.state` 追加 `attempt / profileId / retrying`，审计仍只记状态。

### 10.3 回退

- `VIBE_COLLABORATION_CONTEXT=0`：不构建、不落库、不注入事实包。
- `VIBE_COLLABORATION_RETRIES=0`：任务总尝试次数回到 1，行为与 M31 一致。
- 两者同时关闭等价于 M31；关闭 `VIBE_COLLABORATION` 时端点、事件、库表、工具面
  与改造前逐字节一致。
