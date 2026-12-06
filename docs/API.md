# API 与输入输出

实现入口为 [`src/spip/api.py`](../src/spip/api.py)，交互文档为 <http://localhost:8000/docs>。
路径默认不带 `/api`；云端 CloudFront 负责去掉这个浏览器侧前缀。

## HTTP 接口

| 接口 | 输入 | 输出 / 用途 |
|---|---|---|
| `GET /health` | 无 | `{"status":"ok"}`，只检查进程存活 |
| `GET /entities` | query：`scope=asset` 或 `portfolio` | 可见建筑与其可选报告年份 |
| `GET /analysis/{entity_id}` | query：`scope`、可选 `reporting_year` | 已发布观测和统计的 JSON 投影；统计准备中为 202；省略年份选最新一期 |
| `POST /analyze` | multipart：`file`；query：`entity_id`、可选 `reporting_year`、`scope` | 本地同步分析，仅使用该文件，返回分析 JSON |
| `GET /imports/config` | 无 | `mode=multipart`（本地）或 `s3`（云端）及大小上限 |
| `POST /imports/s3` | JSON：key、version_id、filename、size、sha256；header：Idempotency-Key | 云端确认原件并创建异步任务，返回 202 |
| `POST /imports` | multipart：`file`，最多 100 MiB；建议 header：`Idempotency-Key` | 202：`job_id`、`status`、`stage`；自动通过 SQS 处理 |
| `GET /imports` | 无 | 当前租户最近 20 个上传任务，不包含原文 |
| `GET /imports/{job_id}` | 任务 ID | 状态、阶段、错误；成功包含 `summary` |
| `POST /analysis-jobs` | 旧接口 | 410：不再要求手动发起分析 |
| `GET /analysis-jobs/{job_id}` | 任务 ID | 状态、`data_revision`；成功带报告 `result`，失败带 `error` |
| `POST /uploads` | JSON：`size`（必填，1 字节至 100 MiB；签入预签名的 Content-Length） | 201：`upload_url`、`method`、`key`、`expires_in` 等 S3 上传信息 |
| `POST /jobs` | JSON：`upload_key`、`entity_id`、可选 `reporting_year`、`scope`；header：`Idempotency-Key` | 202：任务 ID、状态、轮询路径 |
| `GET /jobs/{job_id}` | 任务 ID | 状态；成功时带 `result`，失败时带 `error` |

本地默认关闭身份校验，使用 `LOCAL` 私有开发租户，可读取公共种子和自己的导入数据。未配置 S3/SQS 时，`POST /uploads`、`POST /jobs` 返回 503。
云端受保护接口要求 Cognito **access token**；后端按 `sub` 查询租户，浏览器不能指定可信租户身份。

常见错误：401 身份无效，403 无租户归属，404 实体或任务不可见，409 幂等键对应不同请求，
422 参数或数据格式无效，503 上传服务未配置或队列发送失败。
新上传仅立即检查文件非空、扩展名和 100 MiB 限制。内容、单位和计量边界错误由异步任务 FAILED 报告；失败不部分入库。
本地 `/imports` 使用 SQLite multipart；云端使用 `/uploads` 取预签名、S3 PUT、`/imports/s3` 确认。
云端 Gateway 不暴露旧 `/jobs`、`/analyze` 或手动 analysis-jobs 路由；云端 multipart 上传不启用。
队列未配置时返回 503；发送失败时任务仍持久化，由 outbox 重试。202 只表示已接收。
S3 指针必须属于当前租户，且固定 VersionId、长度、SHA-256；不允许 PUBLIC 身份上传。
浏览器 S3 PUT 不附带 Cognito token，确认和报告请求才使用 access token。

上传状态：`QUEUED → RUNNING → SUCCEEDED / FAILED`，阶段为 `QUEUED / PROCESSING / READY / FAILED`。
瞬时错误或过期租约会使 RUNNING 回到 QUEUED；最多五次实际处理后 FAILED，等待前序不计次数。
派发器仅发送每租户队首；300 秒未领取会换投递代次重发，旧消息不能领取新代次。
Worker 续租并对账 DLQ；可靠性与云端上传协议见 [架构文档](ARCHITECTURE.md)。
同租户同幂等键且文件内容相同返回同一任务，不同内容返回 409；不同租户可使用相同键。
成功 `summary` 包含 `import_id`、inserted / updated / duplicates / rejected、`target_count` 和最多 20 个 `targets`。
每项 target 包含 entity_id / entity_name / reporting_scope / reporting_year，目录接口可读取全部目标。
客户端 tenant_id 被忽略。重复投递幂等；同租户文件按接收顺序应用，本地 SQL 原文或云端 SQL 固定的 S3 版本用于重试。

`GET /entities` 还返回 `usable_reporting_years`、`data_availability`、`measurement_boundary` 和 `parent_entity_id`。
`reporting_years` 表示有源记录，不保证有可比较值；无数据 property 保留在目录并标注。
非可比指标的 `standardised_value=null`；原报告数值保留在 `data_quality.reported_value`，不能拿它计算 benchmark。
母项为空表示没有证据确认，不是没有母项，也不允许自动猜测。详细规则与源表审计见 [DATA.md](DATA.md#combined-与计量边界)。

## 分析响应

`GET /analysis` 与兼容接口 `POST /analyze` 使用同一指标形状；GET 额外返回租户级 `data_revision`
及公共种子/规则指纹 `statistics_version`，Comparison 要求两者一致：

```text
entity_id, entity_name, tenant_id, reporting_year
measurement_boundary: type, parent_entity_id, note, source_location, parent_observation
peer_cohort:
  property_type, region, sample_size_n, fallback_applied, fallback_reason
metrics[]:
  metric_code, standardised_value, canonical_unit, performance_direction
  comparability_status
  benchmark: peer_median, relative_rank, empirical_percentile（或 null）
  gap_analysis:
    gap_type, is_flagged, threshold_percentile, recommendation_signal
    delta_to_peer_median（适用时）
  data_quality:
    reason, explanation, measurement_boundary, parent_entity_id, boundary_note
    source_reference, source_location, raw_value, raw_unit, reported_value, reported_unit
    parent_observation（已知母项时：entity_id, reporting_year, reported_value,
                        reported_unit, source_location, benchmark_eligible）
```

- 百分位考虑指标方向，100 表示表现最好；当前阈值为 40。
- 可比较且低于阈值：`PERFORMANCE_GAP`，否则为 `NONE`。
- 未提供指标：`DISCLOSURE_GAP`。Combined、边界不兼容和异常数据：`gap_type=null`、`is_flagged=null`，说明无法评估。
- 有目标值但同类不足：`benchmark=null`、`gap_type=null`、`is_flagged=null`，表示无法判断。
- 汇总开发项目与来源普通报告单位不混作 peers；已知同一计量组不重复计数。
- 母项数值仅引用同年同指标，缺少时返回空值；不会分摊为子项读数，也不会借用其他年份。
- 顶层 cohort 取可用指标中样本量最大的同类组；不同指标可能使用不同同类组。

响应投影以 [`src/spip/contract.py`](../src/spip/contract.py) 和 `tests/functional/test_contract.py` 为准。
旧 JSON schema 已归档，不能用它验证当前响应。

## CSV 与 Python 接口

团队长表以 `metric_code`、`reporting_year`、`standardised_value`、`reporting_scope` 识别；
完整字段见 [DATA.md](DATA.md)。也兼容 `tests/functional/fixtures/synthetic_esg.csv` 的早期引擎格式：
`entity_id, scope, reporting_period, region, property_type, certification, metric, value, unit, source`。

完成 `uv sync` 后，使用 `uv run python` 即可导入包：

```python
from spip.contract import analyse_to_contract

result = analyse_to_contract(
    data_path="tests/functional/fixtures/their.csv",
    entity_id="TGT_BUILD",
    metrics_path="config/metrics.yaml",
    peer_rules_path="config/peer_rules.yaml",
    reporting_year=2025,
    scope="asset",
)
```

已有 DataFrame 可调用 `analyse_dataframe_to_contract(df=..., ...)`。
两个入口都会生成上面的 API 形状；异常包括 `ContractInputError`、`EntityNotFound`。
`spip.gap_analysis.run_gap_analysis(...)` 返回更详细的引擎内部结果。
`uv run python tests/functional/smoke.py` 在临时 SQLite 中离线验证自动导入与统计投影；
旧示例已整合到该 smoke test，不再保存容易过时的示例输出 JSON。

## 配置入口

| 环境变量 | 用途 / 默认 |
|---|---|
| `SPIP_RUNTIME_POSTGRES` | 云端设为 1，启用新 PostgreSQL 观测/统计/导入存储 |
| `SPIP_IMPORT_DLQ_URL` | 专用 DLQ，Worker 定期与 SQL 对账 |
| `SPIP_IMPORT_LEASE_SECONDS` | 本地默认 900，云端 120，配合续租 |
| `SPIP_IMPORT_QUEUE_URL` | 新自动处理流程的专用 AWS Standard SQS 队列 URL；API 与独立 Worker 必须一致 |
| `SPIP_IMPORT_POLL_SECONDS` | Worker 长轮询秒数，1–20，默认 20 |
| `SPIP_DATA` | SQLite 公共种子 CSV；默认 `data/cleaned/public_esg_baseline.csv` |
| `SPIP_LOCAL_DATABASE` | SQLite 文件；默认 `data/local/spip.sqlite3` |
| `SPIP_DEMO_TENANT` | 本地默认 `LOCAL`；导入必须使用私有租户，不能写公共种子 |
| `SPIP_METRICS`、`SPIP_RULES` | 默认 `config/metrics.yaml`、`config/peer_rules.yaml` |
| `SPIP_AUTH_ENABLED` | 本地可设 `false`；存在 JWT issuer 时默认开启 |
| `SPIP_ALLOWED_ORIGINS` | 本地默认允许 Vite 的 5173、4173 端口 |
| `SPIP_API_PREFIX` | 后端路径前缀，默认空；`/health` 始终不加前缀 |
| `SPIP_PUBLIC_DATABASE_URL`、`SPIP_TENANT_DATABASE_URL` | 存在公共库 URL 时改用 PostgreSQL 数据源 |

队列、存储、租约与缓存配置在相应模块的 `build_*` 工厂中选择。
云端入口位置见 [cloud/README.md](../cloud/README.md)。
