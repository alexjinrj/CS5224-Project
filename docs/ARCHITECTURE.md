# 架构与文件对应

> **English summary.** This document maps the code to the data flow. Uploads are stored first, then
> per-tenant head-of-line jobs go to SQS. A separate Worker validates and converts units, then commits
> observations, incremental peer statistics and job completion in one transaction. Reports are light
> projections over a consistent snapshot. It explains the delivery-generation and lease rules, which file
> owns which responsibility, and how the PostgreSQL/S3 runtime differs from local SQLite. Overview in English:
> [README](../README.md#architecture). The full original text follows in Chinese.

本地启动方法见 [README](../README.md#run-locally)。这里描述代码实现，不代表线上部署状态。

## 本地数据流

```text
前端上传 → POST /imports → SQLite upload_job（原文 + SQS outbox）→ 202
                           ↓ API / Worker 仅派发每租户队首，不在 API 计算
                        AWS SQS（任务 ID、租户 ID、投递代次）
                           ↓ 独立 spip-worker
                    import_pipeline.process_import
                           ↓
             校验 / 换算，保留本批 DataFrame
                           ↓
             查询受影响旧观测及相关计量组，构造差量
                           ↓ 同一事务
              observation + cohort_value + cohort_stats
              data_import + upload_job（SUCCEEDED）
                           ↓
前端轮询 GET /imports → 刷新目录、自动选择上传物业
GET /analysis → 目标观测 + 对应统计 → contract 轻量投影
```

无单独的 Run analysis 操作。页面等待时保留旧结果，首次统计未准备好时返回 202 并自动轮询。
两份 comparison 报告必须具有相同租户级 `data_revision` 和 `statistics_version`，不会把新旧统计混在一起。

`cohort_store.py` 维护 `(owner, cohort, value, member)` B-tree：每组保存 count / sum、
中间记录及其位置，批量增删后从该位置移动，更新邻近值。查询目标时虚拟扣除自己的计量组，
可精确计算 peer 中位数；排名按对应分组索引查询，保持并列值规则。
公共索引由 Worker 首次构建并持久化；私有修改只复制受影响的组，按租户隔离。
配置或公共种子指纹变化后，Worker 重建统计；API 不执行重建或完整分析。

上传原文先持久化再派发，发送失败可重试。SQL 是任务状态与重试次数的依据：

- 每个租户只有最早的未完成任务能进 SQS；不同租户可以同时派发。
- 派发先在 SQL 保留投递代次和 300 秒期限，再执行网络发送；多个派发器不会同时抢到同一代次。
  期限内没有领取的任务可重新派发，旧代次即使晚到也不能领取新任务。
- 实际领取才增加处理次数；SQL 租约为 900 秒，Worker 每 30 秒续租并延长 SQS 可见性。
  过期租约由 API / Worker 的 outbox 扫描恢复；瞬时错误/崩溃最多处理五次后显示 FAILED，放行下一项；校验错误直接失败。
- 遗留乱序消息先在 SQL 退回待派发，再 ACK，不以反复接收消息的方式等待前序。
  活跃任务的重复消息也可 ACK；即便所有消息消失，SQL 租约与派发期限仍可恢复工作。
- 配置 `SPIP_IMPORT_DLQ_URL` 后，Worker 每分钟对账至多十条 DLQ 消息；先提交 SQL 恢复再删消息。
  已完成任务可清理重复消息；活跃、未知、格式错误的 DLQ 记录保留，不将“等前序”记为处理失败。

观测、统计及完成状态原子提交，重试不重复增量。源队列的 SQS 接收次数仅管理消息投递，
不能代替 SQL 中的实际处理次数。[SQS 的 maxReceiveCount 含义](https://docs.aws.amazon.com/AWSSimpleQueueService/latest/SQSDeveloperGuide/sqs-dead-letter-queues.html)
Worker 处理与 API 是独立进程；API 内的派发器仅执行 SQS I/O，不承担清洗或分析。
SQLite 使用 WAL 允许读旧快照，仍存在单写者限制；并非云端并发写入能力的验证。

## 先读哪些文件

| 职责 | 文件 | 要看什么 |
|---|---|---|
| 页面与交互 | `frontend/src/App.jsx` | 建筑/年份选择、分析请求、页面切换 |
| 浏览器请求 | `frontend/src/api.js`、`auth*.js`、`AuthGate.jsx` | API 地址、错误处理、demo 与 Cognito 登录 |
| 上传界面 | `frontend/src/components/CsvUpload.jsx`、`csvColumnMapper.js`、`csvUploadHandler.js` | 列映射、异步上传；App 负责进度和自动刷新 |
| HTTP 入口 | `src/spip/api.py` | 参数、身份依赖、状态码、调用分析和任务模块 |
| 身份与租户 | `src/spip/auth.py` | access token 校验和服务端租户归属查询 |
| 数据读取 | `src/spip/datastore.py` | 选择 SQLite / PostgreSQL 数据源；CSV 用于只读样本 |
| 共用存储 / 本地 SQL | `src/spip/local_store.py` | 观测事务、受影响行查询、SQL 目录和统计报告投影 |
| PostgreSQL | `src/spip/postgres_store.py` | RLS 上下文、一致快照、锁与租约、S3 版本读取、运维发布 |
| 增量统计 | `src/spip/cohort_store.py` | 公共同类索引、租户按组复制、精确中位游标、目标排除 |
| 自动处理 | `src/spip/import_pipeline.py`、`import_worker.py` | 上传 outbox、租约、幂等、SQS 消费、重试和提交 |
| 输入输出适配 | `src/spip/contract.py` | 团队格式与引擎格式转换、API 响应组装 |
| 分析调度 | `src/spip/gap_analysis.py` | 调用标准化、选同类、统计和差距判断 |
| 分析步骤 | `src/spip/harmonisation.py`、`peers.py`、`benchmark.py` | 统一单位、选择同类、计算排名和百分位 |
| 计量边界与证据 | `src/spip/boundaries.py`、`config/measurement_boundaries.yaml` | 区分 Combined 组件、边界待核实记录和汇总报告单位；保留来源及母项未知状态 |
| 领域模型与规则加载 | `src/spip/schemas.py`、`metrics.py` | 数据模型、指标定义和换算 |
| AWS 适配 | `src/spip/jobs.py` | S3 预签名上传、SQS sender |
| 数据库写入 | `src/spip/import_baseline.py` | 导入校验与单位换算、PostgreSQL 批量 upsert；数据源清洗由 `src/spip/prepare_data.py` 负责 |

`src/spip/` 是可安装的 Python 包，API 与 Worker 共用分析代码。
`__main__.py` 提供本地启动入口，`prepare_data.py` 和 `verify_contract.py` 提供数据准备与接口检查命令。
分析计算模块不负责部署或创建数据库资源。
`contract.py` 直接传递 DataFrame，CSV 文件入口只是兼容性读取包装。

## PostgreSQL / S3 实现

本地为 API + 独立 Worker + SQLite + AWS SQS。云端使用同一套导入/增量统计引擎，
由 `postgres_store.py` 适配 PostgreSQL；不能将 SQLite 文件用作多台 ECS 的共享数据库。

| 存储 | 实际内容 |
|---|---|
| S3 上传对象 | CSV 原文；任务固定 bucket/key、VersionId、长度和 SHA-256，Worker 按版本 GET 后校验 |
| `runtime.upload_job` | 上传元数据、JSON 编码的 S3 指针、outbox、租约、幂等键和结果摘要，不含 CSV 原文 |
| `runtime.data_import` | 完成导入的 S3 指针与摘要；本地同名表保存 CSV 原文 |
| `runtime.observation` | 分区父表；PUBLIC 行在 `baseline.observation`，私有行在 `tenant.observation` |
| `runtime.cohort_value` / `cohort_stats` | 相同公共/私有分区；有序成员及精确统计，不是全库 DataFrame 缓存 |
| `runtime.state` / `cohort_meta` | 租户 revision、公共种子/规则/算法指纹 |
| Worker 内存 | 本批 CSV / DataFrame、受影响旧行与计量组，提交后释放 |

上述表位于 **同一 `spip_tenant` database**，因此公共与私有数据可共享事务快照。
旧 `spip_public` 和 `app.*` 数据保留；新运行流程不再用两个连接拼出报告。
API / Worker 分别使用无所有权、无 BYPASSRLS 的 `spip_api` / `spip_worker`；
私有业务表、任务和统计强制 RLS，PUBLIC 观测/统计对应用只读。
跨租户派发通过只返回调度元数据的受限 SECURITY DEFINER 函数完成，不开放全库业务读取。

报告在 `REPEATABLE READ READ ONLY` 内读取观测、统计及版本。
写入以租户 advisory lock 串行化业务更新，任务领取/队列调度使用独立锁，避免长写阻塞上传入队；
不同租户可并行。领取与恢复使用 `FOR UPDATE SKIP LOCKED`，时间以数据库时钟为准。
写事务持续锁住任务行，检查租约 token 和版本，将观测、统计、revision 与 SUCCEEDED 原子提交。
云端租约 120 秒并续租，本地默认 900 秒；过期恢复、旧投递 fencing、DLQ 对账共用导入管线。

上传：取预签名 → 浏览器直传 S3 → API HEAD 指定版本并校验归属/长度 → SQL 任务 → 202。
前端取得可见的 `x-amz-version-id`，计算内容摘要；S3 后续覆盖同 key 不会改变已有任务输入。
API Gateway 只接收小型 JSON，不转发 CSV；应用限制 100 MiB（前后端同一数值），不能据此宣称无限大文件支持。
Worker 仍整份读入、在一个事务内写完；更大文件需改为流式读取、分块处理（见 [cloud/README.md](../cloud/README.md#大文件上传100-mib)），目前列为后续工作。

受影响统计组的查找（`PostgresStore._affected`）只用普通列：先按 `entity_id` 取上传行的旧版本，
在 Python 中算出受影响的组，再按 `entity_id` 取组的根记录、按 `parent_entity_id` 取下级记录（迁移 007 的部分索引），
最后用 `group_key` 精确过滤。RLS 下 PostgreSQL 不会使用 `COALESCE(NULLIF(parent_entity_id,''),entity_id)` 表达式索引，
旧写法因此每批都要读完租户整个分区。
统计游标在 Python 和 SQL 中都按 `(value, member)` 排序；迁移 008 把 `cohort_value.member` 设为 `COLLATE "C"`，
使 SQL 与 Python 一样按码点排序（RDS 默认的 en_US 会把 `E-2` 排在 `E1` 之后）。
本地 `spip-sandbox-imports` 与云端 `spip-sandbox-cloud-imports` 使用不同队列和 DLQ。

### 统计版本发布

PG Worker 启动与提交前校验配置/种子/算法指纹，版本不符会拒绝处理，**不自动删除或重建统计**。
`cloud/runtime/operations.py publish-runtime` 是独立运维入口：

1. 暂停新上传和派发，排空或安全回收任务，停止旧 Worker。
2. 运维任务取得全局发布锁；有 RUNNING 任务时拒绝发布。
3. 合并已审核种子与历史额外公共记录，保留私有数据；在同一事务重建统计并切换指纹。
4. 启动同版本 API / Worker 后恢复入口。构建时读者仍可读取旧的已提交快照。

这是停写发布方案，不是新旧算法混跑的滚动发布方案。普通不改变统计指纹的 API 修复可滚动更新。
Comparison 跨请求仍核对 `data_revision` 与 `statistics_version`，不一致时重新获取。

## 部署与数据库文件的归属

```text
cloud/infra/      声明 AWS 资源
cloud/scripts/    在电脑或 CI 中发起构建、部署、运维与验证
cloud/runtime/    云端容器启动、初始化、运维入口及辅助 Lambda
migrations/      定义应用数据库结构的 SQL
```

以迁移为例：`cloud/scripts/run_backend_task.py` 发起 ECS 任务，
容器中的 `cloud/runtime/operations.py` 执行 `migrations/*.sql`。
前者负责启动与检查，后者负责连接数据库执行；这些迁移定义 PostgreSQL 表结构；本地 SQLite 的建表集中在 `local_store.py`。

当前 `.github/workflows/checks.yml` 运行后端、CDK、Docker PostgreSQL 集成和前端检查，不部署；部署在本机用 `cloud/scripts/deploy_cloud.py` 执行。
