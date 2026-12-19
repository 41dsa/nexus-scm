# Nexus SCM 技术基线

2026-12-20 · 适用于 Claude Code 开发。运行时与核心库以本次安装组合为复现起点，生产前由锁文件、目标镜像和回归结果确定补丁。当前目录是开发准备资料，没有初始化业务代码。

## 工程形态

同一 Git 仓库，前端独立构建，后端按 buy、plan、logi、risk、decide、fin、ai、gov 分模块。一次需求修改可以同时提交契约、迁移、客户端和测试。Web 与 API 由同域网关提供，浏览器只调用 /api。企业登录使用现有 OIDC 身份提供方，API 校验令牌和组织，前端不接触服务凭据。

| 位置 | 采用的技术 | 锁定与验证 |
|---|---|---|
| frontend | Node 24.24.0、React 和 react-dom 19.3.1、Vite 8.4.4、TypeScript 5.9.3 | npm，提交 package-lock.json。严格模式。按路由延迟加载 |
| frontend/src/features | Ant Design 6.7.4、React Router 7.18.8、TanStack Query 5.108.9 | 表单与表格统一用 AntD。服务端分页，组织和快照入查询键。撤权清缓存 |
| frontend/src/api | openapi-typescript 7.13.0、openapi-fetch 0.17.0 | 类型来自原 OpenAPI 3.1。集中注入组织、令牌和幂等键。同意图重试不能换键 |
| backend | Python 3.12.13、FastAPI 0.168.3、Pydantic 2.14.4、SQLAlchemy 2.0.59、Alembic 1.20.1、psycopg 3.3.10 | uv 管 Python 和 uv.lock。API 使用同步数据库会话，每请求独立事务，禁止锁内等待外部系统 |
| backend/workers | Celery 5.7.0、OR-Tools 9.15.6755、LightGBM 4.7.0、NumPy 2.5.5 | 用独立依赖组和工作进程。预测走原生 train 接口。Linux 镜像预装匹配的 OpenMP 运行库 |
| 测试 | pytest 9.2.0、HTTPX 0.29.0，前端 Vitest、Testing Library、Playwright | 优先直接使用 HTTPX ASGITransport。临时样例走 TestClient 有弃用提示。前端测试库待建仓联测 |

图表选 ECharts 6，地图 MapLibre GL JS 5，关系图 G6 5。仅相关路由动态加载，瓦片来源需获授权。暂不增加第二套表格、状态框架和通用工作流编辑器。复杂编排先保存有向图并验证分支、权限与终点。

## 基础设施目标，尚未联调

| 服务 | 决定与约束 |
|---|---|
| PostgreSQL 17 + 可选 pgvector 0.8 系列 | 单写，迁移由 Alembic 管理。向量召回前后检查权限，无扩展时使用授权关键词检索。业务记录与 outbox 同事务，消费端 inbox 去重 |
| RabbitMQ 4.3 系列 + Celery | 集成、计算、AI、导出分队列。持久任务状态在 gov.job。审批与补偿由业务状态机执行，禁止依赖队列结果作为交易凭证 |
| Valkey 8 系列 | 仅缓存，故障可绕过。不得用作库存锁、授权真相或幂等账本。企业已有 Redis 可在缓存适配器后复用，二者不同时维护 |
| 企业 S3 兼容存储 | 存证据、导出和归档，对象键固定版本。下载时重新鉴权 |
| 模型网关 | 应用自有 ModelProvider 接口，HTTPX 调企业批准的推理服务。模型、向量维度和供应商按数据驻留与评测选定。Claude Code 仅为开发工具，不绑定运行时模型 |
| OCI 容器 | 本地 Compose，部署到企业现有容器平台。OpenTelemetry 接入现有日志、Prometheus 和 Grafana。生产镜像锁摘要，禁止使用浮动 latest |

上表是目标系列。现场须检查支持期、现有服务、商业许可与补丁。未验证的图形库、服务、uv 和测试工具，在首次引入时锁定精确版本。

## 首次建仓的验证顺序

1. 建立 frontend、backend、tests 与 CI。初始化 package.json 和 pyproject.toml，生成两份锁文件后，CI 在各自目录运行 npm ci、uv sync --frozen。前端约定 npm run typecheck、npm test、npm run build。后端约定 uv run pytest。上述脚本需要创建。
2. frontend 内运行 `npx --no-install openapi-typescript ../docs/Nexus-OpenAPI.json -o src/api/contract.d.ts`。提交生成物，CI 重生成后检查差异。对照 FastAPI 的方法、路径、必填字段、错误响应和权限，不自动覆盖设计契约。
3. 在隔离 PostgreSQL 建立等效初始迁移。Nexus-SCM.sql 只作空库基线，不与初始迁移重复执行。用 Nexus-Checks.sql 复核，补请求幂等登记表、授权与多连接测试。
4. 先贯通认领任务与并发冲突，再联调采购延期、库存调拨与财务复核。覆盖 100 次并发占用、10 次同意图重试、撤权和断线查单。完整范围以索引为准。
