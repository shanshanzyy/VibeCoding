# M30 里程碑：多智能体入口常驻化 —— 设置面板开关 / 持久化 / 热生效

| 项 | 内容 |
|---|---|
| 版本 | v1.0（2026-11-17，已交付） |
| 前置 | M0–M29 已交付。开工基线：`packages/agent-core` **1960 tests OK（skipped=1）**；`apps/server` **459 tests OK（skipped=25）**；`apps/desktop` **16 passed** |
| 定位 | M14 的圆桌讨论与协作执行一直是「环境变量门控、默认关闭」。界面里既没有开关也没有入口，用户会以为功能被删了。M30 把两个开关搬进设置面板：可发现、可持久化、保存即生效 |
| 上游文档 | `docs/M14-PLAN.md`（多智能体讨论）、`docs/ARCHITECTURE.md`（ADR-003 零依赖 / ADR-006 审计只记元数据 / ADR-011 用户本人动作 / ADR-043 多智能体圆桌讨论） |
| 编号说明 | ADR 已到 **ADR-058** → 本里程碑新增 **ADR-059（多智能体入口由环境变量门控改为设置面板常驻开关）** |
| 规模估算 | 不写工期；按 A→E 顺序交付，每阶段独立可回归、可验收 |
| 已定档的范围决策 | ① **复用 `/api/settings`**，零新增 HTTP 路由；② **默认仍为关闭**（fail-closed）；③ **环境变量优先**：已设时设置项置灰且不参与覆盖；④ 保存后**热生效**，不重建 Session；⑤ 讨论 / 协作**进行中拒绝关闭**；⑥ 治理面接管本机配置时，两项开关与模型字段一并置灰 |

---

## Context（为什么做）

M14 的讨论与后续的协作执行从落地起就是「默认关闭 + 仅环境变量注入」：

- `VIBE_MULTI_AGENT=1` → 左侧「智能体 / 讨论」入口；
- `VIBE_COLLABORATION=1` → 输入框上方「单智能体 / 多智能体」切换与「协作」页签。

问题不在能力，而在**可发现性**：

1. `.env` 不会被自动加载，设了文件不等于进程里有变量；
2. 桌面端继承父进程环境变量，用户在终端里设的值不一定传给 GUI；
3. 界面上没有任何提示告诉用户「有这个功能，只是没开」。

结果就是「功能看起来消失了」。M30 把这两个门控搬进设置面板，让开关成为产品的一部分，而不是部署时的隐藏知识。

---

## 0. 调研结论：已有能力与真实缺口

### 0.1 已落地可复用（**本轮一律复用、不改语义**）

| 能力 | 位置 | 本轮怎么用 |
|---|---|---|
| 用户级设置读写 | `agent_core/host/settings.py` 的白名单 + `load_settings` / `save_settings` | 只加两个布尔键，沿用「空串不改、显式存在才落盘」的规则 |
| 启动覆盖链 | `server.main()` 的 `effective_*_overrides` → `Config.load(**overrides)` | 新函数与模型 / 联网同一条链并行加入 |
| 设置热生效 | `apply_settings` 的 `replace(current.config, **changes)` + 同步 `agent.config` / `ctx.config` | 两个开关走同一入口，保存后立即生效 |
| 会话能力描述 | `Session.describe()` 动态读配置追加 `multiAgent` / `collaboration` | 配置一变，`/api/state` 与界面入口同步变化，无需重建 Session |
| 协作服务懒加载 | `Session.collaboration_service()` + 配置门控 | 关闭时释放服务，下次开启按需重建 |
| 界面门控 | `applySession` 读 `info.multiAgent?.enabled` / `info.collaboration?.enabled` | 不改界面门控，只补「怎么把开关打开」 |

### 0.2 本轮真正的缺口（**均有代码证据**）

| # | 缺口 | 证据 |
|---|---|---|
| 1 | 设置白名单里没有这两个键 | `settings.py` 的 `_BOOL_KEYS` 只含补全 / MCP / 联网相关字段 |
| 2 | 启动链只认环境变量 | `server.main()` 只合并模型、补全、联网三组覆盖，`Config.multi_agent_enabled` / `collaboration_enabled` 恒为默认 `False` |
| 3 | `POST /api/settings` 不接受两个键 | `apply_settings` 的解析与 `changes` 白名单里没有 `multiAgentEnabled` / `collaborationEnabled` |
| 4 | 设置面板没有对应控件 | `ui/index.html` 的模型设置弹层只有模型 / 补全 / 联网三段 |
| 5 | 关闭协作没有释放路径 | `Session` 只有懒加载入口，没有「关掉并释放」的方法 |

---

## 1. A 阶段：设置层（白名单 / 环境变量映射 / 覆盖计算）

- `_BOOL_KEYS` 增加 `multi_agent_enabled`、`collaboration_enabled`：两者按「显式存在」落盘，`False` 同样写入，避免「关掉后重启又变回默认」。
- `_ENV_FOR_TYPED` 增加 `VIBE_MULTI_AGENT`、`VIBE_COLLABORATION`：环境变量锁定检查（`env_locked_fields`）自动覆盖这两项。
- 新增 `effective_agent_mode_overrides(env, settings)`：
  - 环境变量已设（去空白后非空）→ **不传**该字段的 override，保持 `Config.load` 的环境变量优先级；
  - 否则设置文件里是 `bool` 才采纳；
  - 两项都缺省时不产生任何 override，行为与 M29 及以前逐字节一致。

## 2. B 阶段：启动链（与模型 / 联网同一条优先级）

`main()` 中在联网覆盖之后追加：

```python
overrides.update(effective_agent_mode_overrides(os.environ, load_settings()))
```

优先级固定为：**环境变量 > `~/.vibe/settings.json` > `Config` 默认（关）**。

## 3. C 阶段：热生效与关闭守卫

`POST /api/settings`：

- 接受 `multiAgentEnabled` / `collaborationEnabled`，非布尔值回 400（与既有字段同口径）。
- 配置替换后由 `describe()` 动态反映；界面在响应携带 `session` 时调用 `applySession()`，入口与「单/多智能体」切换立即出现或消失。
- **关闭守卫**：
  - 讨论进行中（`discussion_active()`）拒绝关闭多智能体 → 409「已有讨论正在进行，无法关闭多智能体，请先停止讨论」；
  - 协作执行中（`collaboration_active()`）拒绝关闭协作 → 409「协作任务正在执行，无法关闭协作，请先停止项目」。
- 关闭协作时调用 `disable_collaboration()`：在锁内 `close()` 并置空，释放工作线程与连接；下次开启仍走懒加载。
- `GET /api/settings` 回显两项，`envLocked` 同时返回两项的锁定状态。

## 4. D 阶段：界面（设置面板 + 置灰规则）

设置面板（顶部模型 chip 打开）在联网段之后新增「多智能体」段：

- 「启用多智能体讨论 —— 打开左侧『智能体』档案与『讨论』页签（环境变量 VIBE_MULTI_AGENT 优先）」；
- 「启用协作执行 —— 输入框上方出现『单智能体 / 多智能体』切换，并打开『协作』页签（环境变量 VIBE_COLLABORATION 优先）」；
- 段落说明：两项默认关闭；保存后立即生效；进行中的讨论 / 协作不允许被关闭；协作执行仅支持本地工作区。

置灰规则：

1. 环境变量已设 → 对应复选框 `disabled`，悬停提示「由环境变量 VIBE_* 锁定，界面修改不会生效」；
2. 治理面已接管本机配置（`modelLocked`）→ 两项与模型字段一并 `disabled`，提示「治理面已接管本机配置，界面修改不会生效」；
3. 置灰的字段不进入提交体，避免「能点但 400」。

## 5. E 阶段：文案与示例配置

- `Session` 的两处拒绝文案改为「未启用（可在设置面板开启，或设 VIBE_* =1）」，让报错本身成为发现路径。
- `.env.example` 补充 `VIBE_COLLABORATION`，并注明「M30 起可在设置面板开启并持久化，环境变量优先」。

---

## 6. 验收与测试

### 6.1 单元 / 接口测试

- `tests/test_host_settings.py`：**47 tests OK**
  - 新增：两项布尔 roundtrip（`False` 也落盘）、env 锁定覆盖两项、`effective_agent_mode_overrides`（env 优先 / settings 生效 / 非 bool 忽略）；
  - 新增：GET 默认两项 `False`；POST 开启 → session 出现字段 → GET 回显 → 关闭 → 字段消失 → 文件落盘 `False`；非布尔值 400。
- 多智能体 / 协作相关：`tests.test_multi_agent` + `tests.test_collaboration` + `tests.test_collaboration_http`：**62 tests OK**。

### 6.2 全量回归

| 包 | 结果 |
|---|---|
| `packages/agent-core` | **1967 tests OK（skipped=3）**（基线 1960 + 本轮新增 7） |
| `apps/server` | **459 tests OK（skipped=25）** |
| `apps/desktop` | **16 passed** |

### 6.3 运行态验证

- 临时设置文件 + 真实宿主：默认两项 `false` → `POST` 开启后 `/api/state` 立即出现 `multiAgent` / `collaboration` → 关闭后字段消失 → 重启宿主仍为开启（持久化生效）。
- 环境变量设 `VIBE_MULTI_AGENT=0` 时，设置文件里的 `true` 不生效，`/api/settings` 报 `envLocked.multi_agent_enabled = true`。
- 开 / 关两次 `POST` 后，`~/.vibe/settings.json` 内容与请求一致。
- 界面层：`node --check ui/app.js` 通过；运行实例 `GET /` 返回的 HTML 含两个复选框；「保存 → `applySession`」路径由接口级等价验证（`/api/state` 字段出现 / 消失）覆盖。本轮浏览器桥接不可用，未做真实点击。

---

## 7. 明确不做

- 不新增任何 HTTP 路由、依赖、审计事件；两个开关只走既有 `/api/settings`。
- 不改多智能体讨论 / 协作执行的能力边界：讨论仍只读、不递归、结论经 `wrap_untrusted` 回主对话；协作仍仅支持本地工作区。
- 不改变默认值（仍为关闭），不做「首次启动自动开启」。
- 不新增「治理面远程配置这两个开关」的通道；治理面接管时界面直接置灰。
- 不调整设置面板的信息架构（本轮只追加一段），也不改左侧栏的入口样式。

---

## 8. 风险与回退

| 风险 | 处理 |
|---|---|
| 设置文件被写坏导致启动失败 | 沿用 `load_settings` 的坏文件自愈（回默认），两个键逐键类型校验 |
| 关闭协作时仍有任务在跑 | 服务端 409 拒绝，提示先停止；只有空闲时才释放服务 |
| 环境变量与界面设置冲突 | 环境变量恒优先；界面置灰并给出原因，不静默覆盖 |
| 治理面接管后本地改配置无效 | 与模型字段一致置灰，服务端保存时同样拒绝 |
| 回退 | 删除设置文件中的两个键即回到 M29 行为（默认关闭），无需改代码 |

---

## 9. 交付物清单

| 类型 | 文件 |
|---|---|
| 代码 | `agent_core/host/settings.py`、`agent_core/host/server.py`、`agent_core/host/session.py` |
| 界面 | `agent_core/host/ui/index.html`、`agent_core/host/ui/app.js` |
| 测试 | `tests/test_host_settings.py` |
| 配置示例 | `.env.example` |
| 文档 | 本文件、`docs/ARCHITECTURE.md`（ADR-059）、根 `README.md`、`packages/agent-core/README.md` |
