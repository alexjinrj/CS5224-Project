# 架构与文件对应

本地启动方法见 [README](../README.md)。这里描述代码实现，不代表线上部署状态。

## 本地数据流

```text
uv run spip → spip.__main__ → spip.api
frontend/src/main.jsx
  → AuthGate.jsx（demo 模式跳过登录）
  → App.jsx / PropertyComparison.jsx
  → GET /entities、GET /analysis/{entity_id}
  → src/spip/api.py
  → src/spip/datastore.py：加载本地公共 CSV
  → src/spip/contract.py：适配数据与输出格式
  → src/spip/gap_analysis.py：组织分析步骤
  → 返回 JSON，由 React 显示
```

本地前端默认请求 `http://localhost:8000`。分析在请求内同步完成，结果有进程内缓存。

## 先读哪些文件

| 职责 | 文件 | 要看什么 |
|---|---|---|
| 页面与交互 | `frontend/src/App.jsx` | 建筑/年份选择、分析请求、页面切换 |
| 浏览器请求 | `frontend/src/api.js`、`auth*.js`、`AuthGate.jsx` | API 地址、错误处理、demo 与 Cognito 登录 |
| 上传界面 | `frontend/src/components/CsvUpload.jsx`、`csvColumnMapper.js`、`csvUploadHandler.js` | 列映射、校验、S3 上传和任务轮询 |
| HTTP 入口 | `src/spip/api.py` | 参数、身份依赖、状态码、调用分析和任务模块 |
| 身份与租户 | `src/spip/auth.py` | access token 校验和服务端租户归属查询 |
| 数据读取 | `src/spip/datastore.py` | CSV / PostgreSQL 数据源与缓存 |
| 输入输出适配 | `src/spip/contract.py` | 团队格式与引擎格式转换、API 响应组装 |
| 分析调度 | `src/spip/gap_analysis.py` | 调用标准化、选同类、统计和差距判断 |
| 分析步骤 | `src/spip/harmonisation.py`、`peers.py`、`benchmark.py` | 统一单位、选择同类、计算排名和百分位 |
| 领域模型与规则加载 | `src/spip/schemas.py`、`metrics.py` | 数据模型、指标定义和换算 |
| 异步任务 | `src/spip/jobs.py`、`worker.py` | 状态、幂等与租约、S3/SQS 适配、后台处理 |
| 数据库写入 | `src/spip/import_baseline.py` | 验证并 upsert 观测行；数据源清洗由 `src/spip/prepare_data.py` 负责 |

`src/spip/` 是可安装的 Python 包，API 与 Worker 共用分析代码。
`__main__.py` 提供本地启动入口，`prepare_data.py` 和 `verify_contract.py` 提供数据准备与接口检查命令。
分析计算模块不负责部署或创建数据库资源。
`contract.py` 目前仍经临时 CSV 调用引擎；后续可独立优化这个边界。

## 本地与云端的边界

| 组件 | 本地默认 | 配置云端后 |
|---|---|---|
| 身份 | demo / `PUBLIC` | Cognito token + PostgreSQL membership |
| 分析数据 | 本地 CSV | 公共库 + 当前租户库 |
| 即时分析 | `GET /analysis`、`POST /analyze` | `GET /analysis` |
| 异步上传 | 未配置，相关创建接口返回 503 | 申请签名 → 直传 S3 → 创建任务 → SQS → Worker → 轮询 |

同步 `POST /analyze` 只分析上传文件，不自动合并公共基准，也不保存数据。
异步 Worker 会按格式合并已有数据，并可按配置写回租户观测。

## 部署与数据库文件的归属

```text
cloud/infra/      声明 AWS 资源
cloud/scripts/    在电脑或 CI 中发起构建、部署、运维与验证
cloud/runtime/    云端容器启动、初始化、运维入口及辅助 Lambda
migrations/      定义应用数据库结构的 SQL
```

以迁移为例：`cloud/scripts/run_backend_task.py` 发起 ECS 任务，
容器中的 `cloud/runtime/operations.py` 执行 `migrations/*.sql`。
前者负责启动与检查，后者负责连接数据库执行；SQL 是唯一的业务表结构定义。

当前 `.github/workflows/checks.yml` 只运行测试、静态检查和构建。
旧部署工作流移到 `cloud/workflows/`，不会被 GitHub Actions 自动执行。
