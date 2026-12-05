# 数据与规则

## 文件职责

| 位置 | 内容 |
|---|---|
| `data/raw/source_manifest.json` | 原始快照 SHA-256、已核对的官方下载地址和版本差异 |
| `data/cleaned/measurement_boundary_audit.csv` | 合并组件、已确认汇总项和边界待核实记录的逐行审计表 |
| `config/measurement_boundaries.yaml` | 有来源证据的人工边界复核；禁止按名称或位置猜母项 |
| `data/raw/` | 保存的 BCA 数据、SGX 披露值与电网排放因子来源 |
| `src/spip/prepare_data.py` | 离线清洗、转换和格式校验 |
| `data/cleaned/public_esg_baseline.csv` | 公共基准种子长表，首次启动时装入 SQLite |
| `data/local/spip.sqlite3` | 本地观测、导入记录与分析任务；不提交到 Git |
| `tests/functional/fixtures/` | 自动化测试固定输入、计算核对工作簿与旧上传案例 |
| `tests/user/data/` | 两份可上传并比较的合成 property 数据 |
| `config/metric_dictionary.csv` | 数据准备使用的指标口径与单位定义 |
| `config/metrics.yaml` | 分析引擎执行的单位换算、方向、scope 与阈值 |
| `config/peer_rules.yaml` | 最小同类样本数及 fallback 顺序 |

在仓库根目录运行 `uv run spip-prepare-data`，会重建公共 CSV 和计量边界审计表；
不会修改原始来源，也不会把数据导入 PostgreSQL。
合成样本的校验已移入功能性测试，数据准备命令不依赖测试目录。

## 本地 SQL 存储

同一个 SQLite 文件保存观测、上传任务与增量统计：

| 表 | 保存什么 |
|---|---|
| `observation` | 租户 / property / 年份 / scope / metric 的标准化观测、原值、来源和边界 |
| `upload_job` | 原文 BLOB、幂等键与摘要、SQS 派发状态、dispatch_token / dispatch_until、处理租约、实际 attempts、状态及错误；完成后清空此处原文 |
| `data_import` | 成功导入的原始 CSV、导入摘要与时间，避免与已完成 upload_job 重复保留文件 |
| `cohort_value` | 同类组内每个计量组的一条数值贡献；按 owner / cohort / value / member 建索引 |
| `cohort_stats` | n、sum、中位记录、位置和邻近值；用于均值、精确中位数和目标排除 |
| `state`、`cohort_meta` | 数据版本、种子与统计规则指纹 |
| `analysis_job` | 旧版历史报告，只读兼容，不再创建新分析任务 |

公共统计构建一次并持久化，私有观测只复制被改变的公共同类组并维护差量，其他组复用公共统计。
`cohort` 包含 scope、年份、metric、canonical unit、计量边界、fallback 规则及其地区/物业类型条件。
同一计量组仅保留一个确定的代表；排除目标组后再检查至少五个 peers。
中位数通过中间记录和有序索引增量维护，不使用大 OFFSET 从头找每次的新中位数；
排名仍需查询对应组的数值范围，不能把所有统计都声称为常数时间。

`POST /imports` 只保存并排队；独立 SQS Worker 才按 `config/metrics.yaml` 校验、换算和入库。
数值必须有限且非负，非可比状态可以为空。全批校验失败时不修改观测或统计，任务显示 FAILED。
同一自然键取文件最后一行，重复上传先扣旧贡献再加新贡献；同物业元数据在租户范围内同步。
Worker 保留本批清洗数据，只查询涉及的旧行和计量组，不把刚写入的整库重新读成 DataFrame。
观测、统计、导入摘要、成功状态同事务提交；GET 在一个 SQL 读快照中投影，因此页面可保留旧结果直至发布。
`data_revision` 用于比较版本一致性；尚不支持重建历史观测快照。

公共 CSV 是初始化种子，内容变化后重启 API / Worker 刷新公共观测并重建统计；私有数据和历史报告保留。
修改 metrics / peer rules 后也应重启 Worker 准备统计；准备期间页面返回 202 更新中，不同步重算。
这是单版本本地运行的重建方式；应先停止全部旧 API / Worker，不能用于不同规则版本的滚动发布。
云端已使用 PostgreSQL 单库事务和独立运维发布，见 [实现与发布协议](ARCHITECTURE.md#postgresql--s3-实现)。
云端 upload_job / data_import 存 S3 指针，CSV 原文保留在固定 VersionId 的 S3 对象，Worker 读入内存再处理。

## 团队长表格式

一行表示一个实体、报告期和指标的观测。公共基准包含 24 列：

```text
tenant_id, visibility, entity_id, postal_code, entity_name,
property_type, region, reporting_scope, reporting_year,
period_start, period_end, gross_floor_area_sqm,
metric_code, raw_value, raw_unit, standardised_value,
canonical_unit, comparability_status, operational_boundary, source_reference,
measurement_boundary, parent_entity_id, boundary_note, source_location
```

`reporting_scope` 区分 `ASSET` 和 `PORTFOLIO`；`tenant_id=PUBLIC` 表示公共基准。
`raw_*` 保留输入含义，`standardised_value` / `canonical_unit` 用于分析。
不可用值保持为空。可信租户身份与隔离由后端和数据库负责。

## Combined 与计量边界

`Combined` 表示共享电表和/或冷水机组后，以 development 为单位汇总；不是零，也不等同于未披露。
本地 BCA 原表 995 条资产中有 49 条 Combined 组件，但原表没有公开组件到母项的映射字段。
**Mandarin Oriental 的母项仍未知；不能因为位置相邻就指向 Marina Square。**

| `measurement_boundary` | 当前规则 |
|---|---|
| `SOURCE_ASSET` | 按来源定义的报告单位；不宣称已经验证为独立电表 |
| `COMBINED_COMPONENT` | 保留原始 Combined 和出处，独立值为空；母项未知时保持空，不作数值比较 |
| `UNRESOLVED` | 保留已有数值，状态为 `BOUNDARY_MISMATCH`，暂停 benchmark 和 performance-gap 判断 |
| `AGGREGATED_DEVELOPMENT` | 有明确证据的开发项目汇总值，保留并展示；只能与相同边界类别比较 |

本轮复核：49 个组件、16 个边界待核实的数值报告单位、1 个明确列出多个成员的汇总单位，
共 332 条指标观测进入审计表。含糊主记录的 Combined 字段是复核线索，不是自动建立母子关系的证据。
Marina Square 的名称排除酒店，但客房数/酒店面积占比又非零，因此暂列待核实。
Suntec 的源名称明确列出五座塔楼和商场，保留为汇总单位；没有据此把独立列出的会议中心挂到它下面。

每个指标的 `data_quality` 返回原始值/单位、保留的报告数值、来源单元格、边界类型、说明和母项 ID。
原始数据在 `data/raw/`，清洗结果和审计表在 `data/cleaned/`，运行时这些字段存入本地 SQLite `observation` 或云端 PostgreSQL `runtime.observation`。
页面显示不可比较原因和源位置；所有年份都无可用指标的 property 会标注，但不会被删除。
Combined、边界不兼容及异常属于“无法评估”，其 `gap_type` / `is_flagged` 为 null，不能写成“未披露”或“没有性能问题”。

同类选择即使 fallback 也不能跨越上述边界类别；同一已声明计量组只计一个 peer，不能以别名扩充样本量。
已存储为含糊边界的 property，重新导入时必须明确提交 `measurement_boundary` 和带证据的 `boundary_note`；
本地导入声明母项时，必须能在当前租户可见的 SQL 记录或本批输入中找到明确的汇总单位。用户提交的映射仅属于该租户，不会改变公共源记录。
PostgreSQL 批量导入和本地导入共用严格校验，错误行不再被跳过，年份也不能截断小数。
同时修正 Green Mark 的单位配置：清洗结果的 `ORDINAL_0_4` 现在可直接进入分析，避免已有等级值因单位不被接受而丢失。

数据准备先核对 manifest 中的快照哈希；源文件改变时必须重新审核来源和边界后才能更新 manifest。
2026-12-04 核对了 [BCA 当前官方下载](https://go.gov.sg/bca-bebr-data)：与本地共享的 994 条资产记录值一致，
当前官方文件不再包含本地历史快照中的 Fort Canning Arts Centre，因此后续行号不同；本地原表未被替换。
两份表都没有主子记录映射。历史原始下载时间未知，manifest 明确留空。

重建：`uv run spip-prepare-data`。随后重启后端，SQLite 自动增加字段并刷新公共种子，保留私有数据和旧报告。
旧报告不会追溯重写。本地 Worker 准备统计后读取新规则；云端规则由独立 publish-runtime 运维任务发布。
2026-12-05 已在 RDS 执行 005 / 006 并发布新基准；已有迁移保持原样，新变更另建迁移。
云端保留两条历史额外公共观测，共 12,769 条；仓库清洗种子仍为下述 12,767 条。

## 口径与边界

- 当前公共基准为 12,767 条指标观测（12,765 条 BCA + 2 条 SGX），不是建筑数量。
- `tests/functional/fixtures/private_esg_sample.csv` 为 34 条历史合成记录；当前用户试用请使用 `tests/user/data/` 的两份 CSV。
- 两条 SGX 数据的测量边界与 BCA 整栋建筑用电 EUI 不同，保留为 `BOUNDARY_MISMATCH`。
- 派生碳数据是用电 CO2 估算；2025 年电网因子沿用 2024 值，是暂定假设。
- 当前资料未提供完整的公共用水同类基准或经验证的 2030 目标。
- 分析保持同 scope、同报告期、同计量边界类别；同类依次尝试“物业类型+地区 → 地区 → 物业类型 → 全部兼容实体”，至少 5 个 peers。
- 百分位阈值 40 是项目假设，可在配置中调整。

| 状态 | 分析含义 |
|---|---|
| `COMPARABLE`、`UNIT_CONVERTED` | 有数值且单位兼容时，可以参与基准计算 |
| `INCOMPLETE_DATA` | 缺失或不可用值 |
| `ANOMALY_FLAGGED` | 被数据清理规则标记的异常 |
| `COMBINED_METERING` | 共享计量/冷水机组的组件占位，缺少独立读数；不作披露缺口判断 |
| `SPECIAL_USE_ISOLATED` | 特殊用途边界，排除普通同类比较 |
| `BOUNDARY_MISMATCH` | 测量边界不适合直接比较 |

清理规则以 `src/spip/prepare_data.py` 为准；是否参与比较由 `src/spip/contract.py` 与分析配置决定。
修改指标时核对字典与运行时 YAML；浏览器只负责列映射，后端统一负责指标与单位校验。

详细来源、提取位置与课程研究背景保存在 [历史数据报告](archive/data_handoff.md)，
来源引用也保留在 `data/raw/` 的来源字段中。历史报告中的集成状态不代表当前实现。
