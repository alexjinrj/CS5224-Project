# 测试指南

所有命令从仓库根目录运行。测试分为两类：功能性测试检查是否正确；用户测试检查是否好用，并包含压力测试。

```text
tests/
  functional/       Python unit / integration tests，以及 smoke.py
    fixtures/       固定输入、计算核对工作簿、legacy_uploads 旧上传案例
  user/
    data/           tower_a.csv、tower_b.csv：当前试用入口
    stress.py       本地并发请求、大文件生成与导入
    archive/        课程时期延迟截图，不代表当前性能
    output/         生成的大文件和测量结果；Git 忽略
```

原 `evaluation/`、`examples/`、`data/samples/`、`data/test_fixtures/` 已整合。
前端测试保留在 `frontend/src/`，云端测试保留在 `cloud/` 对应组件旁；它们都属于功能性测试。
旧上传案例用于回归和追溯，不作为新版流程的推荐输入；旧生成结果 `examples/output.json` 已移除。

## 1. 功能性测试

```bash
uv run pytest -q
uv run python tests/functional/smoke.py
npm run lint --prefix frontend
npm test --prefix frontend
npm run build --prefix frontend
```

- `pytest`：Python 单元、API、SQL、租户隔离、边界和队列回归；含 `cloud/tests/` 离线工具测试。
- `test_sqs_import.py`：覆盖只派发各租户队首、多派发器/Worker 竞争、遗留乱序消息、丢失投递、过期租约与旧写者、连续崩溃上限、DLQ 对账和旧 SQLite 升级。SQS 接收次数模型复现“五次接收、零次处理”的原始问题，SDK 参数另用 Stubber 验证。
- `smoke.py`：临时 SQLite 中上传两份数据 → 离线模拟任务投递 → 消费者自动更新统计 → 核对两年报告与重复导入。队列传输单独用 botocore Stubber 验证，不连接真实 AWS。
- 前端测试：页面状态、交互、上传映射与比较逻辑。上述检查不等同于真人易用性验收。
- 对运行中的 API，可执行 `uv run spip-check-api --allow-auth-off`。云端额外检查见 [cloud/README.md](../cloud/README.md)。

## 2. 用户测试

按根目录 [README](../README.md#run-locally) 配置有效 AWS 凭据和专用 Standard SQS 队列，启动 API、独立 Worker、前端，然后依次上传：

- [tower_a.csv](user/data/tower_a.csv)：`User Test Tower A`，能耗较低、2025 年有所改善。
- [tower_b.csv](user/data/tower_b.csv)：`User Test Tower B`，能耗较高、2025 年有所上升，并故意留一个缺失指标。

每份 12 行：同一个虚构办公物业，2024 / 2025 两年，六项指标；均明确标注合成来源，不是真实建筑数据。
不必先创建 property；ID 分别为 `USER_TEST_TOWER_A` / `USER_TEST_TOWER_B`，重复上传会更新相同记录。

| 试用动作 | 预期结果 / 观察重点 |
|---|---|
| Upload Data 分别上传两份 CSV | 接收后立即回 Dashboard，自动异步处理，各保存 12 条观测；没有 Run analysis 按钮 |
| A 上传完成，自动查看 2025 | EUI 为 145；文件中的 0.145 MWh 自动换算。检查 Overview、Gap Analysis 是否易读 |
| B 上传完成，自动查看 2025 | EUI 为 260；Renewable Energy Share 显示缺失，可展开查看，不应显示 0 |
| Comparison 选择 A / B、2025 | EUI 145 / 260；碳强度 58.29 / 104.52；用水 0.74 / 1.28；可切换指标 |
| 在 Comparison 切换 2024 | EUI 160 / 240；确认年份与数据同步变化 |
| 选择 2025 的 Renewable Energy Share | B 缺失，不能绘成 0 或给出虚假的比较结论 |
| 暂停 Worker 后上传，再刷新页面 | 显示更新中，旧结果保留；恢复 Worker 后自动更新，重复投递不新增重复观测 |
| 上传单位错误的 CSV | 接收后异步显示具体错误；旧观测和统计均不改变 |

用水、废物和可再生能源可能没有足够公共 peers：两物业仍可直接比较已有值，公共 benchmark 不足应明确显示，不能杜撰排名。
Green Mark 等级供 Dashboard 查看，Comparison 当前没有该指标选项。
试用时记录「任务 / 是否完成 / 用时 / 卡住的位置 / 改进建议」，重点反馈是否找得到下一步、提示是否明确、等待是否可接受；真人评价由试用者填写。

### 压力测试：并发请求与单文件大小

沿用根 README 的 AWS / SQS 环境变量，在 API 和 Worker 终端同时指定同一个独立数据库，避免压力数据混入日常试用：

```bash
export SPIP_LOCAL_DATABASE=tests/user/output/stress.sqlite3
# API 终端
uv run spip --port 8010
# Worker 终端（设置相同数据库路径与 SQS / AWS 环境）
uv run spip-worker
```

另开终端执行（不要继承 PostgreSQL 数据源配置；SQS 队列仍需配置）：

```bash
# 请求压力：100 个目录请求，并发 8；可逐步提高 --requests / --concurrency
uv run python tests/user/stress.py api --base-url http://127.0.0.1:8010 --requests 100 --concurrency 8

# 单文件压力：先从 1,000 条开始，再提高至 10,000 / 50,000 条
uv run python tests/user/stress.py generate --rows 1000
uv run python tests/user/stress.py import --base-url http://127.0.0.1:8010 --file tests/user/output/stress.csv

# 中等文件，内容均可通过导入校验；Git 忽略，可按此重新生成
uv run python tests/user/stress.py generate --rows 32664 --output tests/user/data/stress_9mb.csv   # 约 8.99 MiB
uv run python tests/user/stress.py generate --rows 37004 --output tests/user/data/stress_10mb.csv  # 约 10.19 MiB（旧上限以上）
# 上传上限（100 MiB = 104,857,600 字节）边界文件
uv run python tests/user/stress.py generate --rows 332000 --output tests/user/data/stress_99mb_under_limit.csv  # 约 99.0 MiB，应成功
uv run python tests/user/stress.py generate --rows 338800 --output tests/user/data/stress_101mb_over_limit.csv  # 约 101.03 MiB，应被拒绝
```

每行使用不同 property ID，确保压力来自真实观测数量，而不是同一键重复后只剩一行。
同样规模重复导入会更新已有键；需要比较首次插入耗时时，用新的独立数据库重新启动。
也可在浏览器上传生成的 CSV，观察选择文件、上传进度、结果列表与页面响应；API 导入测量不包含浏览器解析和渲染耗时。
当前前后端限制文件 **100 MiB**（此前为 10 MiB）。超过时浏览器应提示拒绝，API 应返回 413 且不写入；
以脚本实际输出的 `file_bytes` 为准。100 MiB 附近的本地耗时与内存见 [cloud/README.md](../cloud/README.md#大文件上传100-mib)；
重复上传同一大文件（全部为更新）是需要单独测的情形。

脚本只访问 localhost，结果存入 `user/output/`：请求成功/失败数、错误率、成功请求吞吐量、p50 / p95，以及文件字节数、导入摘要。
`passed` 默认仅表示无请求错误；可用 `--max-p95 5` 明确要求 p95 ≤ 5 秒。超时/错误不会被算进成功延迟，但会导致整体失败。
`import` 分开记录 `accepted_seconds` 和 `processing_seconds`：前者为接收耗时，后者包含排队、校验、SQL 与统计更新。
默认等待任务成功再报告通过；`--no-wait` 只检查接收成功，不能当作计算完成。未启动 Worker 时任务保持排队。
需要测试分析接口，可在同一测试库导入小样本，再给 `api` 增加 `--path '/analysis/USER_TEST_TOWER_A?reporting_year=2025&scope=asset'`；当前本地 GET 读取预计算统计，不运行全量分析。
这些工具用于测量当前本地进程，不能据此认定 AWS 扩缩容表现或最大支持文件大小。

### 最近一次执行（2026-12-05）

2026-12-06 离线复验：后端 **216 项**、前端 **37 项**、CDK **42 项**测试通过，前端 lint / build 与离线 smoke 通过；本地 PostgreSQL（ICU en-US 排序，与 RDS 一致）集成测试 **18 项**通过（含受影响统计组查找的结果一致与索引计划检查、删除租户后复用 ID、无 revision 行的租户删除、settle 等待行锁、统计成员按码点排序）。
真实本地 TLS PostgreSQL 验证迁移、RLS/角色、上传与全量参考统计一致、并发领取/版本 fencing，
以及长事务期间新上传、其他租户和恢复扫描不被阻塞。这些集成检查使用 Docker，不连接 RDS。

此前真实 AWS SQS + 本地 SQLite Worker 验证过正常上传、异步错误、幂等与 A/B 报告，
上传约 2–4 ms 返回、全批约 1.5 秒；此数据不能代表云端延迟。
本轮在独立 ACCEPTANCE 租户完成真实 ECS / RDS / S3 / Cognito / CloudFront 验收：
上传自动完成、异步错误、幂等、跨租户对象/报告/任务隔离，以及实际 API / Worker 凭据的 RLS 检查通过。
真实 DLQ 的已完成任务重复消息对账清理通过。注入进程退出后，租约恢复成功；同租户后续任务等待，其他租户继续；覆盖 S3 key 后仍读取固定的旧 VersionId。
5,000 条不同观测 / 979,084 字节：确认约 0.31 秒，含直传约 1.00 秒，全程约 10.5 秒。
36 次报告请求、并发 6 全部成功，p95 约 3.0 秒；两个租户各 5,000 条约 20.2 秒完成，观察到同时 RUNNING。
CloudFront 带身份上传并读取报告通过；没有将此称为真人浏览器易用性验收。
证据保存在忽略 Git 的 `output/cloud-sync-20261205/`；合成数据不写入公共基准。
未验证最大吞吐、云端 100 MiB 上限附近性能或四台 Worker 上限；组织 SCP 不允许读取 Service Quotas。
验收结束后临时身份已撤销，API / Worker 各一台，队列均空；CloudFront / RDS 保持开启。

本机一次测量（完整公共种子、独立 SQLite、单 API 进程）：目录 60 次请求、并发 6 全部成功，p95 约 1.01 秒。
5,000 条 / 1,379,175 字节上传接收约 0.012 秒；等待队列、导入及统计完成共约 1.04 秒。
另一个独立进程内测量中，直接观测+统计写入约 0.607 秒。
上传接收和处理耗时分开记录，不包含浏览器解析/渲染，不能推断 AWS 时延或最大文件容量。
优化前 2026-12-04 的同规模目录 p95 为 9.71 秒，仅作历史对照。

真人易用性反馈仍待试用者填写。
