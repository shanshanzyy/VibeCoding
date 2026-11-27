# 上下文 + 记忆增强（B1 → B2 → C）实施计划 — 结构化分析笔记

> 分析对象：`attachments/上下文与记忆增强-B1B2C.md`
> 角色：架构师（模块边界 / 依赖方向 / 扩展点 / 长期维护成本）
> 用途：供后续撰写总结使用

## 1. 文档结构概览

文档为单一实施计划，按「Context → 目标 → B1 → B2 → C → 测试 → 验证 → 不做什么」线性展开：

| 章节 | 内容 | 性质 |
|---|---|---|
| Context | 当前部署三个短板 | 问题陈述 |
| 目标 | B1/B2/C + 零依赖 + 行为可控 | 约束与范围 |
| B1 | 窗口自适应预算 | 配置 + 推导 + UI |
| B2 | 摘要三态 | 配置 + 裁剪分支 |
| C | 记忆换代 | 作用域/迁移/写入/检索/注入/接线/HTTP-UI |
| 测试 | 四个测试文件用例 | 验证策略 |
| 验证 | pytest → 重启 → 重打包 | 发布流程 |
| 不做什么 | 三项明确排除 | 范围边界 |

## 2. 当前部署短板（问题域）

1. **上下文预算只能手填 token 数**（[ev-3244c240]）：`VIBE_CONTEXT_BUDGET_TOKENS` 才是 token 口径，否则退回字符口径；换更大窗口模型需手工换算，配错导致过早裁剪或上游 400。
2. **摘要开关布尔且默认关**（[ev-b87131c8]）：打开后「摘要失败」静默退回纯删除，无法表达「摘要失败宁可不裁」的严格场景。
3. **记忆作用域与检索局限**（[ev-70bccbe6]）：仅 user/agent 两作用域；`~/.vibe/memories.db` 跨工作区共享，仓库级偏好污染别的仓库；注入条数固定 5，长记忆挤爆系统提示；重复写入堆近似记录。

## 3. 目标与约束

目标（[ev-166c6c3d]）：窗口自适应预算（B1）、摘要三态（B2）、记忆换代（C），全部保持零第三方依赖，且既有部署不配新变量时行为可控。

约束：
- 零第三方依赖（不引入 embedding / 向量库）。
- 行为可控：不配新变量时，B1 退回字符口径、B2 默认 auto、C 旧库自动迁移，既有部署不破坏。

## 4. B1：窗口自适应预算

- 配置：`context_window_tokens`（VIBE_CONTEXT_WINDOW_TOKENS，0=未知）、`context_budget_ratio`（VIBE_CONTEXT_BUDGET_RATIO，0.55）；比例使用处夹紧 [0.1, 0.95]。
- 推导优先级（`_token_budget()`）：显式 budget_tokens > 0 → 直接返回；window > 0 → `max(1, int(window*clamp(ratio)))`；否则 0 → 字符口径。
- `context_stats()` 补 `windowTokens` / `budgetRatio` / `budgetSource`（explicit/window/chars）。
- UI：`renderContext()` 标签追加已用百分比。

## 5. B2：摘要三态

- `compact_on_trim: bool` → `str`（off/auto/always），默认 auto。
- `_env_compact_mode()`：新值三态；旧布尔兼容（0/false/no→off，1/true/yes→auto）；空串→auto；其它→ConfigError。
- overrides 布尔归一（True→auto / False→off）。
- 裁剪分支：`always` 且摘要失败 → 追加 notice 不裁剪；`auto` 失败 → 照常删除。

## 6. C：记忆换代

- 作用域：user/agent/project；`project_key_for(workspace)` = 工作区绝对路径（小写）SHA1 前 12 位。
- `MemoryStore(path, max_items=200, project_key="")`；表新增 `project` / `hits` 列，PRAGMA 检测后 ALTER TABLE 迁移，建 `idx_memories_scope_project`。
- 写入：scope 校验；project 作用域写 store.project_key；去重合并（同 scope 同 project 的 token Jaccard ≥ 0.85 → 更新正文合并标签，不占容量）。
- 检索：`scope != 'project' OR project = 当前工程`；score = 词交集 + 2×标签交集 + 新近度(≤1) + min(hits,10)×0.05 + 作用域加成（project +0.5 / user 0 / agent -0.25）；交集 0 不返回；返回记录 hits += 1。
- 注入预算：`memory_inject_tokens=1200`（VIBE_MEMORY_INJECT_TOKENS），按 estimate_tokens 累加超预算即停，首条保留。
- 接线：Agent 构建 MemoryStore 传 `project_key=project_key_for(config.workspace)`；host 注入实例保持原样。
- HTTP/UI：session.py scopes 加 project；server.py POST /api/memories 透传 scope；app.js 下拉加「本工作区」；README/.env.example 同步；protocol.py 预算口径补「窗口×比例」。

## 7. 测试与验证

- 测试：test_compact.py（默认 auto、三态+旧布尔、always/auto 失败用例）、test_tokens.py（窗口×比例、显式优先、比例夹紧）、test_memory.py（project 隔离、Jaccard 合并、注入 token 截断）、test_memory_governance.py（scopes 补 project）。
- 验证：相关用例 → 全量 pytest → 重启后台任务 → 重打包客户端（build_desktop.py --backend、write_backend_manifest、覆盖 exe、SHA256、/api/health 与预算条百分比）。

## 8. 不做什么（范围边界）

- 不做会话收尾自动生成候选记忆（成本高，延后）。
- 不引入 embedding / 第三方依赖。
- 不改变 `remember` 工具恒 `Risk.REVIEW` 的审批纪律；模型写入仍只落 agent 作用域。

## 9. 架构师评审

**一句话主张**：该方案以「配置驱动 + 显式优先级 + 零依赖」为骨架，把三个独立短板收敛为三个边界清晰的模块改动；B1/B2 是低风险局部改造，C 是唯一贯穿 store→agent→host→ui 的跨模块状态改动，长期维护成本集中在 C。

**推理**：
1. **模块边界**：B1 改动集中在 config.py + loop/agent.py + ui/app.js，预算推导是纯优先级链（显式→窗口→字符），无状态引入；B2 改动局限在 config 解析与 `_trim_context` 分支，扩展点明确（新增模式只需扩枚举与分支）。
2. **依赖方向**：全部改动保持「config → loop → host/ui」单向依赖，不新增第三方依赖；C 的 project_key 由 config.workspace 派生，经构造参数注入 MemoryStore，host 侧注入实例保持原样，避免反向依赖。
3. **扩展点与长期维护**：B1 的 `budgetSource`（explicit/window/chars）与 B2 的三态枚举均为可扩展判别字段；但 C 的 Jaccard 阈值 0.85、作用域加成权重、注入预算 1200 等为硬编码魔法数，长期维护应集中为常量。
4. **风险与发布协调**：C 的数据库迁移（PRAGMA + ALTER TABLE）幂等且向后兼容，但跨工作区共享的 memories.db 在旧/新进程并存时可能产生 project 列脏数据；验证步骤要求重启后台任务并重打包客户端，说明 C 需要发布协调。

## 10. 依据与限制

- 依据：`attachments/上下文与记忆增强-B1B2C.md`（materials 内联全文）；context 事实条目 [ev-c57cda90]/[ev-144c28a7]/[ev-bb1e4044]/[ev-3244c240]/[ev-b87131c8]/[ev-70bccbe6]/[ev-166c6c3d]。
- 限制：本笔记为静态分析，未执行代码、未运行测试；未读取源工作区文件（materials 已内联全文，无需 read_source）；方案中「重启后台任务」「重打包客户端」等为部署操作，本任务不执行。
