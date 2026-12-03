# 数据与规则

## 文件职责

| 位置 | 内容 |
|---|---|
| `data/raw/` | 保存的 BCA 数据、SGX 披露值与电网排放因子来源 |
| `src/spip/prepare_data.py` | 离线清洗、转换和格式校验 |
| `data/cleaned/public_esg_baseline.csv` | 本地默认公共基准长表 |
| `data/samples/` | 合成私有数据与计算示例 |
| `data/test_fixtures/`、`tests/fixtures_*.csv` | 集成与自动化测试输入 |
| `config/metric_dictionary.csv` | 数据准备使用的指标口径与单位定义 |
| `config/metrics.yaml` | 分析引擎执行的单位换算、方向、scope 与阈值 |
| `config/peer_rules.yaml` | 最小同类样本数及 fallback 顺序 |

在仓库根目录运行 `uv run spip-prepare-data`，会重建公共 CSV，并校验私有样本；
不会修改原始来源，也不会把数据导入 PostgreSQL。

## 团队长表格式

一行表示一个实体、报告期和指标的观测。公共基准包含 20 列：

```text
tenant_id, visibility, entity_id, postal_code, entity_name,
property_type, region, reporting_scope, reporting_year,
period_start, period_end, gross_floor_area_sqm,
metric_code, raw_value, raw_unit, standardised_value,
canonical_unit, comparability_status, operational_boundary, source_reference
```

`reporting_scope` 区分 `ASSET` 和 `PORTFOLIO`；`tenant_id=PUBLIC` 表示公共基准。
`raw_*` 保留输入含义，`standardised_value` / `canonical_unit` 用于分析。
不可用值保持为空。可信租户身份与隔离由后端和数据库负责。

## 口径与边界

- 当前公共基准为 12,767 条指标观测（12,765 条 BCA + 2 条 SGX），不是建筑数量。
- 私有样本为 34 条合成记录，供演示与测试使用。
- 两条 SGX 数据的测量边界与 BCA 整栋建筑用电 EUI 不同，保留为 `BOUNDARY_MISMATCH`。
- 派生碳数据是用电 CO2 估算；2025 年电网因子沿用 2024 值，是暂定假设。
- 当前资料未提供完整的公共用水同类基准或经验证的 2030 目标。
- 分析保持同 scope、同报告期；同类依次尝试“物业类型+地区 → 地区 → 物业类型 → 全部兼容实体”，至少 5 个 peers。
- 百分位阈值 40 是项目假设，可在配置中调整。

| 状态 | 分析含义 |
|---|---|
| `COMPARABLE`、`UNIT_CONVERTED` | 有数值且单位兼容时，可以参与基准计算 |
| `INCOMPLETE_DATA` | 缺失或不可用值 |
| `ANOMALY_FLAGGED` | 被数据清理规则标记的异常 |
| `COMBINED_METERING` | 合并计量，缺少独立建筑读数 |
| `SPECIAL_USE_ISOLATED` | 特殊用途边界，排除普通同类比较 |
| `BOUNDARY_MISMATCH` | 测量边界不适合直接比较 |

清理规则以 `src/spip/prepare_data.py` 为准；是否参与比较由 `src/spip/contract.py` 与分析配置决定。
修改指标时需核对字典、运行时 YAML 和前端 `csvColumnMapper.js` 的输入校验。

详细来源、提取位置与课程研究背景保存在 [历史数据报告](archive/data_handoff.md)，
来源引用也保留在 `data/raw/` 的来源字段中。历史报告中的集成状态不代表当前实现。
