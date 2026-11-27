# 治理服务端 K8s 高可用清单（M35-H3）

面向「多实例、内网、自带 TLS」的部署形态。清单只用原生 API（Deployment /
Service / Ingress / PDB / NetworkPolicy），**不引入 Helm、Operator、服务网格**，
与仓库「零第三方依赖」的约束一致。

> 单机「拷目录 + 环境变量」形态仍是默认推荐（见 [DEPLOY.md](../../docs/DEPLOY.md)）。
> 本目录只在需要多实例共享状态时使用。

## 1. 前置条件（三条硬门槛，缺一即拒绝启动）

| 门槛 | 由谁提供 | 清单里的位置 |
|---|---|---|
| 共享 Postgres | 公司现有实例（本目录不含 PG） | `Secret` 的 `VIBE_SRV_DB` |
| 统一 `JWT_SECRET`（≥32 字符） | 运维生成并写入 Secret | `Secret` 的 `VIBE_SRV_JWT_SECRET` |
| TLS 由反代终止 | Ingress + 真实证书 | `ingress.yaml` 的 `tls` 段 |

`ConfigMap` 里已置 `VIBE_SRV_MULTI_INSTANCE=1`：以上任一项缺失，Pod 会**启动失败**
并在日志里给出修复动作，不会静默退化成「两个单机各跑各的」。

另外需要：

- 一个可用的容器镜像（内置 Python 与 `vibe_server`），替换 `deployment.yaml` 的
  `image`；镜像需允许以 UID `10001` 运行。
- 集群已有 Ingress 控制器（清单按 `ingressClassName: nginx` 编写，换控制器时改这一行）。
- 若集群启用了 NetworkPolicy，监控命名空间需带 `kubernetes.io/metadata.name: monitoring`。

## 2. 文件清单

| 文件 | 作用 |
|---|---|
| `namespace.yaml` | 命名空间 `vibe-governance` |
| `configmap.yaml` | 非敏感环境变量（监听、TLS 前置声明、多实例开关） |
| `deployment.yaml` | 2 副本、滚动更新 `maxUnavailable: 0`、探针与资源限制 |
| `service.yaml` | ClusterIP `8787` |
| `ingress.yaml` | TLS 终止 + 域名路由 |
| `pdb.yaml` | 排水/升级时至少留 1 个可用副本 |
| `networkpolicy.yaml` | 只放行 Ingress 控制器与监控入站；出站不写死 |
| `examples/secret.example.yaml` | Secret 模板（不参与 apply，不要提交真实值） |

## 3. 部署步骤

```bash
# 1) 生成并创建 Secret（值不要进仓库、不要进 shell 历史时用文件方式）
kubectl -n vibe-governance create namespace vibe-governance --dry-run=client -o yaml | kubectl apply -f -
kubectl -n vibe-governance create secret generic vibe-governance-secrets \
  --from-literal=VIBE_SRV_JWT_SECRET="$(python -c 'import secrets;print(secrets.token_urlsafe(48))')" \
  --from-literal=VIBE_SRV_DB='postgres://vibe:<password>@pg.internal:5432/vibe?sslmode=require'

# 2) 应用清单（apply 不递归子目录，examples/ 不会被应用）
kubectl apply -f infra/k8s/

# 3) 替换镜像地址（示例；首次 apply 后再替换会触发一次滚动）
kubectl -n vibe-governance set image deployment/vibe-governance \
  governance=registry.corp.example/vibe/governance:0.1.0

# 4) 等待滚动完成
kubectl -n vibe-governance rollout status deployment/vibe-governance
```

## 4. 验证

静态与运行时的完整逐项清单见 **[DRILL.md](DRILL.md)**（含命令、期望、证据表与
失败判定）。最小冒烟如下：

```bash
kubectl -n vibe-governance get pods -o wide          # 两个副本都 Running、READY 1/1
kubectl -n vibe-governance port-forward svc/vibe-governance 8787:8787
curl -i http://127.0.0.1:8787/healthz                # 200
curl -s http://127.0.0.1:8787/api/v1/version         # 版本号
```

多实例正确性（不必进集群也能验）：同一账号依次打到不同 Pod，登录态与配额都应连续；
若第二台 401，说明 Secret 里的 `VIBE_SRV_JWT_SECRET` 没统一。

## 5. 探针取舍（刻意为之）

- **liveness 只探 TCP**：`/healthz` 在存储不可用时返回 503；若把它接到 liveness，
  存储一抖就会触发「全部实例重启 → 抖动放大」。存储健康交给 readiness 摘流。
- **readiness 探 `/healthz`**：存储不可用的实例从 Service 摘掉，剩余实例继续服务。
- `startup` 未单独配置：Python 启动很快，`initialDelaySeconds` 已覆盖冷启动。

## 6. 回滚与扩缩容

```bash
# 回滚到上一版
kubectl -n vibe-governance rollout undo deployment/vibe-governance
# 临时扩容（仍需 PG 承载共享状态）
kubectl -n vibe-governance scale deployment/vibe-governance --replicas=3
```

单实例退回：`kubectl -n vibe-governance scale --replicas=1`，并把 ConfigMap 的
`VIBE_SRV_MULTI_INSTANCE` 改为 `"0"`。

## 7. 明确没做的（边界）

- **不含 PG 本身**：不在集群里跑有状态数据库；备份/高可用由公司 PG 承担。
- **不含镜像构建**：仓库里没有 Dockerfile，镜像由内网流水线产出。
- **不做 HPA / 自动扩缩**：配额与限流是共享状态，扩容需要先评估 PG 连接数。
- **不做服务网格 / mTLS**：内网边界由 Ingress 与 NetworkPolicy 负责。
- **不落 `docker-compose.yml`**：单机形态仍按 DEPLOY.md 的「拷目录 + 环境变量」。
- **不代跑集群实测**：仓库只保证清单完整、可 `apply`；是否通过以
  [DRILL.md](DRILL.md) 在测试集群的回填证据为准。

## 8. 故障排查

| 症状 | 多半是 |
|---|---|
| Pod `CrashLoopBackOff`，日志「配置错误」 | Secret 缺失、`JWT_SECRET` 短于 32 字符、`DB` 不是 `postgres://` |
| 所有实例 401 | 各实例 `JWT_SECRET` 不一致（Secret 被分别创建） |
| `/healthz` 503 但 TCP 探针正常 | PG 不可达；readiness 已摘流，先查 PG 与 `VIBE_SRV_DB` |
| Ingress 502 | Service selector 与 Pod 标签不一致，或 NetworkPolicy 没放行控制器命名空间 |
| 滚动更新卡在 `maxUnavailable: 0` | 新 Pod readiness 一直失败，按上一条查 `/healthz` |
