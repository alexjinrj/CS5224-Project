# AWS 支持（暂停部署）

当前只在本地修改与验证应用；这里保存以后恢复 AWS 部署需要的代码。
本地启动不需要阅读本目录。过去的账号、镜像、分支和发布基线是历史配置，恢复部署前需要重新审核。

## 文件归属

| 目录 / 文件 | 负责什么 | 主要入口 |
|---|---|---|
| `infra/` | CDK：网络、存储、身份、API / Worker 服务与监控 | `infra/app.py` |
| `scripts/` | 在电脑或 CI 发起构建、运维和验收 | `deploy_cloud.py`、`run_backend_task.py`、`release_backend.py` |
| `runtime/` | 云端容器与辅助函数执行的代码 | `entrypoint.py`、`bootstrap.py`、`operations.py`、`release/`、`scaling/` |
| `tests/` | scripts 和辅助函数的离线单元测试 | 根目录 pytest 会包含它们 |
| `workflows/` | 旧 GitHub Actions 云端工作流，仅供参考 | 不在 `.github/workflows/`，不会自动执行 |
| `auth_roles.sandbox.json` | 旧 sandbox 的 Cognito 组分配清单 | 组分配不等于租户归属 |

`runtime/Dockerfile` 构建数据库初始化镜像；`runtime/runtime.Dockerfile` 打包应用。
`runtime/pyproject.toml` / `uv.lock` 管理初始化与数据库测试依赖；
应用镜像统一使用仓库根目录的 `pyproject.toml` 与 `uv.lock`。

初始化创建逻辑数据库和账号；迁移执行根目录 `migrations/` 的 SQL；
公共数据导入调用 `python -m spip.import_baseline`。API / Worker 的业务实现属于 `src/spip/`。
已应用过的 SQL 保留原内容和哈希，新增变更应另建迁移版本。

## 本机检查

根目录执行工具测试：`uv run pytest -q cloud/tests`。

CDK 测试（本地合成，不部署）：

```bash
cd cloud/infra
uv sync --locked
uv run --locked pytest -q
```

测试会合成 CloudFormation 并解析本地镜像 / Lambda 路径，不需要 AWS 登录。
运行时入口测试，在根目录执行：

```bash
uv run --locked --project cloud/runtime pytest -q cloud/runtime/tests/test_entrypoint.py
```

可选数据库集成测试需要本机 Docker：`bash cloud/scripts/test_backend_postgres.sh`。
它创建并移除临时本地 PostgreSQL 容器，不连接 RDS。

## 后续恢复部署

先审核 sandbox 配置、身份和目标仓库，更新源提交、镜像与发布基线，
再核对旧 workflow 的固定远程引用和操作参数。
`workflows/` 尚未恢复为当前仓库的发布入口。
历史步骤与验收记录在 [docs/archive/](../docs/archive/README.md)，不能直接视为现行操作手册。
