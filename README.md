# SPIP

建筑 ESG 数据分析工具：统一指标与单位、选择同类建筑、计算基准并标出表现或披露缺口。

当前阶段以**本地开发**为主。启动应用不需要 AWS 账号、数据库或 Docker。
AWS 部署代码集中在 [`cloud/`](cloud/README.md)，暂不部署；GitHub Actions 只检查代码。

## 本地运行

需要 uv、Node.js 22.12+。Python 固定为 3.12，由 uv 管理。下面的命令从仓库根目录开始执行。

终端一，启动后端：

```bash
uv sync --locked
uv run spip --reload
```

终端二，启动前端：

```bash
cd frontend
cp .env.example .env.local
npm ci
npm run dev
```

打开 <http://localhost:5173>；API 文档在 <http://localhost:8000/docs>。
本地默认读取 `data/cleaned/public_esg_baseline.csv`，前端 demo 模式跳过登录。
若终端仍有旧的 `SPIP_*` 云端环境变量，请先清除数据库、JWT、S3 和队列配置。

本地可查看仪表盘和建筑比较。上传页面目前仍使用 S3/SQS 流程，未配置云端服务时不能完成上传；
需要测试单个 CSV 时，可在 API 文档使用同步接口 `POST /analyze`，它只分析该文件中的数据。

## 目录与阅读顺序

| 位置 | 主要职责 |
|---|---|
| `frontend/` | React 页面、浏览器登录与请求 |
| `src/spip/` | Python 应用：HTTP 入口、分析计算、数据访问和任务处理 |
| `config/` | 指标定义、单位换算与同类选择规则 |
| `data/` | 原始数据、样本和公共基准 |
| `migrations/` | PostgreSQL 表、索引与行级隔离规则的版本记录 |
| `tests/` | 后端应用与分析测试 |
| `pyproject.toml`、`uv.lock` | Python 依赖、命令入口与可复现版本 |
| `cloud/` | 暂停使用的 AWS 资源声明、运维工具及相应测试 |
| `evaluation/`、`examples/` | 课程评估材料和可运行示例 |

日常只需按需阅读这三份文档：

1. [架构与文件对应](docs/ARCHITECTURE.md)：先看哪些文件、请求如何流转。
2. [API 与输入输出](docs/API.md)：改接口或分析逻辑时查阅。
3. [数据与规则](docs/DATA.md)：改数据、指标或同类规则时查阅。

旧设计、交接记录和课程报告保存在 [`docs/archive/`](docs/archive/README.md)，不作为当前使用说明。
此前生成的 `output/repo-guide/` 是重构前的导览快照；当前目录以本 README 为准。

## 检查

```bash
uv run pytest -q
cd frontend
npm run lint
npm test
npm run build
```

后端测试包含 `cloud/tests/` 的离线工具测试，不需要 AWS 凭据。
后端启动后，用 `uv run spip-check-api --allow-auth-off` 检查实际接口。
需要重建公共 CSV 时，用 `uv run spip-prepare-data`；平时直接读取已保存的基准即可。
修改云端模块时，额外检查项见 [cloud/README.md](cloud/README.md)。
