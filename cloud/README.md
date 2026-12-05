# AWS 部署与运维

本项目沿用课程 Final Report 架构。2026-12-05 已迁移新数据管线并通过云端验收。
入口：<https://d10rc41o4pb0h.cloudfront.net>（使用现有 Cognito 账号登录）。
账号 `825990809862`，区域 `ap-southeast-1`，本机 profile `sandbox`。

## 架构与资源

```text
CloudFront / S3 前端 → API Gateway JWT → VPC Link → 内部 ALB → Fargate API
浏览器 → 预签名 PUT → S3 CSV 固定版本 → API 确认 → SQL outbox → SQS → Fargate Worker
API / Worker → 私有 RDS PostgreSQL
```

| 资源 | 用途 |
|---|---|
| `InfraStack` / `AuthStack` | 静态站点、CloudFront API 转发、Cognito 登录 |
| `BackendDataStack` | 网络、RDS `spip-backend-data`、加密 S3、数据库凭据、ECS cluster |
| `BackendRuntimeV2Stack` | 新 API / Worker、ALB、Gateway、独立 IAM、扩缩容、告警与仪表盘 |
| `BackendOperationsStack` | 一次性迁移、公共统计发布、membership 运维任务 |
| `SpipCloudImportQueueStack` | 云端 `spip-sandbox-cloud-imports` 与 DLQ |
| `SpipImportQueueStack` | 本地 SQLite 专用 `spip-sandbox-imports` 与 DLQ，不能与云端混用 |
| 旧 `BackendRuntimeStack` / release 流程 | 保留历史记录，保持禁用；不恢复旧 worker.py 或旧队列 |

RDS 新运行存储位于 `spip_tenant` 单库的 `runtime` / `baseline` / `tenant` schema。
API 使用 `spip_api`，Worker 使用 `spip_worker`，均无表所有权或 BYPASSRLS。
2026-12-05 已应用迁移 005 / 006，发布 12,769 条公共观测并保留五个历史私有租户；旧库/表和历史日志未删除。
迁移前快照 `spip-runtime-migration-20261205` 已完成。

应用上限 10 MiB；云端不经 Gateway 转发原文件，SQL 保存固定 VersionId / 大小 / SHA-256 的 S3 指针。
版本发布、锁、一致快照与 RLS 边界见 [架构文档](../docs/ARCHITECTURE.md)。

最终核对：API / Worker 各 desired=running=1、pending=0；旧服务均为 0，RDS available，
CloudFront Deployed / Enabled，主队列及 DLQ 为空，无业务告警；五个现行 stack 的 CDK diff 为零。
临时 Cognito 客户端已删除、membership 已禁用，正式 Gateway 仅接受原浏览器客户端 audience。
自动扩容上限 API 3 / Worker 4；双 Worker 实际并行已验证，空闲缩回一台的规则已生效。

## 本轮验收

- CloudFront 首页 / health 为 200，未登录业务请求为 401；真实 Cognito token 经 CloudFront 上传、读取报告成功。
- 两份用户样本自动处理，2025 EUI 为 145 / 260；幂等、异步错误、跨租户任务/对象/报告隔离通过。
- 使用实际 API / Worker task role 与数据库凭据验证 RLS、公共只读及 API 禁止写观测。
- 真实 DLQ 中的已完成任务重复消息已由 Worker 对账清理，任务不重新执行。
- 注入退出码 17 的中断任务：同租户后续任务等待、其他租户继续；租约到期恢复，S3 对象覆盖后仍处理原 VersionId。
- 5,000 条不同观测 / 979,084 字节：确认 0.31 秒，包含直传约 1.00 秒，处理全程约 10.5 秒。
- 报告读取 36 次、并发 6，无错误，p95 约 3.0 秒；两租户各 5,000 条同时处理成功，观察到 RUNNING 时间重叠。

以上是本次小规模真实云端测量，不包含真人浏览器登录交互验收，也不代表最大容量。
组织 SCP 拒绝读取 Service Quotas，未验证账户允许的最大 Fargate 扩容数量；已验证实际双 Worker 并行。

## 构建与部署

先检查 `aws sts get-caller-identity --profile sandbox`，然后执行本地检查。
`backend.sandbox.json` 是当前部署配置，包含不可变镜像 digest，不包含凭据。

```bash
# 当前未提交源码构建；只打包显式允许的应用文件，不包含本地配置/密钥
uv run python cloud/scripts/build_backend_image.py --help
# 审核合成、权限与资源差异；不直接执行旧工作流
uv run python cloud/scripts/deploy_cloud.py diff --profile sandbox
uv run python cloud/scripts/deploy_cloud.py deploy --profile sandbox
```

部署工具合成全部 stack 并运行 cdk-nag，保留 localhost 登录回调，使用独立 V2 runtime，
并显式传递 API / Worker 镜像参数，避免 CloudFormation 保留旧参数而未更新镜像。
不要对旧漂移的 runtime 执行全量恢复，也不要仅改镜像默认值就认为镜像已更新。
GitHub 的旧部署工作流仍放在 `cloud/workflows/`，未自动启用。

云端队列单独部署，不影响本地队列：

```bash
cd cloud/infra
AWS_PROFILE=sandbox npx cdk synth --app 'uv run --locked python import_queue.py' -c import_scope=cloud --strict
AWS_PROFILE=sandbox npx cdk diff SpipCloudImportQueueStack --app cdk.out
AWS_PROFILE=sandbox npx cdk deploy SpipCloudImportQueueStack --app cdk.out --strict
```

前端使用 Cognito 与相对路径 `/api` 构建；发布静态文件不使用 `--delete`，保留旧 hashed assets，
为 index.html 设置 no-cache，上传后执行 CloudFront invalidation。

### 数据库或统计规则更新

已应用迁移不可修改；新增 SQL 文件并以独立运维任务执行。
统计种子/算法指纹变化时：暂停上传/派发 → 排空任务并停止旧 Worker → 运维 `publish-runtime` → 启动匹配版本 → 恢复入口。
有 RUNNING 任务时发布拒绝执行。统计与新版本在同事务提交，云端 Worker 不自动重建。
普通不改变统计指纹的接口修复可滚动更新。

运维入口是 `cloud/runtime/operations.py`，本机通过 `cloud/scripts/run_backend_task.py` 启动一次性 ECS task。
租户 membership 必须由运维绑定；Cognito 组不是可信租户归属。

### 数据保留与租户删除

租户桶 `tenants/` 前缀的原始 CSV 在 `upload_retention_days`（默认 30 天，最少 7 天）后过期，
旧版本 1 天后永久删除，未完成的分片上传 1 天后清理。导入完成后清洗数据保存在 SQL，
因此过期不影响报告；`data_import` 中的 S3 指针此后仅作历史记录。

删除单个租户（默认预览，只输出计数，不输出数据内容）：

```bash
uv run python cloud/scripts/erase_tenant.py --tenant <租户ID>
uv run python cloud/scripts/erase_tenant.py --tenant <租户ID> --confirm-tenant <租户ID>
```

`TenantErasure` 运维任务以 `spip_tenant_migrator` 在一个事务内删除：runtime 观测 / 统计 / 任务 /
导入记录 / revision、旧 `app.observation` / `app.ingestion_job` 副本及 membership；
随后永久删除 `tenants/<租户>/` 下全部对象版本和删除标记。有 RUNNING 任务时拒绝执行；
PUBLIC 不可删除，其他租户的数据与统计不受影响。5 分钟（预签名有效期）后再运行一次，确认结果全为 0。

不在范围内：Cognito 用户账号（如需删除用 `admin-delete-user`）、RDS 自动备份（保留 7 天后自然过期）、
手动快照 `spip-runtime-migration-20261205`（仍含删除前数据，须单独删除）以及 CloudWatch 日志中的租户 ID。
运维任务使用 `backend.sandbox.json` 中的镜像，须先用包含 `erase-tenant` 的源码重建镜像并部署。

## 文件职责与检查

| 位置 | 负责什么 |
|---|---|
| `infra/` | CDK 资源、权限、路由、监控与对应测试 |
| `scripts/` | 本机/CI 镜像构建、部署、启动运维任务与检查 |
| `runtime/` | 容器启动、数据库初始化/迁移、队列指标 Lambda |
| `tests/` | 运维工具离线测试 |
| `workflows/` | 历史发布工作流，仅供参考 |

```bash
uv run pytest -q
uv run --locked --project cloud/infra pytest -q cloud/infra/tests
bash cloud/scripts/test_backend_postgres.sh
npm run lint --prefix frontend
npm test --prefix frontend
npm run build --prefix frontend
```

本地数据库集成测试使用临时 Docker PostgreSQL 并清理容器，不连接 RDS。
实际验收证据保存在忽略 Git 的 `output/cloud-sync-20261205/`；结果与已知限制见 [测试指南](../tests/README.md)。

## 运行与费用

本轮用户已明确授权开启并保留云端服务。验收结束后保留一台 API 和一台 Worker，
队列积压/CPU 可分别扩至配置上限；RDS、ALB 和常驻任务会持续计费。
没有启用 NAT Gateway；不要把 VPC 本身当作必须租用的服务器。
需要再次停机时应明确缩容、关闭扩缩容/入口并处理 RDS，而不能只退出本地终端。
