# 开发状态

最后更新：2026-12-20 · 负责人：Claude Code

## 当前进度

| 指标 | 值 |
|---|---|
| 任务总数 | 94 |
| 已完成 | 1（F01） |
| 进行中 | 无（F01 已完成，待提交后进入 F02） |
| 下一项 | F02 数据库迁移与隔离库 |

## 已完成任务

| 任务 | 名称 | 交付 |
|---|---|---|
| F01 | 工程与契约流水线 | 前后端骨架、两份锁文件、CI 三条流水线、契约校验脚本、201 个操作类型生成与校验、Docker Compose 本地环境 |

## 正在执行的任务

无。

## 下一项任务

**F02 数据库迁移与隔离库**（依赖 F01，已就绪）

验收要点：导入等效初始迁移，88 表与租户策略齐全。空库升级、回滚测试和跨租户反例通过。

建议步骤：

1. 起 `docker compose up -d postgres`（或本机 PostgreSQL 17），建立隔离库 `nexus_scm_test`。
2. 用 Alembic 写初始迁移，与 `docs/Nexus-SCM.sql` 等效但不重复执行基线。
3. 执行 `docs/Nexus-Checks.sql` 复核触发器与约束。
4. 用 pytest 覆盖：空库升级、回滚、跨租户写入被行策略拒绝。

## 已通过的测试

| 命令 | 结果 |
|---|---|
| `python3 scripts/validate_contract.py` | 通过：201 操作、88 表、345 需求、345 测试、200 权限点 |
| `python3 task.py --check` | 通过：94 任务、63 页、345 功能与测试、201 操作、88 表、30 场景、40 质量条件 |
| `frontend: npm ci && npm run typecheck` | 通过，无错误 |
| `frontend: npm run lint` | 通过，无告警 |
| `frontend: npm test` | 通过，3 个文件 9 个用例 |
| `frontend: npm run build` | 通过，产物 434.32 kB（gzip 143.12 kB） |
| `frontend: npm run verify:api` | 通过，重新生成后与提交物无差异 |
| `backend: uv sync --frozen && uv run ruff check .` | 通过，无告警 |
| `backend: uv run pytest` | 通过，5 个用例 |
| `docker compose config` | 通过 |

## 未解决问题

| 编号 | 问题 | 处理 |
|---|---|---|
| O-01 | 企业 OIDC 身份提供方无接入凭据 | F03 先实现适配接口与本地模拟提供方，真实凭据到位后替换 |
| O-02 | ERP/WMS/MES/TMS 无真实连接条件 | F06 实现标准连接器与可替换模拟服务 |
| O-03 | 模型网关无企业推理服务地址 | F09 实现 ModelProvider 接口与模拟提供方，保留降级路径 |
| O-04 | 本机无 PostgreSQL，PostgreSQL 17 通过 Docker 提供 | F02 起容器建隔离库，不在宿主机装数据库 |
| O-05 | D01–D05 业务口径待企业确认 | 按 REVIEW.md，真实自动写入保持关闭 |

## 环境启动方式

```bash
cd Nexus-SCM
cp .env.example .env
docker compose up --build          # 前端 5173 / 后端 8000 / PG 5433
```

本机进程：

```bash
cd Nexus-SCM/frontend && nvm use && npm ci && npm run dev
cd Nexus-SCM/backend && uv sync --frozen && uv run uvicorn app.main:app --reload
```

## 工具链版本

Node 24.24.0（nvm）、npm 11.21.3、Python 3.12.13、uv 0.13.5、Docker 29.6.1、PostgreSQL 17.6（容器）、Valkey 8.1.2（容器）、RabbitMQ 4.1.4（容器）。

## 恢复开发所需的信息

1. 读本文件与 `Nexus-SCM/CLAUDE.md`。
2. 跑 `cd Nexus-SCM && python3 task.py --check --next` 取真实可执行项，不要凭记忆排序。
3. 用 `python3 task.py <编号>` 取关联需求，`python3 docs/AI开发/extract.py --api <路径>` / `--table <表名>` 取契约细节，避免通读全量设计。
4. 契约以 `docs/Nexus-OpenAPI.json`（201 操作）和 `docs/Nexus-SCM.sql`（88 表）为准；`frontend/src/api/contract.d.ts` 为生成物，禁止手改。
5. 每完成一项任务：更新 `docs/PLAN.md` 对应复选框并追加交付记录行、更新本文件、创建本地 Git 提交。
6. 未达验收标准不得勾选完成；测试失败必须修复，不得删测试或降标准。
