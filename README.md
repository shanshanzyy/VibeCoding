# VibeCoding —— 本地化编码智能体平台

在公司内网私有化部署的 AI 编码智能体：用自然语言描述需求，Agent 自己读代码、
定位问题、生成结构化补丁、等你审批、落盘、跑测试。

对标 Claude Code / Cursor / Qoder 的核心能力，但**执行面完全留在本机，代码不出内网**。

***

## 快速开始（想在自己电脑上用的人先看这里）

### 一、你需要准备什么

| 你的场景 | 必须准备 | 不需要 |
|---|---|---|
| 只想**用**（Windows 同事） | Windows 10/11 x64、一个 OpenAI 兼容的模型地址 | Python、Node、编译工具 |
| 从源码跑桌面端 | Python ≥ 3.10、Node ≥ 20 | 任何第三方 Python 包 |
| 只用命令行 | Python ≥ 3.10 | Node、任何第三方 Python 包 |
| 多人统一治理（可选） | 一台内网常驻机器跑治理面 | 外部数据库（默认 SQLite） |

**唯一的硬前提是一个模型服务**：任何实现了 `POST /v1/chat/completions`（需支持流式 SSE）
的服务都可以 —— 本机 Ollama / vLLM / LM Studio / llama.cpp，或公司内网的推理服务。
本项目**不带模型权重**，也不替你申请 API Key。

### 二、方式一：下载即用（推荐给同事）

**在 [Releases](https://github.com/shanshanzyy/fs/releases) 下载对应版本：**

| 产物 | 适用 | 用法 |
|---|---|---|
| `VibeAgent-<版本>-win-x64-portable.zip` | 所有 Windows 10/11 x64 | 解压到任意可写目录 → 双击 `VibeAgent.exe` |
| `VibeAgent-Setup-<版本>.exe`（若该版次提供） | 同上 | 双击安装，默认落 `%LOCALAPPDATA%\Programs\VibeAgent` |

两者功能一致，**后端二进制已内嵌，目标机器不需要装 Python / Node，也不需要管理员权限**。
便携版注意别解压到受系统策略限制的目录（如某些同步盘、只读共享）。

1. 解压 / 安装后启动客户端。
2. 右上「设置」→「模型设置」：填 `接入地址`（例 `http://10.0.1.50:8002/v1`）、
   `模型`（例 `deepseek-v4-flash`）、`API Key`（本地服务可随便填）→ 保存，立即生效。
3. 选择工作区（本地目录，或先经「远程设备」连上的远端目录）→ 开始对话。

> 分发形态就是**拷一个压缩包**：不用装 Python、Node，也不用管理员权限。
> 壳的配置落 `%APPDATA%\VibeAgent\`，工作区资产落 `<工作区>\.vibe\`。
> 未签名的内部构建，首次运行可能遇到 SmartScreen 提示 —— 选「更多信息 → 仍要运行」。


### 三、方式二：从源码跑（开发者）

```bash
# 桌面端：先打内嵌后端，再起 Electron 壳
cd packages/agent-core
python scripts/build_desktop.py --backend
cd ../../apps/desktop
npm install          # 只装 electron 与 electron-builder
npm start

# 纯命令行
cd packages/agent-core
python -m agent_core --workspace ../../examples/demo-project \
  --base-url http://127.0.0.1:11500/v1 --model mock-agent-model \
  -p "修复 average 遇到空列表崩溃的问题"

# 没有真模型时，先用脚本化假模型把链路跑通（零依赖）
python scripts/mock_model_server.py --port 11500
```

### 四、方式三：部署治理面（可选，多人协作时才有意义）

见下文「方式三：服务端治理面」。客户端只需设 `VIBE_SERVER_URL` 并登录一次；
**不设这个变量就是纯本地模式**，全部功能照常可用。

### 五、装好后这样验收

1. 输入「列出这个项目的目录结构」→ 它应读文件后回答（证明模型与工具链路通）。
2. 让它改一个文件 → 会弹**审批浮层**，先看 diff 再批准（证明写盘闸门通）。
3. 「设置 → 模型设置」改一次地址并保存 → 提示保存成功（证明配置落盘通）。

### 六、常见问题

| 现象 | 原因与处理 |
|---|---|
| 启动后白屏 / 一直转圈 | 内嵌后端没起来。在终端手动跑 `vibe-agent-core.exe --workspace <目录> --no-open --print-url` 看报错 |
| 提示找不到 Python | 只有**从源码跑**才需要系统 Python；安装包用的是内嵌二进制 |
| 对话报 401 / 429 | 模型服务鉴权失败 / 限流；核对 Key、并发与配额，或换本地模型 |
| 端口被占用 | 后端只监听 `127.0.0.1` 且端口随机，一般不冲突；自定义端口请换一个 |
| Windows 安装被 SmartScreen 拦 | 内部未签名包，选「更多信息 → 仍要运行」 |
| 治理面登录后模型改不了 | 仅当策略允许上云、模型请求真的走网关时才会锁；禁云/降级时本机配置可改 |

### 七、数据落在哪（备份/排查用）

- `%APPDATA%\VibeAgent\config.json` —— 桌面壳配置（解释器路径、治理面地址、窗口状态）
- `~/.vibe\settings.json` —— 界面「模型设置」保存的模型配置
- `<工作区>\.vibe\` —— 会话库、检查点、审计哈希链、`mcp.json`
- 卸载**不会**删除 `%APPDATA%` 里的数据，需要彻底清理请手动删除该目录

***

## 当前进度

| 阶段       | 目标                                                   | 状态                                                                                                                                                                                                                                                                                                                                                                                           |
| -------- | ---------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **M0**   | CLI 打通本地闭环                                           | ✅ **已完成**                                                                                                                                                                                                                                                                                                                                                                                    |
| **M1**   | 桌面客户端（对话 + Diff 审查 + 审批）                             | ✅ **已完成**                                                                                                                                                                                                                                                                                                                                                                                    |
| **M1.5** | 效果与体验补全（流式输出 / 会话持久化 / 检查点回滚 / VIBE.md / 验证闭环）       | ✅ **已完成**（C4 删除前摘要、D1 打包分发冒烟均已补；另补 W1 工作区切换入口） → [docs/M1.5-PLAN.md](docs/M1.5-PLAN.md)                                                                                                                                                                                                                                                                                                      |
| **M2**   | 服务端治理面（SSO / RBAC / 网关 / 审计 / 策略）                    | ✅ **已完成（含收尾 E1–E4）**（治理面 444 个用例；治理面已接进 CLI 与桌面端；M8 补 Web 控制台） → [apps/server/README.md](apps/server/README.md) · [docs/M2-PLAN.md](docs/M2-PLAN.md)                                                                                                                                                                                                                                         |
| **M3**   | 多 Agent 编排（主从只读子 Agent）                              | ✅ **已完成**（父 Agent 经 `task` 工具派生**只读**子 Agent 做探索/检索，结论压缩回传；子 Agent 只读、无递归、共用审计链） → [docs/M3-PLAN.md](docs/M3-PLAN.md)                                                                                                                                                                                                                                                                        |
| M3+      | 检索增强、Repo Wiki、配额的动态调整                               | ✅ **已完成**（① 检索增强：**零依赖**子词化 + 符号感知分块 + RRF 融合 + 按文件去冗余，`VIBE_RETRIEVAL_ENHANCED` 门控，默认关时逐字节一致；② Repo Wiki：**纯本机结构**生成 markdown、落盘走 `plan_overwrite`+审批、默认落 `docs/wiki/`；③ 配额**预算→每日额度**自动推导，**显式策略恒优先**） → [docs/M3+-PLAN.md](docs/M3+-PLAN.md)                                                                                                                                              |
| M4       | 规模化：高可用、监控告警、灰度分发                                    | 🟡 部分落地（监控告警 / 成本看板数据源 / 灰度分发已落代码；**高可用前置条件已落代码** —— 统一签名密钥硬校验 + **自研纯 stdlib PG 驱动** + TLS/来源 IP 收口，多实例三条硬门槛可运行、`replicas>1` 不再是空话；K8s 高可用清单已落盘 `infra/k8s/`（M35-H3）） → [docs/M4-OPS-PLAN.md](docs/M4-OPS-PLAN.md) · [docs/M4+-PLAN.md](docs/M4+-PLAN.md) · [infra/k8s/README.md](infra/k8s/README.md)                                                                                                                                                   |
| **M5**   | IDE 能力补齐（P0 五条：上下文引用 / 语义检索 / Git 视图 / 编辑面 / LSP）    | ✅ **已完成（A–E 五条全部闭合）**（`@file`/`@symbol`/`@folder` 引用；可选 embedding + 词法/依赖图回退的语义检索；只读 Git 面板；内联补全 + 行内改写 + 逐 hunk + 保存；LSP 诊断 / 跳转定义 / 重命名；M19 补跨文件引用 / 文件大纲 / 调用关系 / 影响分析 / 快捷修复 —— 查询只读，代码操作只接受文本编辑、服务端命令一律不执行） → [docs/M5-PLAN.md](docs/M5-PLAN.md)                                                                                                                                                                                                              |
| **M6**   | P1/P2 能力补齐（12 条）                                     | ✅ **已完成（F–Q 十二阶段全部闭合）**（命令面板 / 计划视图 / 上下文窗口 / 多文件事务 / 增量索引 / 测试树 / MCP / 互动终端 / 多模态 / 预览自检 / 规则记忆 / 多租户登录页） → [docs/M6-PLAN.md](docs/M6-PLAN.md)                                                                                                                                                                                                                                             |
| **M7**   | 受控联网检索 + Git 写操作面板                                   | ✅ **已完成（Part A + Part B 全部闭合）**（`web_search`/`web_fetch` 恒 REVIEW、默认关闭、SSRF 六步防护、治理面 `allowWeb`/`webDeniedHosts` 与搜索中转 `POST /api/v1/search`；Git 面板七个写操作 = 用户本人动作、discard 前置检查点、审计三重同步） → [docs/M7-PLAN.md](docs/M7-PLAN.md)                                                                                                                                                                 |
| **M8**   | 治理面 Web 控制台                                          | ✅ **已完成（Part A + Part B + Part C 全部闭合）**（零构建静态控制台 `/console`，九面板：概览 / 成员与邀请码 / 团队 / 设备 / 策略 / 配额 / 审计 / 用量 / 密钥台账；三条只读补口 `GET /teams`、`GET /teams/{id}/members`、`GET /enrollments`；前端隐藏 + 服务端强制、密钥永不回值、CSP 锁死） → [docs/M8-PLAN.md](docs/M8-PLAN.md)                                                                                                                                          |
| **M9**   | 复用与自治（Skill / 分层规则 / 测试闭环 / 后台 Agent / 代码审阅 / 模型选择器） | ✅ **已完成（A–I 九阶段全部闭合）**（六条能力补齐：① `run_skill` 可复用工作流 + `/skills` `/skill` 斜杠命令；② 跨仓库全局规则继承 `VIBE_RULES_GLOBAL`；③ `test_loop` 测试驱动自动修复闭环（恒走审批 + 上限防死循环）；④ 用户本人发起的后台/并行 Agent `POST /api/tasks`；⑤ `review_changes` 提交前只读自审；⑥ `ModelRouter` 按任务难度选型（授权子集 + fail-closed 回退）） → [docs/M9-PLAN.md](docs/M9-PLAN.md)                                                                                  |
| **M10**  | 定时任务调度（常驻线程 + 落盘补跑 + 只投只读后台任务）                       | ✅ **已完成（A–F 六阶段全部闭合）**（在 M9-D 任务池之上补「定时 / 周期触发」：自写零依赖 cron 解析（5 字段 cron / `@every 30m` / `@at <ISO>`，`dom`+`dow` 同限定取 OR）；host 进程内常驻调度线程；定义落 `<workspace>/.vibe/scheduler.db`、重启补跑一次；单轮 `max_per_tick` 限流防风暴；只投**只读后台任务**、不新增 shell/写盘通道、Agent 无调度工具；`VIBE_SCHEDULER` 默认关、逐字节一致；审计 `schedule.job` 只记元数据） → [docs/M10-PLAN.md](docs/M10-PLAN.md)                                              |
| **M11**  | 远程设备文件工作面（连接管理 / 文件树与查看 / 代码审查 / 编辑保存）               | ✅ **已完成（A–F 六阶段全部闭合）**（在既有「远程设备接入」链路上补**面向用户的文件工作面**：界面管理连接与权限位、远端文件树与只读查看、**留底 vs 远端**的 unified diff 逐 hunk 审查、编辑保存（写前本机留底 + `expectedDigest` 乐观锁 + 受控覆盖 + 回读校验 + 真实 diff）、`remote_review_changes` 只读自审；**不新增传输协议、不新增门控**，挂在既有 `VIBE_REMOTE` 上；审计新增 `remote.connection` / `remote.file` 只记元数据，**远端正文与 diff 不出机**） → [docs/M11-PLAN.md](docs/M11-PLAN.md) · [docs/REMOTE.md](docs/REMOTE.md) |
| **M12**  | 远端目录「加入工作区」（命名空间透明路由）                            | ✅ **已完成（A–F 六阶段全部闭合）**（远端文件树里右键目录 →「加入工作区」，即把远端目录登记为**命名空间根** `@remote/<连接名>/<子路径>`；Agent 的 `read_file` / `list_dir` / `find_files` / `grep` / `edit_file` / `write_file` 见到该前缀**透明路由**到远端臂 —— **工具名与 schema 一字不加**、提示词逐字节一致；本地臂走 `PathGuard`、远端臂走 `RemotePathGuard` 两道 Jail；远端写仍守红线（结构化补丁或受控覆盖 + 写前本机留底 + 真实 diff + 审批）；`VIBE_REMOTE` 默认关时无端点 / 无右键 / 无新工具） → [docs/M12-PLAN.md](docs/M12-PLAN.md) |
| **M13**  | 远端目录「作为工作区」（本地锚点 + 路由默认根）                          | ✅ **已完成（A–F 六阶段全部闭合）**（「切换工作区」弹层新增「远程目录」页签：选连接 → 浏览远端目录（目录行可下钻、**文件行只列出不可选** —— 工作区只能是目录）→「设为工作区并重启」。该远端目录成为**路由默认根**，模型写裸相对路径（`src/app.py`）也落到那台机器上；而 `.vibe` 资产（审计链 / 会话库 / 检查点 / 远端写的本机留底）仍留在**本机锚点** `~/.vibe/workspaces/remote/<连接>/<指纹>/`（ADR-006 不动）。切换**先连后切**（握手 + 目录存在性校验，失败则旧会话原封不动）；本机 Git / LSP / 索引 watch 在该模式下**如实降级**并给出人话原因；**不新增门控**、沿用 `VIBE_REMOTE`（未启用时 `remote` 载荷 400 fail-closed、页签整键隐藏）） → [docs/M13-PLAN.md](docs/M13-PLAN.md) |
| **M14**  | 工作区多智能体圆桌讨论（档案 / 实时互监 / 规则判定 / 结论出口）              | ✅ **已完成（A–F 六阶段全部闭合）**（用户维护档案 `.vibe/agents.json`；一次性前台讨论逐 Turn 落 `.vibe/discussions/<id>.json`，`seq` 游标 + 显式 `resume`；实时互监折叠为增量摘要并以 `wrap_untrusted(source=agent:<名>)` 注入，首轮默认静默；共识由可组合规则 + 本地 `verify_evidence()` 判定，主持人只汇总、失败**明确降级**；结论只有「插入对话 / 作为任务下发」两条出口，正文恒 `wrap_untrusted(source=discussion:<id>)` 并带议题/场次/状态/终止原因标注；讨论期**零写盘**，只读 / 不递归 / 共用审计三条硬边界；`VIBE_MULTI_AGENT` 默认关、关闭时逐字节不变；审计 `multiagent.*` 只记元数据；M30 起可在设置面板开启并持久化） → [docs/M14-PLAN.md](docs/M14-PLAN.md) |
| **M35**  | 远程执行 / 流式后端 / 本地分发 / Spec 驱动 / 编辑体验 / 连接器 / 运维欠账 | ✅ **已完成（A–H 全部闭合，G 按决策不做）**（A 远端 exec 只收 argv + 连接级 `allow_write/allow_shell` 默认关；B 外部后端增量流式、解析失败回退整段；C 本地分发逐文件 sha256 + 可选签名、校验失败整体拒收；D `/spec` + 逐条验收 verify 报告；E1–E5 补全升级 / `term|web|docs` 上下文源 / 预览反推源码 / 记忆治理 / 只读任务看板，逐项门控默认关；F 飞书 webhook 单连接器只发通知与本地链接、默认关；H 保留期 / token 收敛 header / K8s 清单 / 零依赖与审计词表 CI 守卫；G 只交付书面理由） → [docs/M35-PLAN.md](docs/M35-PLAN.md) · [验收文档](docs/M35-ACCEPTANCE.md) |

***

## 目录结构

```
VibeCoding/
├─ docs/
│  └─ ARCHITECTURE.md          整体架构设计（ADR / 演进路线 / 选型矩阵 / 风险清单）
├─ apps/
│  ├─ desktop/                 ★ M1 交付物：Electron 薄壳（起后端 + 开窗口 + 管进程）
│  │  ├─ src/main.js           主进程：找 Python、spawn 后端、解析地址、生命周期
│  │  ├─ src/preload.js        唯一进渲染进程的桥（只暴露「跑在壳里」这一个事实）
│  │  └─ README.md             配置项、安全边界、排查手册
│  └─ server/                  ★ M2 交付物：治理面（Python，零第三方依赖）
│     ├─ vibe_server/          源码：auth/ rbac / gateway/ audit / policy / store/
│     ├─ tests/                444 个单元与端到端测试（419 通过 / 25 跳过，599 子测试）
│     └─ README.md             部署、配置项、接口清单、如何换存储驱动
├─ packages/
│  └─ agent-core/              ★ M0 交付物：Agent 核心引擎（Python，零第三方依赖）
│     ├─ agent_core/           源码
│     │  ├─ governance/        ★ M2 新增：治理面客户端（令牌/策略/审计上报/网关）
│     │  └─ host/              ★ M1 新增：桌面端接入层（HTTP + SSE + 会话/审批会合）
│     │     └─ ui/             零构建前端：对话流 / Diff 审查 / 审批浮层
│     ├─ tests/                1435 个单元与端到端测试（1434 通过 / 1 跳过，169 子测试）
│     ├─ scripts/              脚本化假模型服务 + 会话/桌面/打包/治理面端到端冒烟
│     └─ README.md             详细文档
└─ examples/
   └─ demo-project/            可试跑的示例项目（刻意留了 3 个 bug）
```

***

## 立刻试一下

### 方式一：桌面客户端（M1）

```bash
# 终端 1：启动脚本化假模型（若已有 Ollama 可跳过）
cd packages/agent-core
python scripts/mock_model_server.py --port 11500

cd ../../apps/desktop
npm install     # 只装 electron 一个依赖
npm start
```

窗口打开后，在输入框里写「修复 average 遇到空列表崩溃的问题」并回车。
Agent 会读代码、生成补丁，然后**弹出一个带真实 diff 的审批浮层** ——
你可以先「先看看」去翻文件树和源码，再决定批准还是拒绝。

> 想让桌面端连假模型，把 `%APPDATA%/vibe-agent-desktop/config.json` 里的
> `model` 改成 `mock-agent-model`、`baseUrl` 改成 `http://127.0.0.1:11500/v1`。

### 方式二：命令行（M0）

不需要安装 Ollama，也不需要任何第三方 Python 包：

```bash
# 终端 1：启动脚本化假模型
cd packages/agent-core
python scripts/mock_model_server.py --port 11500

# 终端 2：跑一次真实任务
cd packages/agent-core
python -m agent_core \
  --workspace ../../examples/demo-project \
  --base-url http://127.0.0.1:11500/v1 \
  --model mock-agent-model \
  -p "修复 average 遇到空列表崩溃的问题"
```

Agent 会：生成符号地图 → 读取 `src/utils.py` → 提交补丁 → **弹出审批并展示真实 diff**
→ 落盘 → 给出结论。审批时输入 `y`。

跑完后可以用 `/diff` 复核改动、`/audit` 校验审计哈希链。

### 方式三：服务端治理面（M2）

治理面是**独立进程**，同样零第三方依赖、内网离线可跑：

```bash
cd apps/server

# 1) 先建第一个组织所有者（会顺手签发一枚注册令牌，供拉人进来用）
python -m vibe_server bootstrap --email owner@corp.example --password 'Str0ng!Passw0rd'

# 2) 起服务（默认 127.0.0.1:8787；数据落到 ./.vibe-governance）
python -m vibe_server serve

# 3) 出问题时自检：库/密钥托管/上游/策略四项一次过一遍
python -m vibe_server doctor --probe http://127.0.0.1:8787
```

建库与签名密钥都在首次运行（`bootstrap` 或 `serve`）时自动生成，
密钥落在 `<DATA_DIR>/jwt.key`（默认 `./.vibe-governance/`）。
配置全部走环境变量（`VIBE_SRV_*`），接口与部署细节见
[apps/server/README.md](apps/server/README.md)。

> 治理面与客户端**已经接上（M3 完成）**：设了 `VIBE_SERVER_URL` 并用
> `vibe-agent governance login` 登录过，Agent 就会按服务端下发的策略收紧本机配置、
> 模型请求走网关、审计事件上报服务端；服务端不可达或未登录时**降级为本地继续**，
> 并在界面顶部给出提示。**不设这个变量则完全是纯本地 M0/M1 行为**，一行未变。

***

## 三条设计红线

这三条是架构里不可协商的部分，每一项都有测试锁住。

1. **代码不出本机。** 文件读写、命令执行、后续的代码索引与向量库全部在客户端。
   服务端只做治理，且**只存元数据与审计**，绝不存代码、Prompt 原文、模型输出原文。
2. **编辑必须走结构化补丁。** 禁止整文件重写 —— 那会丢掉模型没提及的改动、
   引入幻觉代码、让 Diff 不可读、导致无法回滚。
3. **高危操作强制人工审批。** 不接受通过配置静默关闭。原因是 Prompt Injection
   是这类工具的头号风险（读到的代码注释、Issue 内容里都可能藏指令），
   AI 判断不了，人审是最后一道防线。

***

## 运行测试

内核与治理面都是**零第三方依赖**，测试同理（CI 只装 pytest 用来跑）：

```bash
# 内核：1562 项，约 6 分钟
cd packages/agent-core
python -m unittest discover -s tests -t .      # 标准方式，注意 -t .
# 或
python -m pytest tests -q

# 单文件 / 单用例
python -m unittest tests.test_host
python -m unittest tests.test_collaboration.CollaborationTests

# 治理面
cd apps/server
python -m unittest discover -s tests -t .
```

> **`-t .` 不能省。** 不带它时 unittest 会把每个测试文件当顶层模块导入，
> 不执行 `tests/__init__.py`，测试环境隔离随之失效。

测试进程会剥离继承来的全部 `VIBE_*` 环境变量（见 `tests/__init__.py`）。
本机若配了 `VIBE_REMOTE` / `VIBE_PREVIEW_EXTERNAL` / `VIBE_INDEX_WATCH` 之类的开关，
它们会改变内核的默认能力面，让「关闭时逐字节不变」「工具清单不变」这类断言假红 ——
这是本地红、CI 绿的最常见来源。测试需要的开关都在用例内显式设置，**无需手动清理环境**。

***

## CI 与发版

**CI 门禁**（[`.github/workflows/ci.yml`](.github/workflows/ci.yml)）：push / PR 自动跑
三条独立跑道（互不阻塞），任一失败即整体变红：

| 跑道 | 覆盖 |
| --- | --- |
| `agent-core (ubuntu py3.10 / py3.13 + windows py3.13)` | 内核单元与端到端测试 —— **只装 pytest**，顺带证明「零第三方依赖也能跑」；Windows 覆盖路径分隔符、原子写、子进程与命令白名单等平台分支 |
| `server (ubuntu / windows, py3.13)` | 治理面测试，两端同跑 |
| `desktop (ubuntu / windows, node20)` | `npm ci` 校验 lockfile 与 `package.json` 一致 + 主进程 / preload / host UI 全量语法检查 + 壳侧纯函数测试 |

三条跑道里的 shell 步骤统一用 `shell: bash`：Windows runner 自带 Git Bash，`/tmp`、
`grep`、`tail` 与 Linux 语义一致，失败清单仍能抬成 check-run 注解。

**发版前的打包冒烟刻意不进 CI**：Windows 打包链路重、耗时长且吃额度，挂在每次 push 上
性价比太低，因此改在**发版时手动执行**。它会打内嵌后端、组装分发目录，再对**真实分发包**
跑两遍后端来源的端到端验收（内嵌二进制 / 回退系统 Python），含健康检查、mock 对话、截图
与残留进程断言：

```bash
cd packages/agent-core
python scripts/e2e_package.py --build    # 先重新打包再冒烟
# 产出 dist/desktop/VibeAgent-<版本>-<平台>-<架构>/

# 出 Windows 安装包（给内部同事双击安装；需在 Windows 上执行，首次会联网拉 NSIS 工具链）
python scripts/build_desktop.py --backend --installer
# 产出 dist/desktop/installer/VibeAgent-Setup-<版本>.exe
```

步骤与产物结构详见[桌面客户端文档](apps/desktop/README.md) §分发与冒烟、§Windows 安装包。

***

## 文档

- [整体架构设计](docs/ARCHITECTURE.md) —— 双平面架构、ADR-001\~062、M0–M33 演进路线、选型矩阵
- [agent-core 详细文档](packages/agent-core/README.md) —— 代码地图、安全模型、
  三级补丁匹配、审计设计、如何新增工具、M0 的边界
- [桌面客户端文档](apps/desktop/README.md) —— 配置项、安全边界、排查手册、M1 的边界
- [服务端治理面文档](apps/server/README.md) —— 部署、配置项、接口清单、安全模型、如何换存储驱动
- [M2 收尾方案](docs/M2-PLAN.md) —— 五条缺口（G1–G5）的闭合/定档结论与验收口径
- [M4 运维方案](docs/M4-OPS-PLAN.md) —— 高可用、监控告警、灰度分发、K8s 设计与切换触发条件
- [M4+ 里程碑（高可用最小落地）](docs/M4+-PLAN.md) —— 三门槛收口实测、纯 stdlib PG 驱动与迁移脚本、ADR-026
- [M5 里程碑（IDE 能力补齐）](docs/M5-PLAN.md) —— P0 五条（上下文引用 / 语义检索 / Git / 编辑面 / LSP）收口
- [M6 里程碑（P1+P2 能力补齐）](docs/M6-PLAN.md) —— F–Q 十二阶段（命令面板 / 事务 / MCP / 终端 / 多模态 / 记忆 等）收口
- [M7 里程碑（受控联网检索 + Git 写操作面板）](docs/M7-PLAN.md) —— `web_search`/`web_fetch` 恒 REVIEW + 治理面 `allowWeb`、Git 面板七个用户本人写操作
- [M8 里程碑（治理面 Web 控制台）](docs/M8-PLAN.md) —— 零构建静态控制台九面板、三条只读补口、CSP 锁死 + 前端隐藏/服务端强制
- [M9 里程碑（复用与自治）](docs/M9-PLAN.md) —— Skill / 分层规则继承 / 测试闭环 / 后台 Agent / 代码审阅 / 模型选择器六项收口，六条 `VIBE_*` 门控默认关
- [M10 里程碑（定时任务调度）](docs/M10-PLAN.md) —— 自写 cron / `@every` / `@at` 解析、host 常驻调度线程、落 `.vibe/scheduler.db` 重启补跑一次、单轮限流，`VIBE_SCHEDULER` 默认关、只投只读后台任务
- [M11 里程碑（远程设备文件工作面）](docs/M11-PLAN.md) —— 在既有远程链路上补连接管理 / 文件树与查看 / 代码审查（留底 vs 远端的 unified diff）/ 编辑保存（留底 + 乐观锁 + 真实 diff），`VIBE_REMOTE` 默认关、不新增门控
- [M12 里程碑（远端目录加入工作区）](docs/M12-PLAN.md) —— 远端目录登记为命名空间根 `@remote/<连接名>/<子路径>`，六个工具见到前缀透明路由到远端臂（工具名与 schema 一字不加），本地 `PathGuard` / 远端 `RemotePathGuard` 两道 Jail，`VIBE_REMOTE` 默认关时无端点/无右键/无新工具
- [M13 里程碑（远端目录作为工作区）](docs/M13-PLAN.md) —— 「切换工作区」弹层新增「远程目录」页签（目录可下钻、文件只列出不可选），选中即成为**路由默认根**、`.vibe` 资产仍落**本机锚点**，先连后切保原子性，本机 Git/LSP/索引如实降级，不新增门控
- [M14 里程碑（工作区多智能体圆桌讨论）](docs/M14-PLAN.md) —— 档案 + 逐 Turn 落盘 + `seq` 增量重连 + 实时互监（`wrap_untrusted`、首轮静默）+ 规则判定与本地依据核验 + 结论「插入对话 / 下发任务」，讨论期零写盘，`VIBE_MULTI_AGENT` 默认关、只读 / 不递归 / 共用审计
- [M20 里程碑（诊断与自愈）](docs/M20-PLAN.md) —— 脱敏诊断包（只回 JSON、浏览器下载、不新增写盘路径）+ 九项启动自检 + 五个白名单修复动作 + 关键链路内存耗时采样，三条审计事件只记计数
- [M21 里程碑（Git 冲突解决与提交历史）](docs/M21-PLAN.md) —— 冲突文件逐块三方对照重组（服务端重读、覆盖前检查点、暂存）+ 提交历史分页与详情（只读、修订号白名单），两条审计事件只记指纹与计数
- [M22 里程碑（Git 历史深挖）](docs/M22-PLAN.md) —— 逐行归属（blame）+ 文件历史（`--follow` 追改名）+ 任意修订对比 + 分支拓扑文本图，四条只读端点、零新增审计事件与门控
- [M23 里程碑（全局搜索替换）](docs/M23-PLAN.md) —— 资源管理器内跨文件搜索（大小写 / 正则 / glob）+ 两段式批量替换（预览 diff → 应用），服务端重读工作区重算、单事务 + 一个检查点、替换词按字面量、零新增审计事件与门控
- [M24 里程碑（远端工作区搜索替换）](docs/M24-PLAN.md) —— 三条 `/api/search*` 透明换臂：远端候选筛选（grep / python3，可降级）+ 本机复核、写回保真、逐文件留底、409 不写与中途回滚，零新增路由 / 配置 / 事件与门控
- [M25 里程碑（代码导航二期）](docs/M25-PLAN.md) —— 全仓符号搜索（`workspace/symbol`，未声明能力时降级为本地有界扫描）+ Ctrl+P 快速打开文件 + 跳实现 / 跳类型定义，四条只读 GET、能力缺失不发请求并如实降级，零新增依赖 / 配置 / 门控 / 审计事件
- [M26 里程碑（编辑器阅读辅助）](docs/M26-PLAN.md) —— 悬停文档（`textDocument/hover`）+ 参数提示（`textDocument/signatureHelp`）+ 同文件同名标记（`textDocument/documentHighlight`），三条只读 GET、三项能力未声明不发请求并如实降级，正文与条数有界，零新增依赖 / 配置 / 门控 / 审计事件
- [M27 里程碑（编辑器基础编辑）](docs/M27-PLAN.md) —— 行注释（`Ctrl+/`）+ 上下移行 / 复制行 / 删行 + 块缩进与回车继承缩进，纯前端文本变换、统一的 `applyEdit` 入口尽量保留原生撤销栈，零新增端点 / 依赖 / 配置 / 审计事件
- [M28 里程碑（编辑器符号补全）](docs/M28-PLAN.md) —— 接入语言服务器 `textDocument/completion`：候选弹层 + 前缀过滤 + `↑↓` / `Enter` / `Tab` / `Esc` / `Ctrl+Space`，一条只读 GET、能力未声明不发请求，snippet 摘要化为纯文本、不执行 `additionalTextEdits`，零新增依赖 / 配置 / 门控 / 审计事件
- [M29 里程碑（编辑器内查找替换）](docs/M29-PLAN.md) —— 当前文件内 `Ctrl+F` / `Ctrl+H` 查找替换：`Aa` / `.*` / `ab` 开关、计数与逐项跳选、单次与全部替换，纯前端文本变换、替换按字面量、全部替换一步撤销，零新增端点 / 依赖 / 配置 / 门控 / 审计事件
- [M35 里程碑（远程执行到编辑体验）](docs/M35-PLAN.md) —— A 远程 exec / B 流式后端 / C 本地分发 / D Spec 驱动 / E 补全升级与上下文源 / F 飞书连接器（只发通知与链接）/ H 运维欠账；逐项门控默认关，G 办公产物按决策不做。验收结论见 [M35-ACCEPTANCE.md](docs/M35-ACCEPTANCE.md)
- [远程设备文件操作](docs/REMOTE.md) —— 连接清单与 CLI、ssh 加固、路径 Jail、9 个 Agent 工具、**界面工作面（面板 / 端点 / 事件 / 保存语义）**、**远端目录作为工作区（M13）**、能力降级与排障

***

## 环境要求

- Python ≥ 3.10（开发验证于 3.13）
- **agent-core 无需任何第三方依赖**，内网离线可运行
- 桌面客户端需要 Node ≥ 20 与 Electron（仅一个 npm 依赖）
- 若要接真实模型：Ollama / vLLM / 任意 OpenAI 兼容服务



## M15 通用协作执行（首版）

设置 `VIBE_COLLABORATION=1` 后，底部输入框上方会出现「单智能体 / 多智能体」切换：多智能体提交后先在对话流里生成分工计划，用户审阅（可修订）并点「确认执行」后才并行执行；左侧「协作」页签只读回看历史。支持依赖调度、资源互斥、隔离文本成果、独立验收、停止重试和审批交付。首版尚不支持命令执行或外部应用操作；详细范围与限制见 [M15 实施说明](docs/M15-PLAN.md)。

## M20 诊断与自愈

左侧活动栏新增「诊断」页签（`VIBE_DIAGNOSTICS=1` 时可见），四个动作全部由用户点击触发，无后台轮询：

- **概览**：应用 / 会话 / 脱敏配置 / 各子系统状态 + 审计链校验结果 + 最近 200 条审计元数据。
- **启动自检**：九项（模型 / 工作区 / 状态目录 / 审计 / 会话库 / Git / LSP / 索引 / MCP），逐项给 `pass / warn / fail / skip` 与中文说明。
- **导出诊断包**：服务端只装配 JSON，浏览器直接下载 —— 服务端不新增写盘路径、不自动外发。密钥、URL userinfo/query、家目录在离开进程前统一抹除。
- **一键修复**：仅五个白名单动作（清 LSP 失败标记 / MCP 重载 / 索引 watcher 重启 / 审计链复验 / 会话库自愈标记），不重启进程、不执行外部命令。

关键链路（模型 / 工具 / HTTP / LSP / 测试循环）留内存耗时采样，面板显示 `count / p50 / p95 / max / last`。

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `VIBE_DIAGNOSTICS` | `1` | `0` 时诊断端点与面板一并消失，行为与未实现前一致 |
| `VIBE_DIAG_AUDIT_MAX` | `200` | 导出包携带的审计元数据条数（夹紧 1..2000） |
| `VIBE_DIAG_LOG_CHARS` | `32000` | 日志环字符预算（夹紧 0..200000），`0` = 不带日志 |
| `VIBE_TIMING` | `1` | `0` 时耗时采样零副作用 |
| `VIBE_TIMING_SAMPLES` | `200` | 单个 span 的环形窗口（夹紧 10..2000） |

详细设计见 [M20 方案](docs/M20-PLAN.md) 与 [ADR-049](docs/ARCHITECTURE.md)。

## M21 Git 冲突解决与提交历史

Git 面板新增冲突区与提交历史区：

- **冲突（写，用户本人动作）**：点「解决冲突」打开逐块三方对照标签，每块选
  「采纳当前 / 采纳对方 / 两者都保留」后「应用并暂存」。服务端重新读取工作区
  文件、解析标记后重组，**不接收前端正文**；覆盖前自动落检查点，可从「回滚」
  找回。二进制 / 非 UTF-8 / 删除冲突 / 标记残缺会如实提示不可自动解决；也可在
  编辑器手动改完后点「标记已解决」（仍有标记会被拒绝）。
- **提交历史（只读）**：列表分页，支持「加载更多」；点任意提交打开详情标签
  （作者 / 时间 / 父提交 / 文件清单 / 增删计数 / 补丁），补丁过大按上限截断。
  历史与详情不写审计，也不提供 checkout / reset 入口。

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `VIBE_GIT_HISTORY_LIMIT` | `50` | 历史默认每页条数（夹紧 1..500） |
| `VIBE_GIT_CONFLICT_CHARS` | `200000` | 冲突详情读取上限（至少 4096） |
| `VIBE_GIT_COMMIT_CHARS` | `400000` | 提交详情补丁上限（至少 4096） |

详细设计见 [M21 方案](docs/M21-PLAN.md) 与 [ADR-050](docs/ARCHITECTURE.md)。

## M22 Git 历史深挖

在 M21 的提交历史基础上，补齐「查清来源」的四个只读视图（全部不写审计、
不新增门控、不改变任何既有 Git 读写行为）：

- **逐行归属（blame）**：在提交详情的文件行点「归属」，看每一行由哪次提交、
  谁、何时引入；点短 hash 可直接打开那次提交。整文件解析，按上限截断；二进制
  与未跟踪文件如实提示且不猜。
- **文件历史（追改名）**：点「历史」看单个文件的完整提交记录，`--follow`
  会跨改名追溯，改名前的提交不会断档。
- **修订对比**：在提交详情点「与父提交对比」，查看两个修订之间的文件清单、
  增删计数与 unified diff；也可直接访问任意 `base..head`。
- **分支拓扑**：历史区「拓扑图」按钮打开等宽文本图，服务端只回原样行，
  不做交互式提交树，也不提供 checkout / reset。

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `VIBE_GIT_BLAME_CHARS` | `200000` | 逐行归属输出上限（夹紧 4096..1000000） |
| `VIBE_GIT_COMPARE_CHARS` | `400000` | 修订对比补丁上限（夹紧 4096..1000000） |

详细设计见 [M22 方案](docs/M22-PLAN.md) 与 [ADR-051](docs/ARCHITECTURE.md)。

## M23 全局搜索替换

把「找一处、改一处」收进资源管理器，不再需要先让 Agent 跑一轮 grep：

- **搜索**：资源管理器上方的搜索框（`Ctrl+Shift+F`），支持 `Aa` 区分大小写、
  `.*` 正则与 glob 过滤。结果按文件分组、默认只展开第一个文件；点任意命中
  直接在编辑器里跳到该行。命中时文件树暂时隐藏，清空搜索（`Esc`）后恢复。
- **替换**：结果下方输入替换词 → 「预览替换」在标签页里逐文件查看 unified diff
  与增删计数 → 确认后「应用替换」。替换词按**字面量**写入，`\1` / `$1`
  不会被展开。
- **安全边界**：前端只发查询词与文件清单，**不回传任何文件正文**；服务端每次
  重新读盘、重新匹配。应用前逐文件核对命中数，与预览不一致直接 `409` 且整批不写。
  全部预检通过后走一个事务 + 一次检查点，可在检查点面板回滚。
- **范围**：只搜工作区根；跳过忽略目录、二进制与 > 2 MiB 文件；总命中默认 200、
  单文件最多 50 条、上下文默认 2 行、单次替换默认 50 个文件。
- **审计**：搜索与预览不写事件；落盘逐文件复用 `edit.save`
  （`strategy="replace"`、`hits` 为整数），零新增事件与门控。

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `VIBE_SEARCH_MAX_RESULTS` | `200` | 单次搜索总命中上限（夹紧 1..2000） |
| `VIBE_SEARCH_CONTEXT_LINES` | `2` | 命中上下文字数（夹紧 0..5） |
| `VIBE_REPLACE_MAX_FILES` | `50` | 单次批量替换文件数上限（夹紧 1..500） |

详细设计见 [M23 方案](docs/M23-PLAN.md) 与 [ADR-052](docs/ARCHITECTURE.md)。

## M24 远端工作区搜索替换

M23 的搜索框在远端工作区里直接可用，不另开一套入口：

- **透明换臂**：三条 `/api/search*` 的请求体不变；`_is_remote_workspace()` 为真时
  宿主改扫远端根，响应只多一个 `connection`。本机模式逐字段不变。
- **候选发现**：字面量走 `grep -rlF`；正则优先远端 `python3` 精确筛
  （避免 `grep -E` 与 Python `re` 的语义差异漏文件）；无 `python3` 时才退回
  `grep -rlE`，并在结果上标 `degraded:"grep-e"`。命中行与列号仍由本机复核，
  结果形状与 M23 一致。
- **写回保真**：替换保留远端原编码、BOM、CRLF 与末尾换行。
- **安全边界**：预览不写；应用前重读并核对命中数，与预览不符直接 `409` 且零改动；
  只读连接 `400`、越界 `403`、运行中 `409`；逐文件本机留底，审计复用
  `remote.file`，不新增事件与字段。
- **回退**：远端没有检查点，响应 `checkpoint:false` / `checkpointId:""`；
  写阶段中途失败时按预检时的旧字节回滚，并如实列出「已恢复 / 未恢复」文件。
- **界面**：结果汇总与预览标签带「远程 <连接名>」；命中点击打开远端面板的文件视图
  （不放行伪造的行内跳行）；只读连接禁用「应用替换」，搜索仍可用。

详细设计见 [M24 方案](docs/M24-PLAN.md) 与 [ADR-053](docs/ARCHITECTURE.md)。

## M25 代码导航二期

M19 已把「符号级只读查询」做进编辑器；M25 补齐三项日常跳转与检索，仍然**只读**：

- **全仓符号搜索**（`Ctrl+T`）：`GET /api/lsp/workspace-symbols` 先看服务器是否在
  `initialize` 里声明 `workspaceSymbolProvider` —— 声明了就走 `workspace/symbol`；
  没声明（或 LSP 不可用）且是**本机工作区**时降级为本地有界扫描
  （`degraded:"local-scan"`，最多 2000 个文件、单文件 2 MiB、结果封顶
  `lsp_symbols_max`）。远端工作区路径不在本机，**不伪造降级**，如实不可用。
- **快速打开文件**（`Ctrl+P`）：`GET /api/quick-open` 只做路径模糊匹配
  （子序列 + 评分：基名精确 > 前缀 > 包含 > 路径段前缀 > 连续命中），
  不需要语言服务器，也不受 LSP 状态影响；上限 `search_max_results`，超限标 `truncated`。
- **跳实现 / 跳类型**（`Ctrl+F12` / `Alt+F12`）：`GET /api/lsp/implementation` 与
  `GET /api/lsp/type-definition`，与跳定义同款位置口径（`line` 1 基 + `char` 0 基
  UTF-16 列）和 `_locations` 归一化（去重、排序、`outside` 标记）。
- **能力缺失如实降级**：三种查询都先看能力；未声明时**不发请求**，返回
  `{available:false, reason}` 而不是报错或空数组冒充成功。
- **边界不变**：零新增依赖、零新增 config / 环境变量 / 门控，导航**不写审计**
  （只读用户动作，ADR-006 / ADR-011 / ADR-048）；只连本机，远端沿用既有降级口径。

## M26 编辑器阅读辅助

M19 / M25 解决的是「跳到哪」，M26 补「这一处是什么」—— 三条查询仍然**只读**，
调用前先看 `initialize` 声明的能力，未声明时**不发请求**，返回 `{available:false, reason}`：

- **悬停文档**（鼠标停留 400ms 或 `Alt+H`）：`GET /api/lsp/hover` →
  `textDocument/hover`；正文归一化 `MarkupContent` / `MarkedString` / 纯字符串三种形态，
  单段 4000 字符、合计 8000 字符、最多 16 段，超出标 `truncated`。
- **参数提示**（输入 `(` 或 `,` 时请求）：`GET /api/lsp/signature` →
  `textDocument/signatureHelp`；签名最多 5 条、每条最多 32 个参数，参数标签支持
  字符串与 `[start,end]` 两种写法（按签名 label 切片），`activeSignature` /
  `activeParameter` 越界钳到 0。
- **同文件同名标记**（点击定位后请求）：`GET /api/lsp/highlight` →
  `textDocument/documentHighlight`；只标读写（`kind` 1 读 / 2 写 / 3 文本），
  条数复用 `lsp_references_max`（默认 500，夹紧 1..5000），文件超过 20 万字符不标记。
- **界面**：悬停卡与签名卡是仅前端浮层（不写盘、不落审计），可滚动、`Esc` 先收浮层；
  同名标记只在**只读视图**的着色底图上叠 `mark.hit-range`，编辑模式（`textarea` 无装饰层）
  如实不支持。
- **边界不变**：零新增依赖、零新增 config / 环境变量 / 门控、零新增审计事件；
  只连本机，远端工作区沿用既有「路径不在本机即不可用」口径。
  详细设计见 [M26 方案](docs/M26-PLAN.md) 与 [ADR-055](docs/ARCHITECTURE.md)。

## M27 编辑器基础编辑

M19 / M25 / M26 补的是「看懂与跳转」，M27 补最日常的**改** —— 全部是**纯前端文本变换**，
不发请求、不写盘、不落审计；保存仍由用户 `Ctrl+S` 显式触发：

- **行注释**（`Ctrl+/`）：按扩展名选前缀（`#` / `//` / `--` / `%` / `;`）；块内非空行
  全部已注释就去掉一层，否则整体加一层。表外类型（`md` / `css` / `html` / `json` 及未知）
  **不改文本**，只给一行提示，不猜注释符。
- **行操作**：`Alt+↑` / `Alt+↓` 上下移行，`Shift+Alt+↓` 向下复制行，`Ctrl+Shift+D` 删除行；
  支持多行选区，贴到文件边界时静默无操作。删行不用 `Ctrl+Shift+K`（该键已归行内改写）。
- **缩进**：有选区按 `Tab` 整体加一级、`Shift+Tab` 反缩进（无选区 `Tab` 仍归 FIM 补全）；
  `.py` 一级 4 空格，其余 2 空格，零配置。`Enter` 继承当前行缩进，行尾是 `{` `(` `[` `:`
  时多一级，不自动展开括号。
- **撤销**：所有改动走统一入口 `applyEdit`，优先 `document.execCommand('insertText')` 以保留
  原生撤销栈；命令不可用时退回文本拼接并手动派发 `input`，此时撤销不承诺。
- **边界不变**：零新增端点、依赖、config / 环境变量 / 门控与审计事件；只作用于编辑面
  `textarea`，只读视图与其它输入框完全不受影响。
  详细设计见 [M27 方案](docs/M27-PLAN.md) 与 [ADR-056](docs/ARCHITECTURE.md)。

## M28 编辑器符号补全

M26 补的是「停在原地读」，M27 补的是「就地改」；M28 补编辑器最后一块核心能力 ——
**符号级候选列表**。FIM ghost 只能续写模型生成的下文，列不出当前作用域有哪些符号：

- **触发**：输入标识符字符后按 180ms 防抖请求，`.` / `:` / `>` 立即请求；`Ctrl+Space`
  手动触发。输入法组合中、有选区、只读视图、远端文件与请求失败一律**不弹层、不弹错**。
- **候选**：`GET /api/lsp/completion` 一条只读 GET，最多 200 条（超出 `truncated` 如实提示），
  `label` / `detail` / `documentation` 均有字符上限；保留服务器顺序，只按前缀本地过滤。
- **键位**：弹层可见时 `↑` / `↓` 移动高亮、`Enter` / `Tab` 接受、`Esc` 只收弹层；
  **弹层不可见时全部键位保持原语义**（`Tab` 无选区仍归 FIM，`Enter` 仍自动缩进）。
- **只插入文本**：接受候选走 M27 的 `applyEdit`，只改 `textarea`；**不执行
  `additionalTextEdits`**、不承诺自动导入；snippet（`${1:x}` 等）摘要化为纯文本再插入，
  不会把占位符语法写进正文。保存仍由用户 `Ctrl+S` 显式触发。
- **诚实降级**：`initialize` 已声明 `completion` 能力；服务器未声明 `completionProvider`
  时直接返回 `available:false + reason`，**不发请求、不出空壳**。
- **边界不变**：零新增依赖、config / 环境变量、门控与审计事件；只连本机，远端工作区
  沿用既有「路径不在本机即不可用」口径。
  本轮同时修复编辑面 LSP 请求误带 `file:` 前缀、导致诊断 / 悬停 / 签名 / 定义 / 补全
  被宿主路径校验拒绝的既有缺陷。
  详细设计见 [M28 方案](docs/M28-PLAN.md) 与 [ADR-057](docs/ARCHITECTURE.md)。

## M29 编辑器内查找替换

M23 的替换是跨文件的，会离开当前编辑上下文；M27 / M28 补齐了就地改与符号补全，
但当前文件内「找一处、换一处」仍只能靠浏览器自带查找 —— 不能替换、没有计数、不能逐个跳：

- **入口**：编辑模式 `Ctrl+F` 打开查找栏，`Ctrl+H` 同时展开替换行；查询框 `Enter` /
  `Shift+Enter` 下一个 / 上一个，`F3` / `Shift+F3` 在栏可见时也可用，`Esc` 关闭并把
  焦点还给正文。只读视图 / diff / 预览标签不接管 `Ctrl+F`，仍回落到浏览器默认。
- **匹配**：默认字面量、大小写不敏感；`Aa` / `.*` / `ab` 分别切换大小写、正则、全词。
  非法正则只在栏内红边 + `0/0`，不弹 toast、不抛异常；单次最多算 2000 处，超出计数
  显示 `n/2000+`。
- **替换**：替换词按字面量写入（不展开 `$1` / `$&` / `\n`）；「替换」走 `applyEdit`
  覆盖当前匹配，「全部替换」按匹配列表拼一次 `applyEdit` —— **一步撤销**，最多 5000 处，
  超出如实提示。只改 `textarea`、不落盘，保存仍由用户 `Ctrl+S` 显式触发。
- **互斥与降级**：打开查找栏先收起 ghost / 符号补全 / 参数提示 / 悬停；`Esc` 顺序为
  查找栏 → 补全 → hover → signature → rename。不做全文高亮、跨文件、查询历史与多光标，
  零新增端点、依赖、config / 环境变量、门控与审计事件。
  详细设计见 [M29 方案](docs/M29-PLAN.md) 与 [ADR-058](docs/ARCHITECTURE.md)。

## 多智能体入口常驻化（M30 / ADR-059）

多智能体讨论（M14）与协作执行从落地起就只由环境变量门控、默认关闭。`.env` 不会自动加载，
桌面端又只继承父进程环境，界面上没有任何开关，用户很容易以为功能被删了。M30 把两个开关
搬进设置面板（顶部模型 chip → 设置 → 「多智能体」段）：

- **两项开关**：「启用多智能体讨论」控制左侧「智能体 / 讨论」入口；「启用协作执行」控制
  输入框上方「单智能体 / 多智能体」切换与「协作」页签；
- **持久化**：写入 `~/.vibe/settings.json`（`multi_agent_enabled` / `collaboration_enabled`，
  关闭状态同样落盘），重启后保持；
- **优先级**：`VIBE_MULTI_AGENT` / `VIBE_COLLABORATION` 仍最高 —— 环境变量已设时复选框置灰；
  治理面接管本机配置时，两项与模型字段一并置灰；
- **热生效**：保存后立即显示 / 隐藏入口，不重启；讨论进行中拒绝关闭多智能体，协作执行中
  拒绝关闭协作；空闲关闭协作会释放 `CollaborationService`，下次开启按需重建。

两项默认仍为关闭（fail-closed）。详细设计见 [M30 方案](docs/M30-PLAN.md) 与
[ADR-059](docs/ARCHITECTURE.md)。

## 讨论升级（M31 / ADR-060）

M14 的圆桌讨论能跑通，但常被评价为「不实用、不智能」：空工作区没有角色、各方凭记忆描述
同一个仓库、发言只有要点没有把握、次轮对所有分歧平均用力、共识是「全员一致」的布尔值、
结论是一段无法直接执行的文字、插话不能点名。M31 只改讨论，不动协作执行：

- **默认角色**：首次打开「智能体」页签且 `agents.json` 为空时，播种架构师 / 质疑者 /
  务实派，可改名、改提示词、停用或删除；显式清空后不会被强行恢复；
- **共同事实包**：开场一次性收集目录结构、议题关键词命中、用户附件与 `git diff --stat`
  摘要，每条可引用内容带稳定 `evidenceId`；有界、只读、不出机；
- **结构化发言**：`claim / reasoning / evidenceIds / confidence`。`fact` 断言没有本地核验
  证据即标「未核验」，可以发言但不能支撑共识；未知 `evidenceId` 只报数量，不回显文本；
- **首轮并行 + Top-2 质询**：≥3 位参与者时首轮并发（2 人仍串行）；第 2 轮只追问两条最
  关键的分歧，要求逐条回应或给出新依据；
- **加权收敛**：`confidence × 证据因子` 投票，输出 `consensus / majority / no_consensus`；
  胜出组含未核验事实直接阻断共识；
- **可执行结论**：主持人一次调用同时产出正文与结构化 `Decision`（结论 / 依据 / 分歧 /
  待办 / 风险 / 支持率），界面结论卡片提供「按此执行」，复用既有 `dispatch` 走审批；
- **@ 插话**：`@名称` / `@id` 只投递给被点名者，未点名者的提示词里不会出现该插话。

讨论仍是只读、不递归、共用审计；审计只记条数与状态，不记事实包与发言正文；结论仍
`wrap_untrusted`。详细设计见 [M31 方案](docs/M31-PLAN.md) 与
[ADR-060](docs/ARCHITECTURE.md)。

## 协作升级（M32 / ADR-061）

M15 的协作执行能跑通「计划 → 分工 → 验收 → 交付」，但计划与执行仍不够聪明：任务角色只是
自由文本、协调者看不到仓库事实、验收只靠模型一句话、任一任务失败即整场终局、两个任务
可以声明同一个交付物。M32 只升级协作执行，不动圆桌讨论：

- **角色绑定档案**：计划任务可用 `profileId` 绑定 M31 的智能体档案，执行者直接使用档案的
  `system_prompt`；未绑定或档案已删时回退通用提示，不阻断。档案里的工具清单在协作里
  一律忽略，执行者工具面不扩大；
- **共同事实包**：草案创建时把工作区目录结构、关键词命中与附件摘要带入规划，执行与验收
  看到同一份有界事实基线；任务可用 `evidenceIds` 精确引用，未知 ID 只剔除不报错；
- **结构化验收**：`acceptance` 支持 `{text, check}`，`check` 支持文件存在 / 最小体积 /
  包含 / 不包含 / 正则；本地预检在验收模型之前执行，不满足直接失败、不浪费验收调用，
  调度器采纳结果前再复核一次；
- **失败自动重试**：默认失败后自动重试 1 次（`VIBE_COLLABORATION_RETRIES`，0–3），
  `lastFailure` 注入下一次执行与验收提示；用户按停止、任务被阻塞或中断时绝不重试；
- **计划校验与界面**：跨任务重复交付物直接拒绝、自依赖明确报错；计划卡显示绑定档案、
  可核验条件数量、第几次尝试与上次失败原因。

关闭协作（`VIBE_COLLABORATION=0`）时端点、事件、数据库与工具面与改造前逐字节一致。
详细设计见 [M32 方案](docs/M32-PLAN.md) 与 [ADR-061](docs/ARCHITECTURE.md)。

## 交付落盘（M33-A / ADR-062）

M32 让成果「验得准」，但成果此前只停在 `.vibe/collaborations/<id>/artifacts/` 的隔离目录里，
「交付」只是复制到另一个目录：看不到会覆盖哪些文件、没有审批、写一半失败无法撤回。
M33-A 把「验收通过」到「工作区变更」补成可见、可控、可逆的一步：

- **冲突预览**：先算一份应用计划，逐个文件标 `new` / `same` / `changed` / `blocked`，
  界面上先看清单再决定；目标只能是工作区内相对子目录，绝对路径、`..` 越界、
  `.vibe` / `.git` 一律拒绝；
- **冲突策略**：`fail`（默认，任一冲突整体拒绝）/ `overwrite`（覆盖前备份原文件）/
  `skip`（只写新增，跳过冲突）；符号链接与同名目录不猜测意图，直接 `blocked`；
- **应用前审批**：`collaboration_apply` / `collaboration_rollback` 复用既有审批弹窗
  （`Risk.REVIEW`），并对每个待写文件走路径闸门；审批通过后重算计划，避免「批准的不是要写的」；
- **原子写与整体回滚**：逐文件临时文件 + 替换，写后校验 sha256；任一步失败即按记录倒序
  还原备份、删除本次新增文件，整场置 `rolled-back`，不会留下半个版本；
- **交付记录与撤回**：每次应用在 `.vibe/collaborations/applied/<record>.json` 留一份记录，
  项目里只存目标、策略、文件数与时间等元数据；撤回时若文件已被用户改动则拒绝覆盖；
- **应用后自动验证**：配置了 `verify_command`（`VIBE_VERIFY_COMMAND` 或 `VIBE.md` 的
  `verify:` 行）时，应用成功后在工作区跑一次，结果（`passed` / `failed` / `timeout` /
  `skipped`、exit code、耗时、尾部输出）写进交付记录与项目详情，界面直接显示；
  **验证失败不会自动回滚** —— 避免覆盖用户随后的人工修改，失败如实暴露；
- **改盘审计**：`apply` / `rollback` 无论成败都写审计（`collaboration.apply` /
  `collaboration.rollback`），包含项目、记录、目标、策略、文件数与验证结论；
  用户拒绝审批、冲突、写失败分别记为 `rejected` / `conflict` / `failed`。

只有 `succeeded` 且无修订要求的项目可应用。关闭协作（`VIBE_COLLABORATION=0`）时端点、
事件、库表与工具面逐字节不变。详细设计见 [ADR-062](docs/ARCHITECTURE.md)。

## 外部智能体参与讨论（M34-A / M34-B / ADR-063）

讨论里的「谁发言」变成可插拔的后端：内置模型之外，可以让本机的 Codex CLI 作为参与者
加入同一场圆桌，轮次 / 预算 / 结构化发言 / 收敛判定全部复用。

- **档案只存连接 id**：`agents.json` 里写 `"backend": {"kind": "cli", "ref": "codex"}`，
  命令、参数、超时放在 `.vibe/agent-backends.json`，由用户本人维护；
- **Codex CLI**：默认参数 `codex exec --sandbox read-only --skip-git-repo-check -`，
  prompt 与档案系统提示走 stdin，stdout 即发言文本；
- **白名单与无 shell**：命令按 basename 校验，默认只允许 `codex`；可在
  「智能体 → 允许的命令白名单」里扩充（落到用户级 `~/.vibe/settings.json` 的
  `agent_cli_allowed`，环境变量 `VIBE_AGENT_CLI_ALLOW` 优先）。argv 直接交给
  `Popen(shell=False)`，cwd 恒为工作区；
- **界面**：`GET/POST /api/agent-backends` 读写连接清单，`POST /api/agent-backends/test`
  只跑 `--version` / `codex login status` 做自检（不发真实发言、不消耗额度）；
  档案表单里可直接选择「内置 / 某个 CLI 连接」；
- **有界**：超时 1–600 秒（超时杀进程）、输出上限默认 200 KB（上限 1 MB）；
- **fail-closed**：连接清单缺失等于没有外部后端；坏 JSON / 非法条目 / `ref` 找不到
  只让该条发言失败并写明原因，不静默回退内置模型；旧档案行为逐字节不变。

详细边界见 [ADR-063](docs/ARCHITECTURE.md)，测试见
`packages/agent-core/tests/test_agent_backends.py`。

