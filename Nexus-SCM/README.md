# Nexus SCM · 企业供应链智能监控系统

单仓交付：React + Vite + Ant Design 前端，FastAPI + SQLAlchemy + Alembic 后端，PostgreSQL 数据库。

## 目录

| 路径 | 内容 |
|---|---|
| `docs/` | 设计资料、OpenAPI 契约、数据库基线、开发计划与审查记录 |
| `frontend/` | 前端工程（React 19 / Vite 8 / TypeScript 5.9 / Ant Design 6） |
| `backend/` | 后端工程（Python 3.12 / FastAPI / SQLAlchemy 2.0 / Alembic） |
| `backend/app/modules/` | 业务模块：buy 供应采购、plan 供需计划、logi 仓运、risk 协作、decide 审批执行、fin 价值、ai 智能分析、gov 治理 |
| `backend/migrations/` | Alembic 迁移脚本（`sql/0001_initial.sql` 与设计基线逐行等价） |
| `backend/scripts/` | `bootstrap_roles.sql` 实例级角色、`init_db.sh` 空库初始化 |
| `scripts/` | 契约校验等工程脚本 |
| `.github/workflows/ci.yml` | 契约、后端、前端三条流水线 |

## 本地启动

### 方式一：Docker Compose（推荐）

```bash
cd Nexus-SCM
cp .env.example .env
docker compose up --build
```

首次使用需初始化数据库（隔离空库）：

```bash
cd Nexus-SCM/backend
./scripts/init_db.sh
```

- 前端：http://localhost:5173
- 后端：http://localhost:8000/api/health
- 接口文档：http://localhost:8000/api/docs
- PostgreSQL：localhost:55433，库 `nexus_scm`，账号 `nexus/nexus`
- Valkey：localhost:6380；RabbitMQ：localhost:5680；对象存储：localhost:9000（控制台 9001）

### 方式二：本机进程

```bash
# 前端
cd Nexus-SCM/frontend
nvm use            # 需要 Node 24.24.0
npm ci
npm run dev        # http://localhost:5173，/api 代理到 127.0.0.1:8000

# 后端
cd Nexus-SCM/backend
uv sync --frozen
uv run uvicorn app.main:app --reload --port 8000
```

## 常用命令

| 位置 | 命令 | 作用 |
|---|---|---|
| frontend | `npm run typecheck` | TypeScript 严格类型检查 |
| frontend | `npm run lint` | ESLint 检查 |
| frontend | `npm test` | Vitest 单元测试 |
| frontend | `npm run build` | 生产构建 |
| frontend | `npm run generate:api` | 由 `docs/Nexus-OpenAPI.json` 重新生成 `src/api/contract.d.ts` |
| frontend | `npm run verify:api` | 校验提交的生成物与契约一致 |
| frontend | `npm run verify:contract` | 校验契约与数据库基线一致 |
| backend | `uv run ruff check .` | 代码规范检查 |
| backend | `uv run pytest` | 单元测试、契约回归、数据库约束、跨租户反例、文件/事件接入与快照重放（需 PostgreSQL） |
| backend | `./scripts/init_db.sh` | 在隔离空库上建角色并执行迁移 |
| 根目录 | `python3 task.py --check --next` | 结构核对与下一项可执行任务 |
| 根目录 | `python3 scripts/validate_contract.py` | 201 操作 / 88 表 / 345 需求交叉校验 |

## 契约与代码的关系

`docs/Nexus-OpenAPI.json` 是设计契约的唯一来源。`frontend/src/api/contract.d.ts` 由该契约生成，**禁止手改**；CI 会重新生成并比对差异。后端实现必须逐字段对照契约的方法、路径、必填参数、错误响应与权限点。

## 本地模拟身份与测试账号

本地开发使用 `NEXUS_OIDC_DEV_MODE=true` 启用模拟身份提供方；生产必须关闭并配置企业 OIDC（`NEXUS_OIDC_ISSUER`、`NEXUS_OIDC_JWKS_URL`）。

先写入演示数据（全部为模拟数据）：

```bash
cd Nexus-SCM/backend
NEXUS_DATABASE_URL="postgresql+psycopg://nexus:nexus@127.0.0.1:55433/nexus_scm" \
  NEXUS_ALLOW_SEED=1 uv run python scripts/seed_demo.py
```

签发本地令牌：

```bash
uv run python scripts/dev_token.py director   # director / buyer / planner / finance / admin
```

| 账号 | 角色 | 授权组织 | 说明 |
|---|---|---|---|
| `director` | 供应链总监 | 华东工厂 | 全模块通配授权 |
| `buyer` | 采购经理 | 华东工厂 | 采购、订单、风险与待办 |
| `planner` | 计划员 | 华东工厂 | 预测、补货、库存与缺料 |
| `finance` | 财务经理 | 华东工厂 | 凭证、收益与审批投票 |
| `admin` | 系统管理员 | 华东工厂 | 用户、权限、组织、审计与流程配置 |

调用示例：

```bash
curl -H "Authorization: Bearer <token>" -H "X-Org-Id: 00000000-0000-0000-0000-000000000011" \
  http://127.0.0.1:8000/api/session
```

本地开发模式还提供 `POST /api/dev/session`（仅在 `NEXUS_OIDC_DEV_MODE=true` 时挂载，不进入 OpenAPI）：前端登录页可选择模拟账号登录并切换授权组织。

演示数据包含一个身份目录连接器 ID `00000000-0000-0000-0000-000000000050`（华东工厂），登录系统管理员后在“系统管理 / 用户管理”（`/p/59`）可用于演练同步成员。

共享组件自检页：登录后访问 `/framework-check`。前端浏览器测试（需要已启动后端与本地 PostgreSQL，后端需开启 `NEXUS_OIDC_DEV_MODE=true`）：

```bash
cd Nexus-SCM/frontend
E2E_PORT=5174 NEXUS_API_TARGET=http://127.0.0.1:8010 npx playwright test
```

## 文件与事件接入（F06）

- 文件上传通过 `POST /api/files` 获取短时签名上传地址，`POST /api/files/complete` 校验大小/摘要并对病毒扫描，扫描成功后才允许下载。
- 下载走 `GET /api/files/{file_id}/download` 获取短时签名地址；每次读取会重新校验人员状态、下载权限与扫描状态，停用或撤权后旧链接立即失效。
- 本地对象存储目录由 `NEXUS_OBJECT_STORE_DIR` 指定（默认 `runtime/object_store`），生产环境必须替换 `NEXUS_FILE_SIGNING_SECRET`。
- 外部事件统一走 `POST /api/batches/open` → `/api/events/*` → `/api/batches/close`；事件键重复返回 `duplicate`，迟到修订返回 `historic`，批次缺号/不一致返回 `blocked` 且不推进游标。

## 安全底线

- 服务端逐请求校验租户、组织、动作与字段；行策略只管租户隔离。
- 禁止自批；审批不代表执行；模拟不占库存。
- AI 只能经授权工具取证或起草，断模型可降级。
- 仅使用脱敏样本与隔离测试库，不连接生产，不在存量库重跑初始化。
