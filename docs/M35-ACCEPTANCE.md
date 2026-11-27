# M35 验收文档

> 对应 [M35-PLAN.md](file:///e:/VibeCoding/docs/M35-PLAN.md)。验收范围：阶段 A–H（§2 表）。
> 验收日期：2026-11-19（遗留收口 2026-11-20）。结论：**A / B / C / D / E / F / H 通过；
> G 按决策不做（理由见独立文档），其最小路径已于 2026-11-20 在门控下补齐**。

## 一、验收结论

| 阶段 | 主题 | 结论 | 说明 |
|---|---|---|---|
| A | 远程执行面 + 远程协作交付闭环 | **通过** | 远程 exec 只收 argv，连接级 `allow_write/allow_shell` 默认关，路径走 RemotePathGuard |
| B | 外部后端流式输出 | **通过** | `stream_enabled` 默认开；解析失败回退整段 |
| C | Agent / Skill / 扩展本地分发 | **通过** | 默认关；逐文件 sha256 + 可选签名，校验失败整体拒收 |
| D | Spec 驱动开发 | **通过** | 默认关；`/spec` 产物 + 逐条验收的 verify 报告 |
| E | 编辑与上下文体验（E1–E5） | **通过** | 五项独立门控，默认关（E4 自动写入默认开以保持既有行为） |
| F | 办公生态连接器 | **通过** | 默认关；只发通知与本地链接，正文无入口 |
| G | 办公产物生成 | **最小路径已实现（默认关）** | 仅 Markdown / CSV / HTML 单文件；`VIBE_ARTIFACTS`，恒 REVIEW，复用 write_file 落盘；PPTX / XLSX / PDF 不做。理由见 [M35-G-办公产物说明.md](file:///e:/VibeCoding/docs/M35-G-办公产物说明.md) |
| H | 安全与运维欠账（H1–H5） | **通过（已核验在位）** | 本轮无待补代码 |

## 二、门控总表

| 能力 | 配置字段 | 环境变量 | 默认 | 关闭时行为 |
|---|---|---|---|---|
| 远程执行 / 远程协作 | `remote_enabled` | `VIBE_REMOTE` | 关 | `/api/remote/*` 400，远端连接不启用 |
| 流式后端 | `stream_enabled` | `VIBE_STREAM` | 开 | 关闭后退回整段输出 |
| 本地分发 | `distribution_enabled` | `VIBE_DISTRIBUTION` | 关 | `/api/distribution/*` 400 |
| Spec 驱动 | `spec_enabled` | `VIBE_SPEC` | 关 | `/api/spec*` 400，工具不注册 |
| E1 补全升级 | `completion_enhanced` | `VIBE_COMPLETION_ENHANCED` | 关 | 忽略 block，返回结构不变 |
| E2 上下文源 | `context_refs_extended` | `VIBE_REFS_EXTENDED` | 关 | 三类新 ref 按「不支持」拒绝 |
| E3 预览反推 | `preview_source_map` | `VIBE_PREVIEW_SOURCE_MAP` | 关 | 端点 400，无选取元素按钮 |
| E4 记忆自动写入 | `memory_auto_write` | `VIBE_MEMORY_AUTO_WRITE` | **开** | 关闭后不再注册 `remember`，手工增改删仍可用 |
| E5 任务看板 | `task_board_enabled` | `VIBE_TASK_BOARD` | 关 | `/api/tasks/board` 400，不渲染看板 |
| F 连接器 | `connector_enabled` | `VIBE_CONNECTOR` | 关 | 零外联，`/api/settings` 不追加字段，界面无区块 |
| F 渠道 | `connector_provider` | `VIBE_CONNECTOR_PROVIDER` | `feishu` | 默认飞书 payload 逐字节不变；非法值回退 feishu |
| G 办公产物 | `artifact_enabled` | `VIBE_ARTIFACTS` | 关 | `artifact_write` 不注册，工具清单与 `__all__` 不变 |

## 三、§11 不变量校验

| # | 不变量 | 验收方式 | 结论 |
|---|---|---|---|
| 1 | 零依赖 | `scripts/check_zero_deps.py`（CI 独立 job）；F 发送层只用 `urllib/json/socket` | 通过 |
| 2 | 本地可用 | 各阶段门控关闭测试；未配置任何外部服务时核心流程不受影响 | 通过 |
| 3 | 自带模型 | 仓库无权重、无内置 Key；模型只认 OpenAI 兼容端点 | 通过 |
| 4 | 审批不绕过 | 写盘 / 命令 / 外部工具仍走既有审批；F 的审批通知走既有 `POST /api/approval` | 通过 |
| 5 | 关闭态一致 | 每阶段均有门控关闭对照用例（见第五节） | 通过 |
| 6 | 审计不外泄 | 新事件只记元数据；F 的 webhook 只记 host digest，代码正文/diff/prompt 无入口 | 通过 |

## 四、分阶段交付与证据

### A 远程执行面 + 远程协作闭环

- 交付：远程 workspace / pathguard / connection / tunnel / search；远程工具 `tools/remote.py`。
- 关键约束：`remote/workspace.py` 的 `exec()` **只接受 argv 数组**，不接受命令行字符串；`tools/remote.py` 按连接级 `allow_write` / `allow_shell` 与本地 `PathGuard` 口径拒绝。
- 测试：`test_remote.py`、`test_remote_exec.py`、`test_remote_collaboration.py`、`test_remote_review.py`、`test_remote_search_replace.py` 等 10 个 `test_remote*` 文件。

### B 外部后端流式输出

- 交付：`agents/backends.py` 增量解析；`stream_enabled` 门控。
- 降级：解析失败回退整段输出，不伪造流式。
- 测试：`test_stream.py`。

### C Agent / Skill / 扩展本地分发

- 交付：`distribution/`（source / service / errors）；端点 `/api/distribution/{export,inspect,import,index,install}`。
- 安全：逐文件 sha256 + 可选签名；`require_signed` 开启时未签名整体拒收；安装前重新下载复核，避免 TOCTOU。
- 测试：`test_distribution.py`、`test_distribution_http.py`。

### D Spec 驱动开发

- 交付：`spec/`（prompts / service）、`tools/spec.py`；端点 `GET /api/spec`、`POST /api/spec/verify`。
- 产物：`docs/specs/<slug>.md`、`<slug>.tasks.md`、`<slug>.verify.md`（逐条验收三态）。
- 测试：`test_spec.py`、`test_spec_http.py`。

### E 编辑与上下文体验

| 项 | 交付 | 测试 |
|---|---|---|
| E1 | 块模式补全（行数夹紧 1..32）+ `additionalTextEdits` 预览/应用 token | `test_completion_enhanced.py` |
| E2 | `term` / `web` / `docs` ref；web 走 SSRF 防护；正文 `wrap_untrusted` | `test_refs_extended.py` |
| E3 | `data-source` / id 反推源码，失败给 DOM 路径 | `test_preview_resolve_http.py` |
| E4 | 记忆查看/编辑/删除/作用域过滤/自动写入开关 | `test_memory_governance.py` |
| E5 | 看板只读聚合（排队/依赖/产物/失败重试） | `test_task_board.py` |

实现期修正：`GET /api/memories*` 路由原先落在 `method != "POST"` 兜底之后导致恒 405，已前移；看板产物原先把协作记录的对象列表当字符串集合，已兼容并按路径去重。

### F 办公生态连接器

- 交付：`agent_core/connector/`（`validate_webhook` / `build_text` / `send_text`）；`Session.connector_state / connector_notify / connector_test`；`POST /api/connector/test`；settings 门控字段。
- 只发：`kind / status / taskId / tool / workspace（仅目录名）/ 本机 loopback 链接`。`diff` / `prompt` 传入也会被白名单丢弃。
- 审计：`connector.notify`（kind、ok、reason、chars、host digest）；不记 URL 原文与正文。
- 触发：后台任务终态（`task.done` / `task.failed`）、审批决定（`approval.decided`）。
- 测试：`test_connector.py`（19 项）。
- 说明：webhook 支持 `VIBE_CONNECTOR_WEBHOOK` 环境变量优先，但刻意不并入 `envLocked`，以保证关闭态 `GET /api/settings` 形状不变；环境变量锁定时写入返回 400。
- 遗留收口（2026-11-20）：新增 `wecom` / `dingtalk` 渠道（`connector/group_bot.py`），`send_text` 按 `provider` 分发；默认飞书路径与 payload/reason 逐字节不变；未知渠道零外联；`VIBE_CONNECTOR_PROVIDER` 优先级最高且界面锁定。

### G 办公产物生成

- 原结论：默认不做。
- 交付：[M35-G-办公产物说明.md](file:///e:/VibeCoding/docs/M35-G-办公产物说明.md)（定位、零依赖成本、审批/落盘风险、最小路径）。
- 遗留收口（2026-11-20）：按最小路径实现 Markdown / CSV / HTML 单文件，`VIBE_ARTIFACTS` 默认关；`artifact_write` 恒 REVIEW，落盘复用 `write_file` 的 PathGuard / 检查点 / diff / 审计，不新增写盘通道与审计事件；PPTX / XLSX / PDF 仍不做。

### H 安全与运维欠账

| 项 | 证据 | 结论 |
|---|---|---|
| H1 保留期 | `collaboration_apply_retention_days`（`VIBE_COLLAB_APPLY_RETENTION_DAYS`，默认 0=不清理）；启动 `purge_applied()` 只清 `.vibe/collaborations/applied` | 通过 |
| H2 token 收敛 | `HostGuard.allow_query_token` 默认 False；`?token=` 拒绝并提示改用 `X-Vibe-Token`；SSE 用一次性 ticket；兼容开关 `VIBE_ALLOW_QUERY_TOKEN` | 通过 |
| H3 K8s | `infra/k8s/` 清单 + README（replicas / PDB / NetworkPolicy / 探针 / 只读根文件系统）；集群实测清单 `infra/k8s/DRILL.md`（D1–D10，含命令、期望、证据表） | 通过（清单与 runbook；集群演练未执行） |
| H4 零依赖守卫 | `.github/workflows/ci.yml` 独立 job + `scripts/check_zero_deps.py` | 通过 |
| H5 审计词表同步 | CI 独立 job + `scripts/check_audit_vocabulary.py`（客户端词表 / 服务端 schema / 跨端样本） | 通过 |

## 五、关闭态一致性对照

| 阶段 | 关闭态用例 |
|---|---|
| A | 远程门控关闭时 `/api/remote/*` 拒绝 |
| C | `test_distribution*` 关闭态拒收 |
| D | `test_spec*` 关闭态 400、工具不注册 |
| E1 | `CompleteBlockTests.test_block_ignored_when_gate_off` |
| E2 | `ExtendedRefTests` 关闭态三类拒绝 |
| E3 | `test_preview_resolve_http` 关闭态 400 |
| E5 | `ClosedGateTests` / `test_task_board` 关闭态 400 |
| F | `ClosedGateTests`：settings 无字段、测试端点 400、零网络 |

## 六、回归结果

| 套件 | 命令 | 结果 |
|---|---|---|
| agent-core | `python -m pytest packages/agent-core/tests -q` | **2303 passed / 1 skipped / 243 subtests** |
| apps/server | `python -m pytest apps/server/tests -q` | **464 passed / 25 skipped / 799 subtests** |
| apps/desktop | `node --test tests/update-retain.test.js tests/update-pending.test.js tests/update-path.test.js` | **16 passed** |
| 零依赖守卫 | `python scripts/check_zero_deps.py` | 通过 |
| 审计词表 | `python scripts/check_audit_vocabulary.py` | 通过 |

## 七、端到端主线

| 主线 | 覆盖测试 |
|---|---|
| 远程执行 → 协作交付 → 回滚 | `test_remote_exec.py`、`test_remote_collaboration.py` |
| spec → 计划 → 执行 → 验证报告 | `test_spec.py`、`test_spec_http.py` |
| 导入本地包 → 运行 Skill / 发言后端 → 审计留痕 | `test_distribution.py`、`test_distribution_http.py` |

## 八、遗留与风险（原始验收时点）

1. ~~**G 未实现**~~：2026-11-20 已按最小路径补齐（`VIBE_ARTIFACTS`，默认关）。
2. ~~**连接器仅飞书 webhook**~~：2026-11-20 已补企微 / 钉钉（关键词 / IP 白名单；加签不做）。
3. ~~**H3 未做集群实测**~~：已补 `infra/k8s/DRILL.md`；**集群演练仍未执行**，以回填证据为准。
4. **E4 自动写入默认开**：为保持既有 `remember` 行为；关闭它才会改变 CLI 工具面。

## 九、遗留收口记录（2026-11-20）

| 项 | 交付 | 关闭态 / 安全边界 |
|---|---|---|
| F 渠道扩展 | `connector/group_bot.py`；`__init__.send_text(provider=)` 分发；`connector_provider` 设置项 + 界面下拉 | 默认 feishu 逐字节不变；未知渠道零外联；环境变量锁定时写入 400 |
| G 最小产物 | `agent_core/artifacts.py`（md/csv/html 纯函数）；`tools/artifacts.py`（`artifact_write`）；`artifact_enabled` 门控 | 默认关、工具不注册；恒 REVIEW；复用 `write_file` 落盘与审计；超限报错不截断；CSV 注入防护、HTML 转义 |
| H3 实测清单 | `infra/k8s/DRILL.md`（D1–D10 + 证据表 + 失败判定） | 仓库不代跑集群；未执行项如实标注 |

审计口径未变：本轮**没有新增审计事件或字段**；产物落盘沿用 `tool.write_file`，连接器失败靠 `reason` 前缀（`wecom-code-*` / `dingtalk-code-*`）与 host digest 区分。

## 十、变更记录

- M35-E：新增 5 个测试文件；修复 `/api/memories*` 路由顺序与看板产物解析两处实现缺陷；同步 `test_host_settings` 的 `envLocked` 期望（新增 `memory_auto_write`）。
- M35-F：新增 `connector` 包与 `test_connector.py`；审计三处同步 `connector.notify`；settings 的 webhook 环境变量不并入 `envLocked`（保关闭态形状）。
- M35-G：新增决策文档。
- M35-H：核验无代码改动。
- 2026-11-20 遗留收口：连接器新增企微/钉钉渠道；G 最小路径（Markdown / CSV / HTML）在 `VIBE_ARTIFACTS` 下实现；新增 `infra/k8s/DRILL.md`；新增 `tests/test_artifacts.py`，扩展 `test_connector.py`。
