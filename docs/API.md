# API 与输入输出

实现入口为 [`src/spip/api.py`](../src/spip/api.py)，交互文档为 <http://localhost:8000/docs>。
路径默认不带 `/api`；云端 CloudFront 负责去掉这个浏览器侧前缀。

## HTTP 接口

| 接口 | 输入 | 输出 / 用途 |
|---|---|---|
| `GET /health` | 无 | `{"status":"ok"}`，只检查进程存活 |
| `GET /entities` | query：`scope=asset` 或 `portfolio` | 可见建筑与其可选报告年份 |
| `GET /analysis/{entity_id}` | query：`scope`、可选 `reporting_year` | 分析 JSON；省略年份时选择最新一期 |
| `POST /analyze` | multipart：`file`；query：`entity_id`、可选 `reporting_year`、`scope` | 本地同步分析，仅使用该文件，返回分析 JSON |
| `POST /uploads` | 无 | 201：`upload_url`、`method`、`key`、`expires_in` 等 S3 上传信息 |
| `POST /jobs` | JSON：`upload_key`、`entity_id`、可选 `reporting_year`、`scope`；header：`Idempotency-Key` | 202：任务 ID、状态、轮询路径 |
| `GET /jobs/{job_id}` | 任务 ID | 状态；成功时带 `result`，失败时带 `error` |

本地默认关闭身份校验，使用 `PUBLIC` 租户。未配置 S3/SQS 时，`POST /uploads`、`POST /jobs` 返回 503。
云端受保护接口要求 Cognito **access token**；后端按 `sub` 查询租户，浏览器不能指定可信租户身份。

常见错误：401 身份无效，403 无租户归属，404 实体或任务不可见，409 幂等键对应不同请求，
422 参数或数据格式无效，503 上传服务未配置或队列发送失败。
文件内容错误在异步处理时通过任务 `FAILED` 表达。

## 分析响应

`GET /analysis`、`POST /analyze` 和成功任务的 `result` 使用同一形状：

```text
entity_id, entity_name, tenant_id, reporting_year
peer_cohort:
  property_type, region, sample_size_n, fallback_applied, fallback_reason
metrics[]:
  metric_code, standardised_value, canonical_unit, performance_direction
  comparability_status
  benchmark: peer_median, relative_rank, empirical_percentile（或 null）
  gap_analysis:
    gap_type, is_flagged, threshold_percentile, recommendation_signal
    delta_to_peer_median（适用时）
```

- 百分位考虑指标方向，100 表示表现最好；当前阈值为 40。
- 可比较且低于阈值：`PERFORMANCE_GAP`，否则为 `NONE`。
- 缺失或不可比较：`DISCLOSURE_GAP`，不作数值基准比较。
- 有目标值但同类不足：`benchmark=null`、`gap_type=null`、`is_flagged=null`，表示无法判断。
- 顶层 cohort 取可用指标中样本量最大的同类组；不同指标可能使用不同同类组。

响应投影以 [`src/spip/contract.py`](../src/spip/contract.py) 和 `tests/test_contract.py` 为准。
旧 JSON schema 已归档，不能用它验证当前响应。

## CSV 与 Python 接口

团队长表以 `metric_code`、`reporting_year`、`standardised_value`、`reporting_scope` 识别；
完整字段见 [DATA.md](DATA.md)。也兼容 `data/synthetic_esg.csv` 的早期引擎格式：
`entity_id, scope, reporting_period, region, property_type, certification, metric, value, unit, source`。

完成 `uv sync` 后，使用 `uv run python` 即可导入包：

```python
from spip.contract import analyse_to_contract

result = analyse_to_contract(
    data_path="tests/fixtures_their.csv",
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
`examples/run_example.py` 演示调用 `analyse_to_contract`；`examples/output.json` 保存的是 API 形状的结果。

## 配置入口

| 环境变量 | 用途 / 默认 |
|---|---|
| `SPIP_DATA` | 本地 CSV；默认 `data/cleaned/public_esg_baseline.csv` |
| `SPIP_METRICS`、`SPIP_RULES` | 默认 `config/metrics.yaml`、`config/peer_rules.yaml` |
| `SPIP_AUTH_ENABLED` | 本地可设 `false`；存在 JWT issuer 时默认开启 |
| `SPIP_ALLOWED_ORIGINS` | 本地默认允许 Vite 的 5173、4173 端口 |
| `SPIP_API_PREFIX` | 后端路径前缀，默认空；`/health` 始终不加前缀 |
| `SPIP_PUBLIC_DATABASE_URL`、`SPIP_TENANT_DATABASE_URL` | 存在公共库 URL 时改用 PostgreSQL 数据源 |

队列、存储、租约与缓存配置在相应模块的 `build_*` 工厂中选择。
云端入口位置见 [cloud/README.md](../cloud/README.md)。
