# Frontend

React + Vite 页面。启动、测试和构建命令统一放在 [根目录 README](../README.zh-CN.md)。

- `src/App.jsx`：仪表盘、实体与年份选择、页面切换。
- `src/components/`：建筑比较、CSV 映射与上传、实体选择。
- `src/AuthGate.jsx`、`src/auth*.js`：demo 或 Cognito 登录、会话与认证请求。
- `src/api.js`：API 地址与错误分类。

本地使用 `.env.example` 的 demo 配置。仪表盘和比较通过本地 API 读取数据；
上传页面目前仍依赖云端上传服务。输入输出见 [docs/API.md](../docs/API.md)。
