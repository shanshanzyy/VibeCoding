# M16 · 客户端自动更新收口

| 项 | 内容 |
|---|---|
| 版本 | v1.0 |
| 日期 | 2026-11-13 |
| 前置 | M0–M15 已交付；自动更新骨架已随 commit `9a40455` 合入，但无文档、无测试、发行版不可用 |
| 定位 | 把已有骨架补成「**能发布、能验证、能回退**」的完整链路：改的是一处阻断项 + 工具链 + 测试 + 文档，**不重写更新业务** |
| 上游文档 | `docs/M1.5-PLAN.md`（D1 分发冒烟）、`docs/ARCHITECTURE.md`（ADR-003 零依赖 / ADR-006 审计只记元数据 / ADR-011 用户本人动作）、`docs/DEPLOY.md` |

---

## 0. 现状盘点（已落地，本轮一律复用、不改语义）

| 层 | 位置 | 已实现 |
|---|---|---|
| 内核 | `agent_core/update/` | `keys.py` RS256 验签与公钥优先级；`manifest.py` 清单校验（版本/平台/架构/通道/灰度/撤销/kid）；`download.py` 流式下载 + sha256 + 大小上限 + 原子落 staging；`source.py` 治理面 / 本地镜像双通道逐源验签；`state.py` 状态机；`service.py` 编排；`cli.py` |
| 宿主 | `host/server.py` L1084 / L1095 / L1355 | `GET /api/update/check`（检查不下载）、`GET /api/update/status`、`POST /api/update/download`（只回 `stagingPath`，不自动安装） |
| 界面 | `host/ui/app.js` L497–705、L10267–10281；`index.html` L1170 附近 | 标题栏更新 chip（默认隐藏）+ 弹窗「稍后 / 下载 / 安装」；状态随 SSE 快照恢复 |
| 壳 | `apps/desktop/src/update.js`、`main.js` L177 / L225–247 / L284–334 / L473 / L533 | `vibe:update-apply` 只接 staging 路径；路径形态白名单；pending marker；启动静默检查；菜单「检查更新」 |
| 治理面 | `vibe_server/releases.py`、`api/routes.py` L734–815 | `GET/POST /api/v1/client/releases`、`POST /client/releases/revoke`、公开 `GET /api/v1/client/updates/check`；**签名在服务端完成**，私钥不出进程 |
| 配置 | `agent_core/config.py` L441–459 | `update_channel / update_base_url / update_disabled / update_check_on_start / update_max_bytes / update_dir / update_pubkey`，对应 `VIBE_UPDATE_*`；默认**可用**，合规环境用 `VIBE_UPDATE_DISABLE=1` 关 |

结论：业务逻辑齐了，缺的是「发行版能验签 + 发得出 + 测得着 + 说得清 + 退得回」。

---

## 1. 缺口（按阻断程度排序）

| # | 缺口 | 证据 | 影响 |
|---|---|---|---|
| G1 | **发行版无法验签** | `update/keys.py` L51 `BUILTIN_PUBKEY: dict \| None = None`；`scripts/build_desktop.py` 无任何公钥注入 | 打包出来的客户端 check 必然 `failed`，只能靠环境变量 `VIBE_UPDATE_PUBKEY` 临时救 |
| G2 | **没有发布工具链** | `POST /api/v1/client/releases` 要求手填 `version/sha256/size/url`；`scripts/` 无对应脚本；本地镜像 `manifest.json` 无生成器 | 「发一个版本」只能手写 HTTP，易错且无法复现 |
| G3 | **测试为零** | `packages/agent-core/tests` 无 `test_update*`；宿主三个端点无覆盖；`apps/server/tests` 无 releases 专项；壳侧仅 `update-path.test.js`（只测路径白名单） | 验签失败、sha256 不符、灰度、撤销、pending 判定全靠人肉 |
| G4 | **文档与代码矛盾** | `apps/desktop/README.md` L325 / L392 仍写「没有自动更新」；`docs/` 无更新章节 | 运维不知道密钥怎么配、镜像怎么搭 |
| G5 | **失败无回退** | `main.js` L207 只读 pending marker 判断「是否生效」 | 安装失败只能手动重装，且用户不知道上一版安装包在哪 |

---

## 2. 范围

### 要做

| 阶段 | 工作 | 优先级 |
|---|---|---|
| P0 | 发行版注入内置公钥，让装机版能验签 | **P0（阻断）** |
| P1 | 发布工具链：一条命令把安装包发布到治理面 / 生成本地镜像 | **P0** |
| P2 | 测试：内核 update 单测 + 宿主端点 + 治理面 releases + 壳侧 pending/apply | **P0** |
| P3 | 文档：`docs/UPDATE.md`、README 更正、DEPLOY 补密钥与发布 | P1 |
| P4 | 失败回退：保留上一版安装包 + pending 不匹配时给「重新下载」入口 | P2 |

### 明确不做

- ❌ 代码签名证书（Windows Authenticode / SmartScreen 消除）
- ❌ 增量 / 差分升级、断点续传
- ❌ mac / linux 安装包与更新
- ❌ 重写 `update/*` 的验签、下载、状态机语义（**只补，不改**）

---

## 3. 任务分解

### P0 发行版注入内置公钥（阻断项）

**约束**：公钥是信任锚，只能来自构建期或显式环境变量；**私钥永不进仓库、不进客户端**。治理面已能在 `GET /client/releases` 回 `pubkey`，所以发布侧与客户端侧的公钥天然同源。

| 子任务 | 内容 |
|---|---|
| P0.1 | 新增 `agent_core/update/_builtin.py`：仅含 `PUBKEY = {...}` 或 `PUBKEY = None`；加入 `.gitignore`（构建期生成物，不提交） |
| P0.2 | `update/keys.py`：`load_pubkey()` 在 `VIBE_UPDATE_PUBKEY` 之后、`BUILTIN_PUBKEY` 之前读 `_builtin.PUBKEY`；`BUILTIN_PUBKEY` 保留为手工兜底。优先级：**env > `_builtin` > `BUILTIN_PUBKEY`** |
| P0.3 | `scripts/build_desktop.py`：新增 `--update-pubkey <json文件>`（或读 `VIBE_UPDATE_PUBKEY_FILE`），在 PyInstaller 打包前写 `_builtin.py`；未提供时**不写**并打印明确警告（不静默产出一个更新必失败的包） |
| P0.4 | 同一脚本加一条自检：产出的 `resources/backend/version.json` 里的版本与 `agent_core.__version__`、`apps/desktop/package.json` 三处一致（沿用 `test_packaging.py` 已有约束，脚本里提前失败） |
| P0.5 | `scripts/e2e_package.py`：打包后断言「内置公钥非空」+ 用一次性假清单跑一次 `manifest.verify()` 成功/失败各一例 |

**验收**：`python scripts/build_desktop.py --backend --update-pubkey <pub.json>` 后，产出的二进制里 `load_pubkey()` 回该公钥；不给 `--update-pubkey` 时构建日志有显著警告且 `e2e_package.py` 对应断言标红。

### P1 发布工具链

| 子任务 | 内容 |
|---|---|
| P1.1 | 新增 `scripts/release_client.py`：读 `dist/desktop/installer/VibeAgent-Setup-<版本>.exe` → 校验文件名版本 == `agent_core.__version__` == `package.json` → 算 `sha256` / `size` → `POST /api/v1/client/releases`（`--server`、`--token`、`--channel`、`--notes`、`--rollout`、`--mandatory`、`--min-version`） |
| P1.2 | 同一脚本 `--local <dir>`：把安装包复制进镜像目录并生成 `manifest.json`（字段与治理面清单同构），供 `file://` / 内网盘场景；`--pubkey-out <file>` 导出公钥给 P0 用 |
| P1.3 | `--dry-run`：只打印将提交的字段与哈希，不发请求（发布这类不可逆动作必须能预演） |

**验收**：`--dry-run` 输出与实际提交字段逐字段一致；`--local` 产出的目录能被 `update/source.py` 的 local 分支直接消费（用 P2 的单测覆盖）。

### P2 测试（这是本轮的主要工作量）

| 子任务 | 内容 |
|---|---|
| P2.1 | `tests/test_update.py`：`manifest.verify()` 正 / 反例（签名不符、kid 不符、sha256 不符、平台 / 架构不匹配、通道不匹配、版本不更新、低于 `minVersion`、灰度桶边界、`revoked`）；`download.package_filename` 白名单；`source` 双通道降级矩阵与「逐源独立验签」 |
| P2.2 | 同文件：`download_to_staging()` 的原子性（`.tmp` 残留清理）、大小上限、sha256 不匹配时**不落最终文件** |
| P2.3 | `tests/test_update_http.py`：宿主 `/api/update/check`、`/status`、`/download` 三端点；`VIBE_UPDATE_DISABLE=1` 时逐字节降级；未配置公钥时 `failed` 的原因文案 |
| P2.4 | `apps/server/tests/test_releases.py`：`publish` 权限（`release:write`）、`check` 公开可访问且不泄漏私钥、`revoke` 后不再命中、`pubkeyKid` 与签名一致 |
| P2.5 | `apps/desktop/tests/update-pending.test.js`：`readPending / writePending / clearPending` 与 `applyStaging` 的顺序（先写 marker → 停后端 → spawn → exit），用注入的假 fs / spawn / app 断言调用顺序 |

**验收**：新增用例全部通过；`python -m unittest discover -s tests -t .` 与 `node --test apps/desktop/tests` 全绿。

### P3 文档

| 子任务 | 内容 |
|---|---|
| P3.1 | 新增 `docs/UPDATE.md`：链路图（壳 → 宿主 → 内核 → 源）、清单字段、验签顺序、双通道降级矩阵、灰度与撤销、`VIBE_UPDATE_*` 全量表格、排障（公钥没注入 / 源不可达 / 安装器未启动） |
| P3.2 | `apps/desktop/README.md` 更正「没有自动更新」两处；补「检查更新」菜单与 pending 行为 |
| P3.3 | `docs/DEPLOY.md` 补：治理面发布密钥从哪来、怎么把公钥交给打包、发布一条版本的操作步骤 |

### P4 失败回退（可选，P2 之后按需）

- 安装前把上一版安装包留在 `%LOCALAPPDATA%/.../update/previous/`；
- 启动时若 pending `toVersion` 与当前版本不符，chip 进入 `failed` 并给「重新下载」直达按钮；
- 启动对话框给「重新安装 / 回退到 vX / 关闭」；「回退到 vX」只在上一版版本与当前不同时出现
  （否则装回去等于重装同一版），并新增「帮助 → 回滚到上一版…」承接「新版不好用」；
- **不自动降级安装**（避免把用户按回旧版的坑），只给明确的一步操作。

---

## 4. 关键设计取舍

1. **公钥只进构建期，不进请求体**。客户端只验签，治理面只签名；`GET /client/releases` 回公钥是为了让运维核对 kid，不是分发信任。
2. **不把发布做成后台自动任务**。发布是不可逆动作，`release_client.py` 只做「算哈希 + 调一次已鉴权 POST」，不上传安装包本体（安装包放 Releases / 内网盘，`url` 指过去）。
3. **P0 的失败必须显性**：未注入公钥的包要在构建日志和 `e2e_package` 里同时报警，宁可让流水线红，也不让用户装上一个「检查更新永远失败」的版本。
4. **P4 不自动回滚**：装失败与「装错版本」是两类问题，自动降级会把「新版本已写进用户数据」的状态搞乱；只提供可执行的一步。

---

## 5. 建议实施顺序

`P0.1 → P0.2 → P0.3 → P2.1/P2.2（先让内核可测）→ P1.1/P1.2 → P0.5/P2.3 → P2.4/P2.5 → P3 → P4`

理由：先补 `_builtin` 与 `load_pubkey`（最小改动、可单测），再让单测把验签矩阵钉住，发布脚本才有一个可信的对照物；文档最后写，因为字段与行为此时才稳定。

---

## 6. 落地记录（2026-11-13）

P0 / P1 / P2 / P3 / P4 均已完成。

| 项 | 结果 |
|---|---|
| P0 公钥注入 | `update/_builtin.py`（生成物，已 gitignore）+ `keys.builtin_pubkey()` 优先级 env > `_builtin` > 常量；`build_desktop.py --update-pubkey` 打包前写入，未指定时写回 `None` 并打印显著警告；`e2e_package.py --require-update-pubkey` 可把发行版这条打成硬门 |
| P1 发布工具链 | `scripts/release_client.py`：`--dry-run` / 发布 / `--local` 本地镜像 / `--pubkey-out`；文件名与版本强校验 |
| P2 测试 | 新增 `tests/test_update.py`（55 例）、`tests/test_update_http.py`（6 例）、`apps/server/tests/test_releases.py`（15 例）、`apps/desktop/tests/update-pending.test.js`（4 例） |
| P3 文档 | 新增 `docs/UPDATE.md`；`docs/DEPLOY.md` §10 发布流程、§11 排障；`apps/desktop/README.md` 两处「没有自动更新」改为现状描述 |
| P4 失败回退 | `update.js` 新增 `retainPreviousInstaller` / `findPreviousInstaller`：安装前把 staging 里非目标的安装包搬到 `<userData>/update/previous/`；`main.js` 的 `notifyPendingUpdate` 在「版本没变」时给「重新安装 / 回退到 vX / 关闭」三个**用户主动点**的按钮（「回退到 vX」仅在上一版版本 ≠ 当前版本时出现）；新增「帮助 → 回滚到上一版…」菜单承接「新版装上了但不好用」，点开先确认再走同一套 `applyStaging`；界面 `failed` 状态的按钮改为「重新下载」并直接显示失败原因；无任何自动降级路径 |
| 顺带修掉 | ① `manifest.py` 的 `rolloutPercent=0` 被 `or 100` 读成全量；② `source.py` 在治理面「灰度未命中」时丢弃清单、继续降级到本地镜像，等于用镜像绕过灰度 —— 现在权威否定会直接收口 |

**验证**：`python -m unittest discover -s tests -t .` 1637 项通过（1 跳过）；
`apps/server` 的 `test_releases` 15 项通过；`apps/desktop` 的 `node --test "tests/*.test.js"` 16 项通过（新增 4 项回退用例）；
`build_desktop.install_update_pubkey()` 写了→读到 kid 一致、重置→空进程 `builtin_pubkey()` 为 None。
