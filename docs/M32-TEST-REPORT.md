# M32 协作升级验证报告（摘要）

| 项 | 内容 |
|---|---|
| 版本 | v1.0（2026-11-18） |
| 范围 | 档案绑定（A）、共同事实包（B）及其关联链路（结构化验收 / 默认重试 / evidenceId 引用） |
| 被测版本 | M32 已交付代码（`docs/M32-PLAN.md` v1.1、ADR-061） |
| 结论 | **通过**：自动化回归全绿，运行态 21 项检查全部通过，未发现阻断问题 |

## 1. 验证方式

| 层级 | 方式 | 目的 |
|---|---|---|
| 自动化回归 | agent-core / server / desktop 全量用例 + 协作专项 | 确认新增能力不破坏既有行为 |
| 运行态 | 临时工作区 + 假模型客户端 + 真实 `HostServer`，走 `/api/collaborations` 创建、启动、轮询 | 确认提示词注入、落库字段与回退路径在真实链路上生效 |
| 静态检查 | `node --check agent_core/host/ui/app.js` | 确认界面脚本无语法错误 |

运行态验证使用隔离临时目录，未改动用户工作区；验证脚本在完成后已删除。

## 2. 自动化回归结果

| 检查 | 结果 |
|---|---|
| `packages/agent-core` 全量 | **1994 tests OK（skipped=1）**；基线 1979 + 新增 15 |
| 协作专项（`test_collaboration` + `test_collaboration_http`） | **49 tests OK** |
| `apps/server` 全量 | **459 tests OK（skipped=25）**，与开工基线一致 |
| `apps/desktop` | **16 passed** |
| UI 语法检查 | 通过 |

新增用例覆盖：档案命中/缺档回退、事实包落库与 evidenceId 边界、五种本地核验正反例、
预检失败不消耗验收调用、失败一次后成功、重试耗尽、停止后不重试、交付物重复与自依赖拒绝、
事件元数据（`attempt / profileId / retrying`）。

## 3. 运行态验证结果（21/21 通过）

### 3.1 档案绑定（正向）

- 草案规划提示出现档案清单：`reviewer｜核对者`；
- 计划任务回填 `profileName = 核对者`；
- 执行者 system_prompt 实际包含档案正文「你是验收专家，专查遗漏的前提条件。」；
- 任务 `profileMissing = false`，协作最终 `succeeded`。

### 3.2 档案缺失（回退）

- 不存在的 `profileId` 不阻断执行，项目仍 `succeeded`；
- 任务记录 `profileMissing = true`；
- 执行者回退通用提示，未注入任何档案正文。

### 3.3 共同事实包

- 草案响应落库 `contextPack`：目录结构含 `runbook.md`，grep 条目带 `ev-` 标识；
- 规划提示包含「【共同事实包」与 evidenceId 引用约束；
- 模拟协调者从提示中挑选 `evidenceId` 写入任务后，任务 `evidenceIds` 成功持久化；
- 执行者提示包含事实条目，并带有「引用时标注 evidenceId」要求。

### 3.4 关联链路

- `acceptance` 的 `file_contains` 条件正确规范化为 `{text, check}`；
- 默认 `maxAttempts = 2`（首次 + 自动重试 1 次）；
- 本地预检通过后，验收模型只调用 1 次，任务正常完成。

## 4. 关键结论

1. **档案绑定可用**：档案正文确实进入执行者提示；档案被删或 ID 错误时自动回退，不会
   卡住整场协作；档案的 `tools` 未影响执行者工具面。
2. **事实包链路完整**：从草案构建、项目落库、规划提示、任务 `evidenceIds` 到执行者提示
   全链路可见；未知 ID 仅剔除并计数，不阻断执行。
3. **既有行为未回退**：server 与 desktop 用例数保持不变；协作专项覆盖了旧字符串验收
   兼容与关闭配置路径。
4. **关闭态安全**：`VIBE_COLLABORATION=0` 时端点/事件/库表/工具面保持改造前行为；
   事实包与重试可分别用 `VIBE_COLLABORATION_CONTEXT=0`、`VIBE_COLLABORATION_RETRIES=0`
   单独关闭。

## 5. 已知边界与未覆盖项

| 项 | 说明 |
|---|---|
| 真实模型输出稳定性 | 运行态用假模型客户端验证链路；真实模型是否稳定写出 `profileId` / `evidenceIds` / 合法 `check` 仍受模型能力影响 |
| 正则核验成本 | `regex` 为用户/计划提供的有界模式（≤200 字），未增加执行超时；极端回溯模式可能拖慢单次核验 |
| 跨平台路径 | `check.path` 与 `outputs` 按 POSIX 形式比较，Windows 反斜杠写法会视为不同路径并在计划期拒绝 |
| 重试成本 | 自动重试最多 3 次尝试，失败场景下会放大模型调用成本；默认仅 1 次重试 |

## 6. 回退方式

- `VIBE_COLLABORATION_CONTEXT=0`：不构建、不落库、不注入事实包；
- `VIBE_COLLABORATION_RETRIES=0`：总尝试次数回到 1；
- 两者同时关闭等价于 M31；关闭 `VIBE_COLLABORATION` 时不注册协作端点与事件。

## 7. 关联文档

- [M32 方案与实测记录](M32-PLAN.md)
- [ADR-061：协作升级](ARCHITECTURE.md)
- 代码落点：`packages/agent-core/agent_core/collaboration/service.py`、`collaboration/agent.py`、
  `config.py`、`host/session.py`、`host/server.py`、`host/ui/app.js`
