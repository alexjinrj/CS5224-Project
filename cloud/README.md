# AWS 部署与运维

> **English summary.** How the SPIP cloud deployment is built, deployed and operated. It covers the CDK stacks
> (CloudFront/S3, Cognito, API Gateway → VPC Link → ALB → Fargate API/Worker, SQS, RDS PostgreSQL), the cloud
> acceptance results from 2026-12-05 and the stress test and tuning from 2026-12-06. It also documents release
> steps for statistics changes, data retention and tenant erasure, and the local checks. Account-specific values
> are placeholders. An English digest of the acceptance and stress-test tables is in the
> [top-level README](../README.md#verification). The full original text follows in Chinese.

本项目沿用课程 Final Report 架构。2026-12-05 已迁移新数据管线并通过云端验收。
入口：`<CLOUDFRONT_URL>`（演示地址可应要求提供；使用现有 Cognito 账号登录）。
账号 `<AWS_ACCOUNT_ID>`，区域 `ap-southeast-1`，本机 profile `sandbox`。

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
| 旧 `BackendRuntimeStack` / `BackendReleaseStack` | 已停用、不再部署；AWS 中的旧 stack 尚未删除，相关代码已从仓库移除 |

RDS 新运行存储位于 `spip_tenant` 单库的 `runtime` / `baseline` / `tenant` schema。
API 使用 `spip_api`，Worker 使用 `spip_worker`，均无表所有权或 BYPASSRLS。
2026-12-05 已应用迁移 005 / 006，发布 12,769 条公共观测并保留五个历史私有租户；旧库/表和历史日志未删除。
迁移前快照 `spip-runtime-migration-20261205` 已完成。

应用上限 100 MiB；云端不经 Gateway 转发原文件，SQL 保存固定 VersionId / 大小 / SHA-256 的 S3 指针。
版本发布、锁、一致快照与 RLS 边界见 [架构文档](../docs/ARCHITECTURE.md)。

最终核对：API / Worker 各 desired=running=1、pending=0；旧服务均为 0，RDS available，
CloudFront Deployed / Enabled，主队列及 DLQ 为空，无业务告警；五个现行 stack 的 CDK diff 为零。
临时 Cognito 客户端已删除、membership 已禁用，正式 Gateway 仅接受原浏览器客户端 audience。
自动扩容上限 API 3 / Worker 4；双 Worker 实际并行已验证，空闲缩回一台的规则已生效。

### 发布记录（2026-12-06 第二次）

镜像 `372b47a`（`sha256:1b4396fe…`）：统计成员改按码点排序（迁移 008），导入 summary 只存 20 个 target 和总数，
以及小写 combined_metering、缓存上限、删除租户 revision、settle 行锁、严格的 `SPIP_AUTH_ENABLED`、移除旧 job 配置。
停写流程：单独部署 `BackendOperationsStack` → `migrate`（应用 `008_cohort_member_collation.sql`）→ `publish-runtime`
（用迁移任务运行，PublicImport 任务没有租户库凭证；12,769 条公共观测、8 个私有租户，statistics_version `6ec2a91d…`）
→ 全量部署 → 发布前端 `372b47a`。上传在约 15:51–16:01 UTC 不可用，读取不受影响。发布后 API / Worker 各 1 台运行新镜像、
日志无错误，队列与 DLQ 为空，health 200、未登录 401，前端 release 与资源核对通过。
运维任务只能执行 `operations.py` 的固定子命令，未在线上直接查询排序规则；迁移 008 与原排序规则无关。

### 发布记录（2026-12-06）

镜像 `c66da8c`（`sha256:6d9a90d3…`）：受影响统计组改用可走索引的查找，上传上限提高到 100 MiB。
停写流程：单独部署 `BackendOperationsStack` → `migrate`（应用 `007_parent_group_index.sql`）→ `publish-runtime`
（12,769 条公共观测、8 个私有租户，statistics_version `87e2119a…`）→ 全量部署 API / Worker → 发布前端 `c66da8c`。
上传在约 09:27–09:33 UTC 不可用，读取不受影响。发布后 API / Worker 各 1 台运行新镜像、无重启，队列与 DLQ 为空，
CloudFront health 200、未登录 401，前端 release 与资源核对通过。云端尚未用 100 MiB 文件实测。

镜像 `918eb96`（`sha256:1d5def04…`）修复边界依据校验与报告范围。因统计指纹变化按停写流程发布：
先单独部署 `BackendOperationsStack` → `publish-runtime`（12,769 条公共观测、7 个私有租户，
statistics_version `cbd05120…`）→ 全量部署 API / Worker。上传在约 07:13–07:17 UTC 不可用，读取不受影响。
发布后 API / Worker 各 1 台运行新镜像、无重启，队列与 DLQ 为空，CloudFront health 200、未登录 401。

## 本轮验收

- CloudFront 首页 / health 为 200，未登录业务请求为 401；真实 Cognito token 经 CloudFront 上传、读取报告成功。
- 两份用户样本自动处理，2025 EUI 为 145 / 260；幂等、异步错误、跨租户任务/对象/报告隔离通过。
- 使用实际 API / Worker task role 与数据库凭据验证 RLS、公共只读及 API 禁止写观测。
- 真实 DLQ 中的已完成任务重复消息已由 Worker 对账清理，任务不重新执行。
- 注入退出码 17 的中断任务：同租户后续任务等待、其他租户继续；租约到期恢复，S3 对象覆盖后仍处理原 VersionId。
- 5,000 条不同观测 / 979,084 字节：确认 0.31 秒，包含直传约 1.00 秒，处理全程约 10.5 秒。
- 报告读取 36 次、并发 6，无错误，p95 约 3.0 秒；两租户各 5,000 条同时处理成功，观察到 RUNNING 时间重叠。

以上是本次小规模真实云端测量，不包含真人浏览器登录交互验收，也不代表最大容量。

## 压力测试与调优（2026-12-06）

经 CloudFront → Gateway 全链路，使用 4 个临时 client_credentials 租户；测试后客户端已删除、
audience 已恢复、`STRESS_1..4` 已用 `erase-tenant` 删除并复核为 0。

| 场景 | 调优前（1×0.25 vCPU） | 调优后 |
|---|---|---|
| `/entities` 并发 20 | 约 2.4 次/秒，p95 10.7 秒 | 15.4 次/秒，p95 2.0 秒 |
| `/entities` 并发 80 | 159/640 失败（连接耗尽 500、换任务 502、超时） | 0 失败，14.9 次/秒，p95 8.2 秒 |
| `/analysis` 并发 80 | 50/640 失败 | 0 失败，13.8 次/秒，p95 12.4 秒 |
| 上传 1k / 10k / 33k 行（33k = 10 MiB） | 14 / 31 / 108 秒 | 6 / 15 / 52 秒 |
| 34k 行（超过 10 MiB） | S3 接受任意大小，确认时才拒绝 | 申请预签名时 413，预签名绑定 Content-Length |

主要原因与修复：每请求新建 TLS 数据库连接（改为每进程有界连接池，超时 503）；云端每次报告都全量重载
租户数据且报告缓存从不命中（按数据版本缓存 + 单飞加载，避免冷任务雪崩）；目录 >10 MB 被 Gateway 拒绝
（gzip + 版本缓存）；导入逐实体查询边界（批量查询，跳过无变化的元数据 UPDATE）；单任务 CPU 饱和时健康检查
被杀而扩容告警一直重置（API 0.5 vCPU / 1 GB，请求目标 150/分钟、CPU 50%，健康检查超时 10 秒 × 5 次）。
Worker 内存仅用约 5%，改为 1 vCPU / 2 GB。

已知限制：Worker 按队列积压扩容约需 90 秒，4 个租户同时上传 10k 行时实际仍由一台串行处理
（排队 1–54 秒，最后一个端到端 76 秒）；突发较多时可设 `worker_min_tasks: 2`（增加常驻费用）。
RDS db.t4g.micro 的 CPU 积分在测试期间降到 0（unlimited 模式会产生少量额外费用，不会降速）；
持续高负载建议 db.t4g.small。数据库连接上限预算：API 3×8 + Worker 4×4 = 40。
组织 SCP 拒绝读取 Service Quotas，未验证账户允许的最大 Fargate 扩容数量；已验证实际双 Worker 并行。

## 大文件上传（100 MiB）

上限由 10 MiB 提高到 100 MiB（API、预签名、前端同一数值）。公共数据集本身约 4.08 MiB。
提高前发现：同一 100 MiB 文件**重复上传**（全部是更新）在本地 PostgreSQL 约需 55 分钟，首次上传仅 140 秒。
原因是 RLS 下 PostgreSQL 不使用 `COALESCE(NULLIF(parent_entity_id,''),entity_id)` 表达式索引，
查找受影响统计组时每 500 个组就把租户整个分区读一遍（每批约 5 秒，660 批）；已有数据的租户在正常大小重复上传时也受影响。
现改为只按普通列查找（`entity_id` / `parent_entity_id`，迁移 `007_parent_group_index.sql`），
`cloud/runtime/tests/test_runtime.py` 以旧算法为参照核对结果一致，并以 Worker 角色检查查询计划用索引条件定位。

本地测量（2026-12-06，Docker PostgreSQL 18 + TLS，单 Worker 进程；不是云端数据）：

| 文件 | 修复前 | 修复后 | Worker 峰值内存 |
|---|---|---|---|
| 33k 行 / 9.9 MiB 首次 | 14 秒 | 9.7 秒 | 215 MiB |
| 330k 行 / 99.7 MiB 首次 | 140 秒 | 93 秒 | 1.18 GiB |
| 330k 行 / 99.7 MiB 重复上传（全部更新） | 约 55 分钟 | 217 秒 | 1.16 GiB |
| 本地 SQLite：首次 / 重复上传 | — | 43 / 35 秒 | 最高 1.6 GiB |

云端尚未用 100 MiB 实测。按此前 10 MiB 云端/本地耗时比（52 / 14 秒）粗估，首次约 6 分钟、重复上传约 13 分钟，
仍在租约续期范围内；Worker 2 GB 内存余量不大，db.t4g.micro 积分可能耗尽。前端列映射会增加标准列，
接近上限的文件映射后可能超过 100 MiB，此时浏览器直接提示拆分文件。

**后续工作：** 更大的文件需要流式读取、分块校验与写入（分阶段表 + 最后一次性切换），
避免整份文件和全部行同时在内存中，并让单个任务的事务不随文件线性变长。目前不做。

## 构建与部署

先检查 `aws sts get-caller-identity --profile sandbox`，然后执行本地检查。
`backend.sandbox.json` 是当前部署配置，包含不可变镜像 digest，不包含凭据。
账号 ID、前端地址、Cognito pool / client ID 不进 Git：配置中写作 `${SPIP_...}`，部署时从环境变量展开，
缺少任一变量即报错。首次使用先 `cp cloud/.env.example cloud/.env` 并填写，每个终端执行
`set -a; source cloud/.env; set +a`。`cdk.context.json` 与 `auth_roles.*.json`（含真实人员邮箱）只保留在本地。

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
导入记录、旧 `app.observation` / `app.ingestion_job` 副本及 membership；revision 计数不删除而是加 1，
避免同一租户 ID 复用后命中删除前的缓存；
随后永久删除 `tenants/<租户>/` 下全部对象版本和删除标记。有 RUNNING 任务时拒绝执行；
PUBLIC 不可删除，其他租户的数据与统计不受影响。5 分钟（预签名有效期）后再运行一次，确认结果全为 0。

不在范围内：Cognito 用户账号（如需删除用 `admin-delete-user`）、RDS 自动备份（保留 7 天后自然过期）、
手动快照 `spip-runtime-migration-20261205`（仍含删除前数据，须单独删除）以及 CloudWatch 日志中的租户 ID。
运维任务使用 `backend.sandbox.json` 中的镜像，须先用包含 `erase-tenant` 的源码重建镜像并部署。

## 文件职责与检查

| 位置 | 负责什么 |
|---|---|
| `infra/` | CDK 资源、权限、路由、监控与对应测试 |
| `scripts/` | 本机镜像构建、部署、启动运维任务与检查 |
| `runtime/` | 容器启动、数据库初始化/迁移、队列指标 Lambda |
| `tests/` | 运维工具离线测试 |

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
