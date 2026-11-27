# 客户端自动更新

> 适用版本：M9 起；M16 补齐发行版公钥注入、发布工具链与测试。
> 相关：`docs/DEPLOY.md` §10（发布操作）、`docs/ARCHITECTURE.md` ADR-030（信任模型）、
> `docs/M16-PLAN.md`（本轮范围）。

---

## 1. 一页速览

```text
壳 (Electron)                 宿主 (Python)                  源
─────────────                 ─────────────                  ────
启动静默检查 / 菜单「检查更新」
      │  GET /api/update/check?auto=1
      └──────────────────────────▶ update/service.py
                                     │ source.collect()
                                     ├──────────────▶ 治理面 GET /api/v1/client/updates/check
                                     └──────────────▶ 本地镜像 <基址>/<通道>/manifest.json
                                     │ 逐源验签（RS256）+ 平台/通道/灰度/撤销
      ◀── status: available ─────────┘
用户点「下载」  POST /api/update/download → 流式下载 + sha256 → staging
用户点「安装」  IPC vibe:update-apply(stagingPath) → 写 pending → 停后端 → spawn 安装器 → exit
```

**三条硬边界**：

1. 宿主**只下载不安装**；安装永远由用户触发，且只交给桌面壳。
2. 没有可信公钥时验签**失败**，不会「跳过校验」（fail-closed）。
3. 私钥只在治理面进程里（`<DATA_DIR>/release-signing.key`），客户端与清单里都没有。

---

## 2. 信任模型：sha256 与 signature 不是一回事

| 字段 | 作用 | 挡不住什么 |
|---|---|---|
| `sha256` / `size` | **传输完整性**：下载坏了、被截断 | 能改清单的人也能改这两个值 |
| `signature`（RS256） | **信任锚**：只有持发布私钥的人能签 | —— |

因此「镜像不可信」是可接受的：治理面镜像、内网盘、`file://` 目录被换掉都无所谓，
验签过不去就作废那个源。这也是为什么本地镜像的 `manifest.json` **必须**由
治理面签发（`release_client.py --local` 只是搬运，不自己造清单）。

---

## 3. 清单字段

签名输入 = 下列 `core` 字段的规范化 JSON（`governance/protocol.py` 与
`update/manifest.py::signing_input` 逐字节一致，测试 `test_update.py` 已锁定）。

| 字段 | 说明 |
|---|---|
| `version` | 语义化版本；**不比当前版本新**则不提示 |
| `channel` | `stable` / `beta` / `canary` |
| `platform` / `arch` | `windows` / `x64`；清单留空视为「不限」（镜像场景） |
| `sha256` | 64 位十六进制 |
| `size` | 字节数，必须 > 0 |
| `notes` | 发版说明（可空） |
| `mandatory` | 强制更新标记 |
| `minVersion` | 当前版本低于它 → 强制 |
| `seq` | 发布序号（同版本重发时递增） |
| `rolloutPercent` | 灰度百分比；**0 表示谁都不发**，不是「按默认 100」 |
| `revokedAt` | 非空 = 已撤销，客户端不再命中 |
| `url` | 安装包地址；相对路径由「基址/通道/文件名」推导 |
| `signature` / `pubkeyKid` | 签名与签名者指纹（不在签名输入内） |

安装包文件名固定为 `VibeAgent-Setup-<version>.exe`（白名单，防路径穿越与错版本）。

---

## 4. 取源与降级矩阵

按顺序两个源：**治理面 → 本地镜像**。每个源**独立验签**，验签失败的源被跳过。

| 治理面结果 | 行为 |
|---|---|
| 有更新且本机命中 | 直接用治理面的包 |
| `eligible=false`（灰度未命中 / 已是最新 / 已撤销） | **权威否定**：直接结束，不再看镜像（防止用镜像绕过灰度） |
| 未接入 / 网络失败 / 清单验签失败 | 记 note，降级本地镜像 |
| 两个源都拿不到 | `reason=无可用的更新来源`；若有源验签失败，标记 `hard_failure` |

---

## 5. 状态机

`idle → checking → available → downloading → staged → applied`，
任一环节出错进 `failed`（保留 `reason`）；`VIBE_UPDATE_DISABLE=1` 时整体不工作。

壳侧安装完后写 `pending.json`（`userData` 目录）；下次启动比对 `toVersion` 与当前版本，
用来判断「装成功了没有」。安装失败不会自动降级（避免把新版本已写过的用户数据搅乱）。

### 失败回退（M16 P4）

每次安装前，壳会把 staging 目录里**除本次目标之外**的安装包移到
`<userData>/update/previous/` —— 那是唯一能真正退回去的东西，装完这次就没了。

下次启动若发现「版本没变」：

| 对话框按钮 | 行为 |
|---|---|
| 重新安装 | 用 `pending.stagingPath`（若文件还在）重跑同一次安装 |
| 回退到 vX | 用 `previous/` 里版本号最大的安装包，由**用户点击**触发降级 |
| 关闭 | 什么都不做；界面 chip 进入「更新失败」，点开可直接「重新下载」 |

这里有两个刻意收窄的条件：

- **「回退到 vX」只有在上一版安装包版本 ≠ 当前版本时才出现**。「版本没变」意味着
  当前仍是旧版，此时 `previous/` 里的包通常就是当前版本，装回去等于重装同一版 ——
  没有意义，所以主路径是「重新安装」；
- **「重新安装」只在 `pending.stagingPath` 仍通过形态校验时出现**；安装包已被清理
  就只提示「可在界面顶部重新下载」。

**主动回退**（新版装上了但不好用）走菜单：**帮助 → 回滚到上一版…**。菜单项仅在
`previous/` 目录存在时显示；点开先确认，再按同一套 `applyStaging` 流程装回上一版
（同样写 pending、停后端、spawn、退出）。**没有任何自动降级**路径 —— 降级一律由
用户明确点击触发。


---

## 6. 配置项

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `VIBE_UPDATE_URL` | 空 | 更新源基址（治理面地址或 `file://` 镜像目录） |
| `VIBE_UPDATE_CHANNEL` | `stable` | 通道 |
| `VIBE_UPDATE_DISABLE` | 关 | 置 `1` 彻底关闭（高合规环境） |
| `VIBE_UPDATE_CHECK_ON_START` | 开 | 启动静默检查 |
| `VIBE_UPDATE_MAX_BYTES` | 见 config | 安装包大小上限 |
| `VIBE_UPDATE_DIR` | `<数据目录>/update` | staging 目录 |
| `VIBE_UPDATE_PUBKEY` | 空 | 显式覆盖公钥（JSON 文本或文件路径），优先级最高 |

桌面端 `config.json` 的 `updateUrl` / `updateChannel` 会透传成上面两项。

公钥优先级：`VIBE_UPDATE_PUBKEY` > 构建期内置 `update/_builtin.py` > 源码常量 `BUILTIN_PUBKEY`。
`_builtin.py` 由 `build_desktop.py --update-pubkey` 在打包前生成，**不入库**。

---

## 7. 发布

见 `docs/DEPLOY.md` §10。三个脚本：

- `scripts/build_desktop.py --installer --update-pubkey <pubkey.json>`：出安装包并注入信任锚；
- `scripts/release_client.py`：算 `sha256` → 发布 / `--dry-run` 预演 / `--local` 生成本地镜像 / `--pubkey-out` 导出公钥；
- `scripts/e2e_package.py --require-update-pubkey`：冒烟时强制断言产物内置了公钥。

---

## 8. 排障

| 症状 | 多半是 |
|---|---|
| 客户端一直「检查失败」 | 发行版没注入公钥（构建日志有 `[警告] 未指定 --update-pubkey`） |
| 有公钥但验签总失败 | 内置公钥与治理面当前私钥不是一对（换过 `release-signing.key`）→ 重新导出公钥并重打包 |
| 治理面有版本但客户端说无更新 | 通道/平台/架构不匹配；或 `rolloutPercent` 未命中（灰度按设备稳定标识分桶） |
| 灰度 0% 却仍有人升级 | 旧版本客户端（M16 前）：0% 曾被读成 100%，且会降级到镜像。升级到本版后修复 |
| 撤销后仍提示更新 | 客户端拿到的是缓存清单 → 重新 `check`；服务端 `revokedAt` 生效后 `check` 不再返回该版本 |
| 点「安装」后没反应 | 壳日志看 `vibe:update-apply`；staging 路径必须绝对且文件名符合白名单 |
| 启动提示「更新没有生效」 | 安装器没跑完或被拦。选「重新安装」重试；上一版版本与当前不同时才有「回退到 vX」 |
| 新版不好用想退回旧版 | **帮助 → 回滚到上一版…**（仅当 `previous/` 有留存安装包时显示）；**不会**自动降级 |

---

## 9. 测试

| 层 | 文件 |
|---|---|
| 内核（验签 / 下载 / 双通道 / 公钥优先级） | `packages/agent-core/tests/test_update.py` |
| 宿主三端点 | `packages/agent-core/tests/test_update_http.py` |
| 壳侧 pending 与 apply 顺序、上一版留存/回退选择 | `apps/desktop/tests/update-pending.test.js`、`update-retain.test.js`、`update-path.test.js` |
| 治理面发布/撤销/权限 | `apps/server/tests/`（见 releases 相关用例） |
