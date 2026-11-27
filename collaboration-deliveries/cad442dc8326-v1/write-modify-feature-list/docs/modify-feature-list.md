# 可修改功能清单

> 依据：`inputs/analyze-feature-doc/analysis/feature-analysis.md`（分析对象：`attachments/多智能体角色自动识别-实施方案.md`）
> 用途：梳理「多智能体讨论：按议题自动识别角色与任务」实施方案中涉及的可修改功能点，逐项说明功能名称、当前行为、可修改项、修改方式、影响范围与注意事项。

---

## 一、总览

| # | 功能名称 | 所属模块/文件 | 可修改性 |
|---|----------|--------------|----------|
| F1 | 动态角色生成（模型优先） | `agents/planner.py`（新增） | 高 |
| F2 | 规则兜底生成 | `agents/planner.py`（新增） | 高 |
| F3 | 角色校验与规范化 | `agents/planner.py`（新增） | 中 |
| F4 | 预览确认（删减/改名） | `host/ui/index.html` + `app.js` | 高 |
| F5 | 手动模式（高级选项） | `host/ui/index.html` + `app.js` | 中 |
| F6 | 内置角色播种移除 | `agents/profile.py`、`agents/store.py`、`host/session.py` | 中 |
| F7 | 临时角色注入引擎 | `agents/discussion.py` | 中 |
| F8 | 临时角色快照持久化 | `agents/discussion.py` | 低（已具备） |
| F9 | 规划 API 端点 | `host/server.py` + `session.py` | 中 |
| F10 | 讨论启动携带 plan | `host/session.py` | 中 |
| F11 | 协议/接口说明 | `host/protocol.py` | 低 |
| F12 | 功能开关 | 环境变量 `VIBE_MULTI_AGENT` | 低（明确不改） |

---

## 二、逐项说明

### F1 动态角色生成（模型优先）

- **功能名称**：动态角色生成（模型优先）
- **当前行为**：
  - 新增 `packages/agent-core/agent_core/agents/planner.py`，提供 `plan_roles(topic, client, *, max_participants=3) -> RolePlan`。
  - 纯标准库实现，复用 `discussion._extract_json` 与上下文包裹工具。
  - 一次 `client.chat(messages, tools=None, temperature=0.2)`；系统提示要求「按议题列出必须被回答的具体任务/专业视角，不要套用固定的泛化角色」。
  - 输出 JSON：`{"rationale":"…","participants":[{"name","role","focus","systemPrompt"}],"moderator":{…}}`。
  - 产出角色 id 由调用方分配（`auto-1`…），planner 不接触 id。
- **可修改项**：
  - `max_participants` 默认值（当前 3，范围 2–4）。
  - 系统提示词文案（决定识别质量）。
  - `temperature=0.2` 采样参数。
  - 输出 JSON 字段名（如 `systemPrompt`）与 `PlanRole` 字段映射。
  - 是否复用 `discussion._extract_json`（耦合点）。
- **修改方式**：直接修改 `planner.py` 中 `plan_roles` 的参数默认值、系统提示字符串、`client.chat` 的 `temperature` 参数，以及 `PlanRole`/`RolePlan` 数据类字段与 JSON 解析映射。
- **影响范围与注意事项**：
  - 影响识别质量与输出结构；改动字段名需同步 F4 预览渲染与 F9/F10 的 plan 结构。
  - `max_participants` 调大需同步 F3 校验上限（2–4）与 F10 启动校验。
  - 复用 `_extract_json` 属内部耦合，改动需回归 `tests/test_planner.py`。

### F2 规则兜底生成

- **功能名称**：规则兜底生成
- **当前行为**：
  - 模型失败 / JSON 非法 / 数量越界时，按议题关键词计分选前 3 类任务，共 7 类：
    1. 性能与容量（性能/慢/延迟/吞吐/内存）
    2. 安全与权限（安全/权限/注入/密钥/审计）
    3. 数据与迁移（数据/迁移/存储/数据库/兼容）
    4. 交互与可用性（前端/界面/交互/样式/体验）
    5. 测试与回归（测试/回归/质量/覆盖率）
    6. 发布与运维（部署/发布/监控/回滚）
    7. 文档与规范（文档/规范/说明）
  - 命中不足 2 个时补「目标与约束对齐」「实现方案与代价」「验证与回归」。
  - 主持人为「主持人：归纳分歧并裁决」。
- **可修改项**：
  - 关键词表（类别名、关键词列表）可增删改。
  - 兜底补充角色文案。
  - 主持人默认文案。
  - 计分规则（当前为简单命中计数）。
- **修改方式**：修改 `planner.py` 中兜底分支的关键词映射表、补充角色文案、主持人文案与计分逻辑。
- **影响范围与注意事项**：
  - 影响 `source=="rule"` 时的角色质量与测试断言（`tests/test_planner.py` 关键词命中用例）。
  - 关键词表改动需同步单测中的关键词命中断言。
  - 兜底角色文案需符合「不出现架构师/务实派/质疑者」的验收约束。

### F3 角色校验与规范化

- **功能名称**：角色校验与规范化
- **当前行为**：
  - 2–4 个参与者；名称去重（重名自动加序号）；moderator 不得与参与者同名。
  - 字段长度限制：name ≤ 24、role ≤ 60、focus ≤ 120、systemPrompt ≤ 4000。
- **可修改项**：
  - 数量上下限（2–4）。
  - 各字段长度上限。
  - 重名去重策略（自动加序号 vs 拒绝）。
  - 主持人重名处理策略。
- **修改方式**：修改 `planner.py` 第 2 步校验逻辑中的数量边界、长度上限常量与去重策略。
- **影响范围与注意事项**：
  - 数量上限需与 F1 的 `max_participants` 及 F10 启动校验保持一致。
  - 长度上限改动需同步 F10 的提示词 ≤ 8KB 校验与 F4 预览输入框 `maxlength`。
  - 去重策略改动会影响 `tests/test_planner.py` 的重名用例。

### F4 预览确认（删减/改名）

- **功能名称**：预览确认（删减/改名）
- **当前行为**：
  - 讨论表单改造（`index.html` L687–L705）：新增「角色来源」下拉 `#disc-mode`；`auto` 模式隐藏 `#disc-participants` 与 `#disc-moderator`，显示预览区 `#disc-plan-box`（初始隐藏）。
  - 预览区含 `#disc-plan-list`（每行：勾选框 + 名称输入框 + 定位/任务文案）、`#disc-plan-moderator`（主持人下拉，来自勾选角色）、`#disc-plan-note`（规划依据/兜底提示）。
  - 按钮「重新识别」`#btn-disc-replan` 与「开始讨论」`#btn-disc-launch`（勾选 <2 人时禁用）。
  - `requestPlan()` 调 `POST /api/discussions/plan`，渲染可删减/改名的预览；`launchPlanned()` 组装 `plan`（按勾选过滤、名称取输入框、主持人校验）后调 `POST /api/discussions`。
- **可修改项**：
  - 预览区每行展示字段（勾选、名称、定位、任务）。
  - 主持人下拉来源（仅勾选角色）。
  - 最小勾选人数（当前 2）。
  - 预览区文案（「仅用于本场讨论」提示）。
  - 是否允许在预览中编辑 `focus`/`systemPrompt`（当前仅名称可改）。
- **修改方式**：修改 `index.html` 预览区 DOM 结构、`app.js` 的 `requestPlan()`/`launchPlanned()` 渲染与组装逻辑、`styles.css` 的 `.disc-plan-*` 样式。
- **影响范围与注意事项**：
  - 依赖 F9 返回的 plan 结构；改动字段需同步 F1 输出与 F10 组装。
  - 最小勾选人数改动需同步 F10 的 2–4 人校验。
  - 界面契约（`disc-mode`、`disc-plan-box`、`btn-disc-replan`、`btn-disc-launch`、默认 `auto`）由 `tests/test_host.py` 断言，改动需同步。

### F5 手动模式（高级选项）

- **功能名称**：手动模式（高级选项）
- **当前行为**：
  - 新增「角色来源」下拉 `#disc-mode`：`auto`（默认）/ `manual`。
  - `auto` 隐藏 `#disc-participants` 与 `#disc-moderator`，显示预览区。
  - `manual` 保持原选人渲染逻辑；档案为空时提示「可切到自动识别，或先创建智能体」。
  - 原「开始讨论」按钮在 `auto` 下语义改为「识别角色并预览」。
- **可修改项**：
  - 默认模式（当前 `auto`）。
  - 空档案提示文案。
  - 手动模式是否仍允许发起（当前保留）。
  - 模式切换时的状态保留/清空策略。
- **修改方式**：修改 `index.html` 的 `#disc-mode` 默认 `selected`、`app.js` 的 `setDiscMode()` 切换逻辑与空档案提示文案。
- **影响范围与注意事项**：
  - 默认模式改动需同步 `tests/test_host.py` 中「`disc-mode` 默认 `auto`」断言。
  - 手动模式保留与否影响「手动选人模式保留为高级选项」这一目标（[ev-647a0a55]）。
  - 模式切换状态策略影响用户体验，需回归端到端第 4 步。

### F6 内置角色播种移除

- **功能名称**：内置角色播种移除
- **当前行为**：
  - 删除 `session.agent_profiles()` 中的 `seed_default_profiles(store)` 调用与 import（`session.py` L1276–L1282）。
  - 删除 `profile.py` 的 `DEFAULT_PROFILE_SEEDS`、`default_profiles()` 及 `__all__` 条目。
  - 删除 `store.py` 的 `seed_default_profiles()` 及导出。
  - 已存在的 `.vibe/agents.json` 不做任何删除或改写；用户仍可在「智能体」页签手动删除。
  - 同步更新 README 中「空工作区播种三角色」说明。
- **可修改项**：
  - 是否保留 `DEFAULT_PROFILE_SEEDS` 常量（当前删除）。
  - 是否对已有档案做迁移/提示（当前不删除）。
  - README 说明文案。
- **修改方式**：删除 `profile.py`/`store.py`/`session.py` 中相关定义与调用，更新 README 说明。
- **影响范围与注意事项**：
  - 影响「新工作区不再出现架构师/务实派/质疑者」验收目标（[ev-57bbd991]）。
  - 删除原播种测试（`test_seed_*`），改为断言 `seed_default_profiles` 不存在/`agent_profiles` 不再播种。
  - 已有档案不删除，符合「不删除」确认；若保留常量需同步 `__all__` 与测试。

### F7 临时角色注入引擎

- **功能名称**：临时角色注入引擎
- **当前行为**：
  - `DiscussionEngine.start(..., extra_profiles: Sequence[AgentProfile] = ())`。
  - 在 `_validate` 之前把 `extra_profiles` 注册进 `self.profiles`（id 冲突时跳过，保留已有档案），保证 `_validate`、发言、主持人查找都能拿到。
  - 不做其他讨论逻辑改动。
- **可修改项**：
  - id 冲突策略（当前跳过）。
  - 注入时机（当前在 `_validate` 前）。
  - 是否允许覆盖已有档案（当前保留已有）。
- **修改方式**：修改 `discussion.py` 中 `start` 的 `extra_profiles` 注册逻辑（冲突处理、注入位置）。
- **影响范围与注意事项**：
  - 依赖 F10 传入的 `extra_profiles`；注入正确性决定 F8 快照是否包含临时角色。
  - 冲突策略改动需回归 `tests/test_discussion.py` 的 `start(extra_profiles=...)` 用例。
  - 注入时机改动需保证 `_validate`、发言、主持人查找均能拿到临时档案。

### F8 临时角色快照持久化

- **功能名称**：临时角色快照持久化
- **当前行为**：
  - `profile_snapshot` 原逻辑（每个参与者 + 主持人 `to_dict()`）自然包含临时角色。
  - `resume` 已有「按快照回填 `self.profiles`」逻辑（L1211–L1213），无需改动。
- **可修改项**：低。该能力已具备，仅依赖 F7 的注入正确性。
- **修改方式**：通常无需改动；若需调整快照字段，修改 `discussion.py` 的 `profile_snapshot` 与 `resume` 回填逻辑。
- **影响范围与注意事项**：
  - 依赖 F7 注入正确；改动需回归 `tests/test_discussion.py` 的续跑用例（临时角色名称/提示词仍来自快照）。
  - 快照字段改动需同步 F9 返回结构与详情接口展示。

### F9 规划 API 端点

- **功能名称**：规划 API 端点
- **当前行为**：
  - `session.discussion_plan(payload) -> dict`：`_require_multi_agent()`；`topic` 必填（空 → 400）；调 `plan_roles(topic, self.agent.client)`，把 `PlanRole` 映射为带 id 的 `AgentProfile`（工具取 `readonly_tool_names()`，`enabled=True`）。
  - 返回 `{ok, plan:{rationale, source, participants[{id,name,role,focus,systemPrompt}], moderator{id,name,role,focus,systemPrompt}}}`。
  - 规划本身不写任何文件、不建讨论记录。
  - 路由：`POST /api/discussions/plan`（`len(parts)==3` 且 `parts[2]=="plan"`）→ `session.discussion_plan(body)`；放在详情 GET 分支之前，避免被当作讨论 id。
- **可修改项**：
  - 路由匹配条件（`parts[2]=="plan"`）。
  - 返回结构字段名。
  - 是否允许空 topic 走兜底（当前 400）。
  - 工具集 `readonly_tool_names()` 的选取。
- **修改方式**：修改 `server.py` 路由分支与 `session.py` 的 `discussion_plan` 实现。
- **影响范围与注意事项**：
  - 路由匹配条件改动需避免与详情 GET 分支冲突（`parts[2]=="plan"` 放在详情之前）。
  - 返回结构字段名改动需同步 F4 预览渲染与 F10 组装。
  - 空 topic 处理（当前 400）由 `tests/test_discussion_http.py` 断言；`VIBE_MULTI_AGENT=0` 时无 plan 端点（400）。

### F10 讨论启动携带 plan

- **功能名称**：讨论启动携带 plan
- **当前行为**：
  - 若 `payload.plan` 存在：解析并校验（2–4 人、id 形如 `auto-\d+` 或以 `auto-` 开头、名称非空且唯一、提示词 ≤ 8KB、主持人必须在名单内且不是参与者之外的 id），构造 `AgentProfile` 列表；`participants` / `moderator` 以 plan 为准，忽略请求里的同名字段。
  - 给 `_discussion_worker` 的 `start` kwargs 增加 `extra_profiles`；`_discussion_new_engine` 不变。
  - 无 `plan` 时走现有路径（手动模式），行为不变。
- **可修改项**：
  - plan 校验规则（id 前缀、提示词上限 8KB、主持人约束）。
  - 是否忽略请求同名字段（当前以 plan 为准）。
  - 非法 plan 处理（当前 400 且不建讨论）。
- **修改方式**：修改 `session.py` 的 `discussion_start` 中 plan 解析与校验逻辑。
- **影响范围与注意事项**：
  - 校验规则需与 F3 校验、F4 最小勾选人数保持一致。
  - 非法 plan 处理（400 且不建讨论）由 `tests/test_discussion_http.py` 断言（1 人/重名/主持人不在名单）。
  - 无 plan 路径行为不变，需回归手动模式端到端。

### F11 协议/接口说明

- **功能名称**：协议/接口说明
- **当前行为**：补充两条接口说明——plan 端点；`POST /api/discussions` 新增可选 `plan` 字段及其校验规则。
- **可修改项**：低，纯文档性。
- **修改方式**：修改 `protocol.py` 中的接口说明文本。
- **影响范围与注意事项**：仅文档性，不影响运行逻辑；改动需与 F9/F10 实际行为一致。

### F12 功能开关

- **功能名称**：功能开关
- **当前行为**：`VIBE_MULTI_AGENT=0` 时讨论入口/端点仍 fail-closed，无 plan 端点；行为完全不变。
- **可修改项**：低（明确不改）。
- **修改方式**：不改动。
- **影响范围与注意事项**：`VIBE_MULTI_AGENT=0` 时行为完全不变（[ev-647a0a55]）；由 `tests/test_discussion_http.py` 与端到端第 5 步断言。

---

## 三、数据流与依赖关系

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

## 四、修改优先级与风险提示

- **高优先级（高可修改性）**：F1（模型优先生成）、F2（规则兜底）、F4（预览确认）——直接影响识别质量与用户交互，改动需重点回归。
- **中优先级**：F3（校验）、F5（手动模式）、F6（播种移除）、F7（注入引擎）、F9（规划端点）、F10（启动携带 plan）——涉及边界与契约，改动需同步测试。
- **低优先级**：F8（快照持久化，已具备）、F11（协议说明）、F12（功能开关，明确不改）。

**通用注意事项**：
- 所有改动集中在 `planner.py`、`discussion.py` 的 `start` 注入、`session.py`/`server.py` 路由、三份 UI 文件、`profile.py`/`store.py` 播种代码与测试，可按文件还原（回滚风险可控）。
- 规划多一次模型调用仅在用户点「识别」时发生，失败自动走规则兜底，不阻塞开始。
- 临时角色不进档案库，预览区文案明确「仅用于本场讨论」；若后续要复用，另行做「保存为智能体」。
- 已有工作区仍保留三角色（不删除），新工作区不再生成。
