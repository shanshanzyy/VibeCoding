# 多智能体角色自动识别——可修改功能点分析

> 分析对象：`attachments/多智能体角色自动识别-实施方案.md`
> 分析者角色：分析者
> 目的：拆分文档内容，识别其中涉及的角色动态生成、预览确认、手动模式、内置角色播种等可修改功能点及当前实现方式，输出结构化分析。

---

## 一、文档概览

该文档是一份**实施方案**，描述如何把多智能体讨论的参与者来源从「固定内置三角色」改为「按议题自动识别角色」。核心诉求（[ev-05680e5c]）：不要固定「架构师 / 务实派 / 质疑者」三类角色，而是根据议题自动识别需要哪些任务/视角来对话。

已确认的取舍（[ev-346fe036]、[ev-c22bcd85]、[ev-2ffdb21d]、[ev-57bbd991]）：
- 角色按议题**动态生成临时角色**（不落盘、不污染智能体库）；
- 生成后**先预览确认**（可删减/改名），再开始讨论；
- 内置三角色**不再自动播种**；已存在的档案不删除，手动模式仍可用。

目标（[ev-991b6cf4]、[ev-4b7f00a7]、[ev-a8bbf9a3]、[ev-647a0a55]）：
- 用户只填议题即可发起讨论；系统用一次模型调用识别 2–4 个贴合议题的角色（名称 / 关注任务 / 发言提示词）+ 1 个主持人，给出预览供确认。
- 临时角色随讨论快照持久化，刷新、续跑、重开详情都能还原；不写入 `.vibe/agents.json`。
- 手动选人模式保留为高级选项；`VIBE_MULTI_AGENT=0` 时行为完全不变。
- 新工作区不再出现架构师/务实派/质疑者。

---

## 二、可修改功能点清单（总览）

| # | 功能点 | 所属模块/文件 | 当前实现方式 | 可修改性 |
|---|--------|--------------|--------------|----------|
| F1 | 动态角色生成（模型优先） | `agents/planner.py`（新增） | 一次 `client.chat` 调用，temperature=0.2，输出 JSON | 高 |
| F2 | 规则兜底生成 | `agents/planner.py`（新增） | 议题关键词计分选前 3 类任务 | 高 |
| F3 | 角色校验与规范化 | `agents/planner.py`（新增） | 2–4 人、去重、主持人不重名、字段长度限制 | 中 |
| F4 | 预览确认（删减/改名） | `host/ui/index.html` + `app.js` | 预览区勾选框 + 名称输入框 + 主持人下拉 | 高 |
| F5 | 手动模式（高级选项） | `host/ui/index.html` + `app.js` | `#disc-mode` 下拉 auto/manual 切换 | 中 |
| F6 | 内置角色播种移除 | `agents/profile.py`、`agents/store.py`、`host/session.py` | 删除 `DEFAULT_PROFILE_SEEDS` / `default_profiles()` / `seed_default_profiles()` | 中 |
| F7 | 临时角色注入引擎 | `agents/discussion.py` | `start(extra_profiles=...)` 在 `_validate` 前注册 | 中 |
| F8 | 临时角色快照持久化 | `agents/discussion.py` | `profile_snapshot` 自然包含临时角色；resume 按快照回填 | 低（已具备） |
| F9 | 规划 API 端点 | `host/server.py` + `session.py` | `POST /api/discussions/plan` | 中 |
| F10 | 讨论启动携带 plan | `host/session.py` | `discussion_start` 解析并校验 `payload.plan` | 中 |
| F11 | 协议/接口说明 | `host/protocol.py` | 补充 plan 端点与 `plan` 字段说明 | 低 |
| F12 | 功能开关 | 环境变量 | `VIBE_MULTI_AGENT=0` 时 fail-closed、无 plan 端点 | 低（不改） |

---

## 三、逐项详细分析

### F1 动态角色生成（模型优先）

- **位置**：`packages/agent-core/agent_core/agents/planner.py`（新增文件），`plan_roles(topic, client, *, max_participants=3)`。
- **当前实现方式**：
  - 纯标准库，复用 `discussion._extract_json` 与上下文包裹工具。
  - 一次 `client.chat(messages, tools=None, temperature=0.2)`；系统提示要求「按议题列出必须被回答的具体任务/专业视角，不要套用固定的泛化角色」。
  - 输出 JSON：`{"rationale":"…","participants":[{"name","role","focus","systemPrompt"}],"moderator":{…}}`。
  - 产出角色 id 由调用方分配（`auto-1`…），planner 不接触 id。
- **可修改点**：
  - `max_participants` 默认 3（范围 2–4），可调。
  - 系统提示词文案（决定识别质量）。
  - `temperature=0.2` 采样参数。
  - 输出 JSON 字段名（`systemPrompt` 等）与 `PlanRole` 字段映射。
  - 是否复用 `discussion._extract_json`（耦合点）。

### F2 规则兜底生成

- **位置**：`planner.py` 内 `plan_roles` 第 3 步。
- **当前实现方式**：按议题关键词计分选前 3 类任务，共 7 类：
  1. 性能与容量（性能/慢/延迟/吞吐/内存）
  2. 安全与权限（安全/权限/注入/密钥/审计）
  3. 数据与迁移（数据/迁移/存储/数据库/兼容）
  4. 交互与可用性（前端/界面/交互/样式/体验）
  5. 测试与回归（测试/回归/质量/覆盖率）
  6. 发布与运维（部署/发布/监控/回滚）
  7. 文档与规范（文档/规范/说明）
  - 命中不足 2 个时补「目标与约束对齐」「实现方案与代价」「验证与回归」。
  - 主持人为「主持人：归纳分歧并裁决」。
- **可修改点**：
  - 关键词表（类别名、关键词列表）可增删改。
  - 兜底补充角色文案。
  - 主持人默认文案。
  - 计分规则（当前为简单命中计数）。

### F3 角色校验与规范化

- **位置**：`planner.py` 第 2 步。
- **当前实现方式**：
  - 2–4 个参与者；名称去重（重名自动加序号）；moderator 不得与参与者同名。
  - 字段长度限制：name ≤ 24、role ≤ 60、focus ≤ 120、systemPrompt ≤ 4000。
- **可修改点**：
  - 数量上下限（2–4）。
  - 各字段长度上限。
  - 重名去重策略（自动加序号 vs 拒绝）。
  - 主持人重名处理策略。

### F4 预览确认（删减/改名）

- **位置**：`host/ui/index.html`（L687–L705 讨论表单改造）+ `app.js` + `styles.css`。
- **当前实现方式**：
  - 预览区 `#disc-plan-box`（初始隐藏），含 `#disc-plan-list`（每行：勾选框 + 名称输入框 + 定位/任务文案）、`#disc-plan-moderator`（主持人下拉，来自勾选角色）、`#disc-plan-note`（规划依据/兜底提示）。
  - 按钮「重新识别」`#btn-disc-replan` 与「开始讨论」`#btn-disc-launch`（勾选 <2 人时禁用）。
  - `requestPlan()` 调 `POST /api/discussions/plan`，渲染可删减/改名的预览；`launchPlanned()` 组装 `plan`（按勾选过滤、名称取输入框、主持人校验）后调 `POST /api/discussions`。
- **可修改点**：
  - 预览区每行展示字段（勾选、名称、定位、任务）。
  - 主持人下拉来源（仅勾选角色）。
  - 最小勾选人数（当前 2）。
  - 预览区文案（「仅用于本场讨论」提示）。
  - 是否允许在预览中编辑 `focus`/`systemPrompt`（当前仅名称可改）。

### F5 手动模式（高级选项）

- **位置**：`host/ui/index.html` + `app.js`。
- **当前实现方式**：
  - 新增「角色来源」下拉 `#disc-mode`：`auto`（默认）/ `manual`。
  - `auto` 隐藏 `#disc-participants` 与 `#disc-moderator`，显示预览区。
  - `manual` 保持原选人渲染逻辑；档案为空时提示「可切到自动识别，或先创建智能体」。
  - 原「开始讨论」按钮在 `auto` 下语义改为「识别角色并预览」。
- **可修改点**：
  - 默认模式（当前 `auto`）。
  - 空档案提示文案。
  - 手动模式是否仍允许发起（当前保留）。
  - 模式切换时的状态保留/清空策略。

### F6 内置角色播种移除

- **位置**：`agents/profile.py`、`agents/store.py`、`host/session.py`（L1276–L1282 调用点）。
- **当前实现方式**：
  - 删除 `session.agent_profiles()` 中的 `seed_default_profiles(store)` 调用与 import。
  - 删除 `profile.py` 的 `DEFAULT_PROFILE_SEEDS`、`default_profiles()` 及 `__all__` 条目。
  - 删除 `store.py` 的 `seed_default_profiles()` 及导出。
  - 已存在的 `.vibe/agents.json` 不做任何删除或改写；用户仍可在「智能体」页签手动删除。
  - 同步更新 README 中「空工作区播种三角色」说明。
- **可修改点**：
  - 是否保留 `DEFAULT_PROFILE_SEEDS` 常量（当前删除）。
  - 是否对已有档案做迁移/提示（当前不删除）。
  - README 说明文案。

### F7 临时角色注入引擎

- **位置**：`agents/discussion.py`，`DiscussionEngine.start(..., extra_profiles: Sequence[AgentProfile] = ())`。
- **当前实现方式**：
  - 在 `_validate` 之前把 `extra_profiles` 注册进 `self.profiles`（id 冲突时跳过，保留已有档案），保证 `_validate`、发言、主持人查找都能拿到。
  - 不做其他讨论逻辑改动。
- **可修改点**：
  - id 冲突策略（当前跳过）。
  - 注入时机（当前在 `_validate` 前）。
  - 是否允许覆盖已有档案（当前保留已有）。

### F8 临时角色快照持久化

- **位置**：`agents/discussion.py`。
- **当前实现方式**：
  - `profile_snapshot` 原逻辑（每个参与者 + 主持人 `to_dict()`）自然包含临时角色。
  - `resume` 已有「按快照回填 `self.profiles`」逻辑（L1211–L1213），无需改动。
- **可修改点**：低。该能力已具备，仅依赖 F7 的注入正确性。

### F9 规划 API 端点

- **位置**：`host/server.py` + `host/session.py`。
- **当前实现方式**：
  - `session.discussion_plan(payload) -> dict`：`_require_multi_agent()`；`topic` 必填（空 → 400）；调 `plan_roles(topic, self.agent.client)`，把 `PlanRole` 映射为带 id 的 `AgentProfile`（工具取 `readonly_tool_names()`，`enabled=True`）。
  - 返回 `{ok, plan:{rationale, source, participants[{id,name,role,focus,systemPrompt}], moderator{id,name,role,focus,systemPrompt}}}`。
  - 规划本身不写任何文件、不建讨论记录。
  - 路由：`POST /api/discussions/plan`（`len(parts)==3` 且 `parts[2]=="plan"`）→ `session.discussion_plan(body)`；放在详情 GET 分支之前，避免被当作讨论 id。
- **可修改点**：
  - 路由匹配条件（`parts[2]=="plan"`）。
  - 返回结构字段名。
  - 是否允许空 topic 走兜底（当前 400）。
  - 工具集 `readonly_tool_names()` 的选取。

### F10 讨论启动携带 plan

- **位置**：`host/session.py`，`discussion_start(payload)`。
- **当前实现方式**：
  - 若 `payload.plan` 存在：解析并校验（2–4 人、id 形如 `auto-\d+` 或以 `auto-` 开头、名称非空且唯一、提示词 ≤ 8KB、主持人必须在名单内且不是参与者之外的 id），构造 `AgentProfile` 列表；`participants` / `moderator` 以 plan 为准，忽略请求里的同名字段。
  - 给 `_discussion_worker` 的 `start` kwargs 增加 `extra_profiles`；`_discussion_new_engine` 不变。
  - 无 `plan` 时走现有路径（手动模式），行为不变。
- **可修改点**：
  - plan 校验规则（id 前缀、提示词上限 8KB、主持人约束）。
  - 是否忽略请求同名字段（当前以 plan 为准）。
  - 非法 plan 处理（当前 400 且不建讨论）。

### F11 协议/接口说明

- **位置**：`host/protocol.py`。
- **当前实现方式**：补充两条接口说明——plan 端点；`POST /api/discussions` 新增可选 `plan` 字段及其校验规则。
- **可修改点**：低，纯文档性。

### F12 功能开关

- **位置**：环境变量 `VIBE_MULTI_AGENT`。
- **当前实现方式**：`VIBE_MULTI_AGENT=0` 时讨论入口/端点仍 fail-closed，无 plan 端点；行为完全不变。
- **可修改点**：低（明确不改）。

---

## 四、数据流与依赖关系

```
议题(topic)
   │
   ├─(auto) POST /api/discussions/plan ──► session.discussion_plan
   │                                          │
   │                                          └─► plan_roles(topic, client)
   │                                                 ├─ 模型优先 (F1)
   │                                                 ├─ 校验 (F3)
   │                                                 └─ 规则兜底 (F2)
   │                                                      │
   │                                                      ▼
   │                                            预览 plan（F4 渲染，可删减/改名）
   │                                                      │
   └─(确认) POST /api/discussions (携带 plan) ──► session.discussion_start
                                                      │
                                                      └─► DiscussionEngine.start(extra_profiles=...)  (F7)
                                                              │
                                                              └─► profileSnapshot 落盘 (F8)
                                                                      │
                                                                      └─► resume 按快照回填 (F8)

(manual) POST /api/discussions (无 plan) ──► 现有路径，行为不变 (F5)

VIBE_MULTI_AGENT=0 ──► fail-closed，无 plan 端点 (F12)
```

依赖要点：
- F1/F2/F3 均在新增 `planner.py`，相互独立但共用 `PlanRole`/`RolePlan` 数据结构。
- F7 依赖 F10 传入的 `extra_profiles`；F8 依赖 F7 注入正确。
- F4 依赖 F9 返回的 plan 结构；F10 依赖 F4 组装后的 plan。
- F6 与 F1–F5 无直接耦合，但共同影响「新工作区无三角色」这一验收目标。

---

## 五、验收标准映射

| 验收点 | 对应功能点 | 文档依据 |
|--------|-----------|----------|
| 分析文件已生成且非空 | 本文件 | — |
| 分析包含动态角色生成相关说明 | F1/F2/F3 | 第四节 1) |
| 分析包含预览确认相关说明 | F4 | 第五节 5) |
| 模型返回合法 JSON → 2–4 角色、moderator 不重名、source=="model" | F1/F3 | 五、单测 |
| 模型坏 JSON/异常/数量越界 → 规则兜底且 2–4、source=="rule" | F2/F3 | 五、单测 |
| 关键词命中 → 任务聚焦包含对应类别 | F2 | 五、单测 |
| 生成名称不含「架构师/务实派/质疑者」 | F1/F2/F6 | 五、单测 |
| start(extra_profiles=...) 可启动并落盘 profileSnapshot | F7/F8 | 五、单测 |
| 续跑后临时角色名称/提示词仍来自快照 | F8 | 五、单测 |
| 删除原播种测试，断言不再播种 | F6 | 五、单测 |
| POST /api/discussions/plan 返回 plan；空 topic 400；VIBE_MULTI_AGENT=0 400 | F9/F12 | 五、单测 |
| POST /api/discussions 携带 plan → 详情 profileSnapshot 含自动角色；agents.json 未创建/修改 | F7/F8/F10 | 五、单测 |
| plan 非法（1 人/重名/主持人不在名单）→ 400 且不建讨论 | F10 | 五、单测 |
| 界面契约（disc-mode、disc-plan-box、btn-disc-replan、btn-disc-launch、默认 auto） | F4/F5 | 五、单测 |
| 端到端：识别→预览→删改→开始→详情含临时角色、agents.json 未变化 | F4/F7/F8/F9/F10 | 五、端到端 |
| 手动模式空档案提示；创建后正常发起 | F5 | 五、端到端 |
| VIBE_MULTI_AGENT=0 重启：fail-closed、无 plan 端点 | F12 | 五、端到端 |

---

## 六、风险与限制

- **规划多一次模型调用**：仅在用户点「识别」时发生，失败自动走规则兜底，不阻塞开始；草稿可反复重新识别。
- **临时角色不进档案库**：用户可能误以为已保存；预览区文案明确「仅用于本场讨论」。若后续要复用，另行做「保存为智能体」。
- **旧档案残留**：已有工作区仍保留三角色，符合「不删除」的确认；新工作区不再生成。
- **回滚**：改动集中在 planner.py、discussion.py 的 start 注入、session/server 路由、三份 UI 文件、profile/store 播种代码与测试，可按文件还原。

---

## 七、结论

该文档围绕「按议题自动识别角色」这一核心改动，共识别出 **12 个可修改功能点**，其中：
- **高可修改性**：F1（模型优先生成）、F2（规则兜底）、F4（预览确认）。
- **中可修改性**：F3（校验）、F5（手动模式）、F6（播种移除）、F7（注入引擎）、F9（规划端点）、F10（启动携带 plan）。
- **低可修改性**：F8（快照持久化，已具备）、F11（协议说明）、F12（功能开关，明确不改）。

核心改动集中在新增 `planner.py`（F1/F2/F3）、`discussion.py` 的 `start` 注入（F7）、`session.py`/`server.py` 路由（F9/F10）、三份 UI 文件（F4/F5）、`profile.py`/`store.py` 播种移除（F6）。所有改动均可按文件还原，风险可控。
