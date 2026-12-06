# SPIP

建筑 ESG 数据分析工具：统一指标与单位、选择同类建筑、计算基准并标出表现或披露缺口。

当前同时支持本地 SQLite 与云端 PostgreSQL。云端沿用课程 Final Report 的
CloudFront / API Gateway / ECS Fargate / SQS / RDS 架构。
云端入口：<https://d10rc41o4pb0h.cloudfront.net>（Cognito 登录）。
部署操作与实际验收状态见 [cloud/README.md](cloud/README.md)。

## 当前架构

更新于 **2026-12-05**。用户只需上传一次，然后去 Dashboard 查看；没有单独的 Run analysis 操作。

```text
上传 CSV（可选列映射）
  → POST /imports：保存原文和待派发任务，立即返回 202
  → API / Worker 的可靠派发器仅将各租户队首发到 AWS SQS
  → 独立 spip-worker：校验、单位换算、更新 observation 和分组统计
  → 同一 SQL 事务发布数据、统计及任务完成状态
  → Dashboard / Comparison 自动刷新；处理中保留旧结果并显示“更新中”

查看结果
  → GET /entities：SQL 目录查询
  → GET /analysis/{entity_id}：读取该物业及父项证据、对应同类组统计
  → 轻量组装指标、benchmark 和 gap；不再读取全库或运行全量分析
```

Worker 保留本批清洗数据，仅查询被替换的旧记录与相关计量组。均值维护 count / sum；
精确中位数维护有序索引中的中间位置，增删时移动游标；排名保留原来的严格比较和并列规则。
本地公共统计在 Worker 首次运行时构建并持久化；租户仅复制被私有数据改变的同类组，其他组复用公共索引。
缺失、Combined、边界不兼容的记录不贡献统计；同一计量组不重复计数，peer 统计排除目标自身。

数据库为 `data/local/spip.sqlite3`：

| 表 | 用途 |
|---|---|
| `observation` | 标准化观测及原值、来源、计量边界 |
| `upload_job` | 上传原文、SQS outbox、幂等键、状态、租约、处理摘要；完成后原文移至 data_import |
| `data_import` | 已导入的 CSV 原文与摘要 |
| `cohort_value`、`cohort_stats` | 同类组有序成员、计数、总和、中位游标及邻近值 |
| `state`、`cohort_meta` | 数据版本、公共种子及统计配置指纹 |
| `analysis_job` | 仅保留历史报告读取，不再创建手动分析任务 |

观测和统计一起提交，失败不产生部分更新；重复 SQS 投递不会重复入库。
同租户上传按服务端接收顺序应用，避免队列乱序使旧文件覆盖新修正。
等待前序不消耗处理重试；未领取投递和过期租约可自动恢复，DLQ 先与 SQL 对账再清理。
当前数据版本用于一致性读取，不支持重建历史观测快照。

### 云端：沿用 Final Report 架构

```text
浏览器 → CloudFront → S3 前端
                  → API Gateway JWT → VPC Link → 内部 ALB → Fargate API
浏览器 → 预签名 PUT → S3 原始 CSV（固定 VersionId）
       → POST /imports/s3 → SQL outbox → 专用 SQS → Fargate Worker
API / Worker → 私有 RDS：spip_tenant，一个 database 内的 baseline / tenant / runtime schema
```

Cognito 登录后，API 根据数据库 membership 确定租户。API 与 Worker 分别使用 IAM task role
和数据库账号 `spip_api` / `spip_worker`，均无表所有权或 BYPASSRLS；私有观测、统计和任务强制 RLS。
Worker 是可信后台，能够设置不同租户上下文；RLS 不防御它主动冒用其他租户。
旧 `spip_public` 数据库及旧表保留，新运行流程不跨库拼接报告。

报告使用 PostgreSQL 一致快照；观测、增量统计及任务完成状态同事务提交。
同租户写入串行，不同租户可并行；任务行锁、数据库时钟租约和 token 防止过期 Worker 提交。
公共基准与统计由独立运维任务一次事务发布，Worker 只验证版本，不会自动重建云端统计。
更新统计算法或种子须按 [版本发布步骤](cloud/README.md) 停写切换。

本地仍使用 multipart + SQLite。云端浏览器自动完成 S3 直传和任务提交，用户只点一次上传。
本地与云端分别使用独立队列，不能共用；文件仍限制为 10 MiB。

## 开发进度

| 状态 | 内容 |
|---|---|
| 已完成 | 整理目录职责、归档旧文档；Python 使用 uv 和 `src/spip` 包结构 |
| 已完成 | Dashboard 移除重复指标卡与 benchmarking 区块，保留 Overview / Gap Analysis，折叠缺失数据 |
| 已完成 | 分析引擎直接接收 DataFrame，移除计算边界的临时 CSV 中转 |
| 已完成 | 一次上传自动排队处理；支持新 property、多年份、幂等与重复更新，文件内容错误通过异步状态报告 |
| 已完成 | Combined / 汇总边界复核；原值、来源和母项未知状态贯穿清洗、SQL 与页面，防止混入错误 benchmark |
| 已完成 | 独立 SQS Worker；观测与精确增量统计原子提交，页面保留旧结果并自动刷新 |
| 已完成 | 队首派发、投递代次、过期租约恢复和 DLQ 对账，避免等待任务耗尽 SQS 接收次数后永久排队 |
| 待验证 | 使用实际业务 CSV 进行用户试用，继续核对数据口径、单位和同类选择结果 |
| 已实现 | PostgreSQL 单库事务、独立角色/RLS、版本固定的 S3 直传、专用云端队列及 ECS 接线 |

当前离线验证（2026-12-06）：后端 **220 项**、前端 **32 项**、CDK **49 项**测试通过；前端 lint / build、
真实本地 PostgreSQL 的迁移与运行时集成测试通过。云端验收与延迟记录见 [测试指南](tests/README.md)。
2026-12-05 已在 RDS 应用迁移 005 / 006，并发布 12,769 条公共观测（含保留的历史 demo 观测）；
旧数据库、私有数据和历史日志保留。新版服务已部署；真实云端上传、隔离、崩溃恢复和双 Worker 验收通过，详见 [云端记录](cloud/README.md)。

数据口径复核见 [DATA.md](docs/DATA.md#combined-与计量边界)，逐条问题见
[`measurement_boundary_audit.csv`](data/cleaned/measurement_boundary_audit.csv)。
Mandarin Oriental 的母项在公开源表中未标明，当前明确保留为未知；Marina Square 的现有数值保留但暂停参与 benchmark。

## 本地运行

需要 uv、Node.js 22.12+、有效 AWS 凭据和一个专用的 **Standard SQS 队列**。
Python 固定为 3.12，由 uv 管理。两个 Python 终端使用相同的队列和 SQLite 路径：

```bash
export AWS_PROFILE=sandbox
export AWS_REGION=ap-southeast-1
export SPIP_IMPORT_QUEUE_URL='你的专用 SQS 队列 URL'
export SPIP_IMPORT_DLQ_URL='对应的失败队列 URL'
export SPIP_LOCAL_DATABASE=data/local/spip.sqlite3
```

这台电脑已生成忽略 Git 的 `.env.sqs`，API 和 Worker 两个终端在仓库根目录各执行一次
`source .env.sqs` 即可加载真实队列、AWS profile 和同一个 SQLite 路径；配置中没有密钥。

API 终端：

```bash
uv sync --locked
uv run spip --reload
```

Worker 终端（先设置上面相同的变量）：

```bash
uv run spip-worker
```

Worker 启动时准备公共统计，然后从 AWS SQS 长轮询任务。不启动 Worker 时，上传会保留在队列中，
页面显示更新中，已有结果仍可查看。未配置队列时上传明确返回 503，**不会退回 API 进程内执行**。
本地 API 与 Worker 必须访问同一个 SQLite 文件；不能把这个文件当作 ECS 跨主机数据库。
更新代码后重启 API 和全部 Worker，避免新旧版本混跑。配置 DLQ 后 Worker 会自动对账；
也可执行 `uv run spip-worker --reconcile-dlq` 仅对账一批后退出。未配置 DLQ 时，SQL 超时恢复仍可重新派发失联任务。

前端终端：

```bash
cd frontend
cp .env.example .env.local
npm ci
npm run dev
```

打开 <http://localhost:5173>；API 文档在 <http://localhost:8000/docs>。
首次启动会将公共 CSV 装入 `data/local/spip.sqlite3`，之后读写 SQLite；前端 demo 模式跳过登录。
若终端仍有旧的 `SPIP_*` 云端环境变量，请先清除数据库、JWT、S3 和队列配置。

在 **Upload Data** 页面：

1. 选择 CSV，必要时点 **Map CSV columns**，再点 **Upload data**。
2. 页面立即返回 Dashboard，并显示更新中；可继续浏览，不用手动启动分析。
3. Worker 完成后自动刷新 property / 年份并选中本次上传的物业；失败会显示可检查的文件错误。
4. 依次上传 [`tower_a.csv`](tests/user/data/tower_a.csv)、[`tower_b.csv`](tests/user/data/tower_b.csv)，
   再在 Comparison 选择 A/B、2025 年；EUI 应为 **145 / 260 kWh/m²/yr**。

本地默认私有租户为 `LOCAL`；文件中的 `tenant_id` 不决定归属。数据与任务重启后保留。
上传仍限制为 10 MiB；队列只传 ID，文件内容不放进 SQS 消息。
本地 SQLite 使用 WAL，读页面不等待排队任务；写事务仍受 SQLite 单写者限制。

## 目录与阅读顺序

| 位置 | 主要职责 |
|---|---|
| `frontend/` | React 页面、浏览器登录与请求 |
| `src/spip/` | Python 应用：HTTP 入口、分析计算、数据访问和任务处理 |
| `config/` | 指标定义、单位换算与同类选择规则 |
| `data/` | 原始数据、公共基准与本地数据库 |
| `migrations/` | PostgreSQL 表、索引与行级隔离规则的版本记录 |
| `tests/` | `functional/` 功能测试与固定输入；`user/` 用户试用数据、压力测试及历史记录 |
| `pyproject.toml`、`uv.lock` | Python 依赖、命令入口与可复现版本 |
| `cloud/` | AWS 资源声明、镜像构建、部署、运维及相应测试 |

日常只需按需阅读这三份文档：

1. [架构与文件对应](docs/ARCHITECTURE.md)：先看哪些文件、请求如何流转。
2. [API 与输入输出](docs/API.md)：改接口或分析逻辑时查阅。
3. [数据与规则](docs/DATA.md)：改数据、指标或同类规则时查阅。

旧设计、交接记录和课程报告保存在 [`docs/archive/`](docs/archive/README.md)，不作为当前使用说明。
此前生成的 `output/repo-guide/` 是重构前的导览快照；当前目录以本 README 为准。

## 检查

```bash
uv run pytest -q
uv run python tests/functional/smoke.py
cd frontend
npm run lint
npm test
npm run build
```

后端测试包含 `cloud/tests/` 的离线工具测试，不需要 AWS 凭据。
两类测试的职责、试用步骤和压力测试命令统一放在 [tests/README.md](tests/README.md)。
后端启动后，用 `uv run spip-check-api --allow-auth-off` 检查实际接口。
需要重建公共 CSV 时，用 `uv run spip-prepare-data`；平时直接读取已保存的基准即可。
修改云端模块时，额外检查项见 [cloud/README.md](cloud/README.md)。
