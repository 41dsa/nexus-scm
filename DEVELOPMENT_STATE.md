# 开发状态

最后更新：2026-12-20 · 负责人：Claude Code

## 当前进度

| 指标 | 值 |
|---|---|
| 任务总数 | 94 |
| 已完成 | 4（F01、F02、F03、F04） |
| 进行中 | 无（F04 已完成，待提交后进入 F05） |
| 下一项 | F05 前端框架与共享组件（完成后解锁全部页面任务） |

## 已完成任务

| 任务 | 名称 | 交付 |
|---|---|---|
| F01 | 工程与契约流水线 | 前后端骨架、两份锁文件、CI 三条流水线、契约校验脚本、201 个操作类型生成与校验、Docker Compose 本地环境 |
| F02 | 数据库迁移与隔离库 | Alembic 初始迁移（88 表 + 租户行策略 + 101 触发器 + 9 函数）、实例级角色脚本、空库升级与回滚测试、跨租户反例、约束反例 |
| F03 | 企业身份与审计 | OIDC 适配与模拟提供方、GET /session、逐请求租户事务、岗位动作并集/字段交集、代理窗口、停用与撤权即时生效、拒绝审计独立落库、审计表权限收紧迁移 0002、隔离库初始化与演示数据脚本 |
| F04 | 写入、投递与后台任务 | 幂等登记（同键同文回放/异文 409/过期复用/保存点回滚）、事务性 outbox、inbox 去重、gov.job 租约与恢复、GET /jobs/{id} 与 POST /jobs/cancel |

## 正在执行的任务

无。

## 下一项任务

**F05 前端框架与共享组件**（依赖 F01，已就绪）

验收要点：接入主题、导航、列表、抽屉、错误处理和授权请求客户端。提交三种宽度截图及键盘测试。

建议步骤：

1. `python3 task.py F05`，读 `docs/DESIGN_SYSTEM.md`、`docs/design/preview.html`、`docs/Nexus-SCM.html` 信息架构与 `docs/design/theme.ts`/`nexus.css`。
2. 已具备：`frontend/src/design/{theme.ts,nexus.css}`、`frontend/src/api/client.ts`（授权+幂等注入，但当前 `post` 仍需显式 `idempotencyKey`）、`frontend/src/api/contract.d.ts`、Vitest/Testing Library/Playwright 依赖。
3. 实现 AppShell（组织切换清缓存、撤销权限菜单隐藏、深链 API 复验）、PageHeader、FilterBar、DataTable（服务端分页、稳定 id、窄屏卡片）、DetailDrawer、StatusTag、ApprovalPanel、EvidencePanel、Timeline、错误处理（401/403/404/409/422/202 超时与 Retry-After）。
4. 用 Playwright 在 1440/1280/390 宽度截图并做键盘（Tab/Enter/Escape）与无横向溢出检查；控制台零错误。
5. 把截图与测试证据写入 docs/PLAN.md 交付记录。

关键前置事实：

- 前端契约生成物 `src/api/contract.d.ts` 禁止手改；`npm run verify:api` 做一致校验。
- 后端可用：`cd Nexus-SCM/backend && uv run uvicorn app.main:app --reload`；本地模拟身份 `NEXUS_OIDC_DEV_MODE=true`，令牌脚本 `scripts/dev_token.py`。
- 后端运行需 PostgreSQL：`cd Nexus-SCM && docker compose up -d postgres`。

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
| `backend: uv run pytest` | 通过，80 个用例（F02 35 例 + F03 23 例 + F04 22 例） |
| `backend: alembic upgrade head`（nexus_scm 库） | 通过，建 88 表，版本推进到 `0002_audit_privileges` |
| 本地冒烟：`GET /api/session`（模拟身份 + nexus_app） | 200 返回 person/orgs/permissions/trace；越权组织 403 |
| `backend: docs/Nexus-Checks.sql` 在迁移产物上 | 通过 |
| `docker compose config` | 通过 |

## 未解决问题

| 编号 | 问题 | 处理 |
|---|---|---|
| O-01 | 企业 OIDC 身份提供方无接入凭据 | F03 已实现 `OidcProvider`（JWKS + RS256/ES256 校验）与本地模拟提供方；配置 `NEXUS_OIDC_ISSUER`/`NEXUS_OIDC_JWKS_URL` 并关闭 `NEXUS_OIDC_DEV_MODE` 即切换真实提供方 |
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
