# K8s 集群实测清单（M35-H3）

这份清单是 [README.md](README.md) §4「验证」的**可执行展开**：逐项给出命令、
期望与证据列。仓库只能保证清单完整、可 `apply`；**是否通过以测试集群的实测记录
为准**，不要在没跑的情况下把本文件当成验收结论。

> 现状（2026-11-20）：仓库侧只完成静态核验，测试集群演练**未执行**。
> 执行时把每项的「实测 / 证据」填上，失败的项按最后一节的判定处理。

## 0. 前置条件

| 项 | 要求 |
|---|---|
| `kubectl` 上下文 | 指向**测试**集群，命名空间 `vibe-governance` 可创建 |
| 镜像 | `deployment.yaml` 的 `image` 已替换为内网可达版本（**不要用 `latest`**） |
| Secret | `vibe-governance-secrets` 已存在，`VIBE_SRV_JWT_SECRET` ≥32 字符、`VIBE_SRV_DB` 指向共享 PG |
| Ingress | 集群有 `nginx` IngressClass；真实 TLS 证书已就位 |
| 共享 PG | 可达且有备份；演练前后各留一次快照 |

演练前先记录版本与时间，便于回滚对照：

```bash
kubectl version --short
kubectl -n vibe-governance get deploy -o wide || true
date -Iseconds
```

## 1. 证据表

| # | 验证项 | 命令 | 期望 | 实测 | 证据 |
|---|---|---|---|---|---|
| D1 | 预检 | `kubectl apply --dry-run=server -f infra/k8s/` + `kubectl diff -f infra/k8s/` | 零报错；diff 为空或仅预期变更 | 未执行 | |
| D2 | Secret 就位 | `kubectl -n vibe-governance get secret vibe-governance-secrets` | 存在，键齐全 | 未执行 | |
| D3 | 滚动更新 | `kubectl -n vibe-governance rollout status deploy/vibe-governance` | 成功；2 Pod `READY 1/1`；滚动期间 `maxUnavailable: 0` 生效 | 未执行 | |
| D4 | readiness | Pod 内 `curl -i http://127.0.0.1:8787/healthz`；外部持续请求 2 分钟 | 200；持续请求零 5xx | 未执行 | |
| D5 | PDB | `kubectl -n vibe-governance get pdb`；`kubectl drain <node> --ignore-daemonsets --delete-emptydir-data` | `ALLOWED DISRUPTIONS=1`；排水时至少 1 个 Ready | 未执行 | |
| D6 | NetworkPolicy | 从非白名单命名空间 `curl` Service；从 Ingress / monitoring 命名空间 `curl` | 前者超时/拒绝；后者可通；CNI 不支持时标 N/A | 未执行 | |
| D7 | 多实例登录连续性 | 同一账号连续 20 次请求，用 `port-forward` 轮询两个 Pod | 零 401；配额连续、不出现「另一台不认账」 | 未执行 | |
| D8 | 回滚 | `kubectl -n vibe-governance rollout undo deploy/vibe-governance` | 旧版本 Pod Ready，`/healthz` 200 | 未执行 | |
| D9 | 故障注入 | 暂停 PG（或 `kubectl -n vibe-governance patch` 临时改错 DB 指向）→ 观察 → 恢复 | readiness 变 503 且被摘流；**liveness 不触发重启风暴**；恢复后自动 Ready | 未执行 | |
| D10 | 清理重建 | `kubectl delete -f infra/k8s/` 后重新 `apply` | 可干净重建；数据由 PG 保留 | 未执行 | |

## 2. 逐项命令

### D1 预检

```bash
kubectl apply --dry-run=server -f infra/k8s/
kubectl diff -f infra/k8s/
```

`--dry-run=server` 会真正走 API Server 校验（比 client 端更严格）；`kubectl diff`
用来确认「将要变更什么」。两者任一报错即失败，**不要**用 `apply --force` 绕过。

### D2 Secret

```bash
kubectl -n vibe-governance get secret vibe-governance-secrets \
  -o jsonpath='{.data}' | python -c "import json,sys;print(sorted(json.load(sys.stdin).keys()))"
```

期望包含 `VIBE_SRV_DB` 与 `VIBE_SRV_JWT_SECRET`。不要在输出里打印值。

### D3 滚动

```bash
kubectl -n vibe-governance rollout status deploy/vibe-governance --timeout=5m
kubectl -n vibe-governance get pods -l app=vibe-governance -o wide
kubectl -n vibe-governance describe deploy/vibe-governance | grep -A2 'RollingUpdate'
```

期望：2 个 Pod `1/1 Running`；`maxUnavailable: 0`、`maxSurge: 1`（与
`deployment.yaml` 一致）。

### D4 readiness

```bash
kubectl -n vibe-governance port-forward svc/vibe-governance 8787:8787 &
for i in $(seq 1 120); do curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8787/healthz; sleep 1; done
```

期望：全部 `200`。任何一次 `503` / `502` 都记录时间点，对照 D9 的存储状态。

### D5 PDB 与排水

```bash
kubectl -n vibe-governance get pdb
kubectl get nodes
kubectl drain <node> --ignore-daemonsets --delete-emptydir-data --dry-run=server
```

期望 `ALLOWED DISRUPTIONS` 至少 `1`；真正 drain 时最多摘掉一个副本。
演练完 `kubectl uncordon <node>`。

### D6 NetworkPolicy

```bash
# 非白名单（应失败 / 超时）
kubectl run -n default probe --rm -it --image=curlimages/curl --restart=Never -- \
  curl -m 5 -sS http://vibe-governance.vibe-governance.svc:8787/healthz
# Ingress 控制器与监控（应可通）
```

CNI 不支持 NetworkPolicy 时，`get networkpolicy` 仍在但实际不生效 —— 本项标
`N/A (CNI)`，不要记成通过。

### D7 多实例登录连续性

```bash
kubectl -n vibe-governance get pods -l app=vibe-governance -o name
# 分别 port-forward 两个 Pod 的 8787，然后用同一账号交替请求
```

期望：两个实例都认同一枚 token；配额与审计链连续。任一 401 即失败，
先查 Secret 是否被分别创建（见 README §8）。

### D8 回滚

先记录当前 `ReplicaSet` 镜像，再：

```bash
kubectl -n vibe-governance rollout undo deploy/vibe-governance
kubectl -n vibe-governance rollout status deploy/vibe-governance --timeout=5m
kubectl -n vibe-governance get pods -l app=vibe-governance -o wide
```

期望：旧版本重新 Ready，`/healthz` 200。

### D9 故障注入

优先级从低到高选一种：

1. 临时把 ConfigMap 的 `VIBE_SRV_DB` 指到不可达端口（**改 ConfigMap 不触发重启**，
   需要 `rollout restart` 才生效，因此更推荐第 2 种）；
2. 在 PG 侧 `pg_terminate_backend` 或临时停库（需 DBA 同意）；
3. 用 NetworkPolicy 临时阻断 Pod → PG 出站。

判定期望：

- `readiness` 变 `503`，Service 摘流；
- **liveness（TCP）仍正常**，容器不被反复重启；
- 恢复后 `readiness` 自动回 `200`，无需人工 `rollout restart`。

### D10 清理重建

```bash
kubectl delete -f infra/k8s/
kubectl apply -f infra/k8s/
kubectl -n vibe-governance rollout status deploy/vibe-governance
```

期望：命名空间内资源可干净重建；PG 中的数据不受影响（清理的是工作负载，不是数据库）。

## 3. 失败判定与处理

| 现象 | 判定 | 处理 |
|---|---|---|
| D1 报字段错误 | 清单与集群 API 版本不兼容 | 记录 `kubectl version`，按报错字段调整清单，不要 `--validate=false` |
| D3 卡住 / READY 0/1 | 启动门槛未满足 | 查 Pod 日志的「配置错误」；优先核对 Secret 与 `VIBE_SRV_MULTI_INSTANCE` |
| D4 持续 503 | 存储不可用 | 先查 PG 与 `VIBE_SRV_DB`；不要改 liveness |
| D5 `ALLOWED DISRUPTIONS=0` | PDB 与副本数矛盾 | 核对 `pdb.yaml` 的 `minAvailable: 1` 与 `replicas: 2` |
| D6 白名单流量也被拒 | NetworkPolicy 选择器写错 | 核对 Pod 标签与 `namespaceSelector` |
| D7 出现 401 | 各实例 JWT 密钥不一致 | 统一 Secret，重建所有 Pod |
| D9 出现重启风暴 | liveness 被接到 `/healthz` | 这是清单回归，立即恢复「liveness 只探 TCP」 |

## 4. 记录模板

把下面这段填完贴进发布单（或 `docs/M35-ACCEPTANCE.md` 的验收记录）：

```text
集群：<name / context>     版本：<image tag>     时间：<ISO8601>
D1 □  D2 □  D3 □  D4 □  D5 □  D6 □  D7 □  D8 □  D9 □  D10 □
失败项与证据：<链接 / 截图 / 日志片段>
回滚结论：<已回滚 / 无需回滚>
```

未执行的项必须写「未执行」，**不允许留空或默认勾选**。
