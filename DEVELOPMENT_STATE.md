# 开发状态

最后更新：2026-12-20 · 负责人：Claude Code

## 当前进度

| 指标 | 值 |
|---|---|
| 任务总数 | 94 |
| 已完成 | 2（F01、F02） |
| 进行中 | 无（F02 已完成，待提交后进入 F03） |
| 下一项 | F03 企业身份与审计 |

## 已完成任务

| 任务 | 名称 | 交付 |
|---|---|---|
| F01 | 工程与契约流水线 | 前后端骨架、两份锁文件、CI 三条流水线、契约校验脚本、201 个操作类型生成与校验、Docker Compose 本地环境 |
| F02 | 数据库迁移与隔离库 | Alembic 初始迁移（88 表 + 租户行策略 + 101 触发器 + 9 函数）、实例级角色脚本、空库升级与回滚测试、跨租户反例、约束反例 |

## 正在执行的任务

无。

## 下一项任务

**F03 企业身份与审计**（依赖 F02，已就绪）

验收要点：实现 OIDC 适配、GET /session、租户事务、岗位与字段交集。两租户互不可见，拒绝审计独立落库。

建议步骤：

1. 先看 `python3 task.py F03` 的 DOM-12 要求与 `docs/REVIEW.md` 的身份条。
2. 建 `app/modules/gov/identity.py`：OIDC 令牌校验适配（真实 JWKS + 本地模拟提供方）、`GET /session` 返回 person_id / org_ids / permissions / trace。
3. 建 `app/core/tenant.py`：每请求独立事务，`SET LOCAL app.tenant_id`，租户从令牌解析，不信任前端。
4. 建 `app/core/audit.py`：审计与业务同事务落库，拒绝的操作也留痕。
5. 补 pytest：两租户互不可见、停用人员下一次请求即被拒、撤权后立即失效、拒绝也留痕。

关键前置事实：

- 行策略对超级用户不生效，应用账号 `nexus_app` 是 NOBYPASSRLS 的受限角色（`backend/scripts/bootstrap_roles.sql`）。
- 迁移 DDL 与 `docs/Nexus-SCM.sql` 逐行等价，改基线必须同步改 `backend/migrations/sql/0001_initial.sql`，否则 parity 测试会失败。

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
| `backend: uv run pytest` | 通过，35 个用例（含 88 表迁移、空库升级、回滚、跨租户反例、约束反例） |
| `backend: alembic upgrade head`（nexus_scm 库） | 通过，建 88 表，版本 `0001_initial` |
| `backend: docs/Nexus-Checks.sql` 在迁移产物上 | 通过 |
| `docker compose config` | 通过 |

## 未解决问题

| 编号 | 问题 | 处理 |
|---|---|---|
| O-01 | 企业 OIDC 身份提供方无接入凭据 | F03 先实现适配接口与本地模拟提供方，真实凭据到位后替换 |
| O-02 | ERP/WMS/MES/TMS 无真实连接条件 | F06 实现标准连接器与可替换模拟服务 |
| O-03 | 模型网关无企业推理服务地址 | F09 实现 ModelProvider 接口与模拟提供方，保留降级路径 |
| O-04 | 本机无 PostgreSQL，PostgreSQL 17 通过 Docker 提供 | 已起容器；宿主端口 5433 被其他项目占用，本项目改用 55433 |
| O-06 | 角色是实例级对象，迁移不建不删 | 已移到 `backend/scripts/bootstrap_roles.sql`，迁移只按库授权 |
| O-07 | 真实并发压测未做 | 属 Q01，迁移阶段只验证了约束与行策略的单连接行为 |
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

初始化数据库（隔离空库，一次性）：

```bash
cd Nexus-SCM/backend && ./scripts/init_db.sh
```

跑后端测试需要 PostgreSQL：

```bash
cd Nexus-SCM && docker compose up -d postgres
cd Nexus-SCM/backend && uv run pytest
```

## 工具链版本

Node 24.24.0（nvm）、npm 11.21.3、Python 3.12.13、uv 0.13.5、Docker 29.6.1、PostgreSQL 17.6（容器）、Valkey 8.1.2（容器）、RabbitMQ 4.1.4（容器）。

## 恢复开发所需的信息

1. 读本文件与 `Nexus-SCM/CLAUDE.md`。
2. 跑 `cd Nexus-SCM && python3 task.py --check --next` 取真实可执行项，不要凭记忆排序。
3. 用 `python3 task.py <编号>` 取关联需求，`python3 docs/AI开发/extract.py --api <路径>` / `--table <表名>` 取契约细节，避免通读全量设计。
4. 契约以 `docs/Nexus-OpenAPI.json`（201 操作）和 `docs/Nexus-SCM.sql`（88 表）为准；`frontend/src/api/contract.d.ts` 为生成物，禁止手改。
5. 每完成一项任务：更新 `docs/PLAN.md` 对应复选框并追加交付记录行、更新本文件、创建本地 Git 提交，并推送到 origin/main。
6. 未达验收标准不得勾选完成；测试失败必须修复，不得删测试或降标准。
