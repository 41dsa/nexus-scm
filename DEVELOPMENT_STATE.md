# 开发状态

最后更新：2026-12-20 · 负责人：Claude Code

## 当前进度

| 指标 | 值 |
|---|---|
| 任务总数 | 94 |
| 已完成 | 20（F01、F02、F03、F04、F05、F06、P01、P03、P04、P17、P21、P28、P29、P34、P54、P56、P59、P60、P61、P63） |
| 进行中 | 无（P34 已完成，待提交后进入下一项） |
| 下一项 | F07 审批与外部动作内核（或 F08/F09/P24/P55 等可开始项） |

## 已完成任务

| 任务 | 名称 | 交付 |
|---|---|---|
| F01 | 工程与契约流水线 | 前后端骨架、两份锁文件、CI 三条流水线、契约校验脚本、201 个操作类型生成与校验、Docker Compose 本地环境 |
| F02 | 数据库迁移与隔离库 | Alembic 初始迁移（88 表 + 租户行策略 + 101 触发器 + 9 函数）、实例级角色脚本、空库升级与回滚测试、跨租户反例、约束反例 |
| F03 | 企业身份与审计 | OIDC 适配与模拟提供方、GET /session、逐请求租户事务、岗位动作并集/字段交集、代理窗口、停用与撤权即时生效、拒绝审计独立落库、审计表权限收紧迁移 0002、隔离库初始化与演示数据脚本 |
| F04 | 写入、投递与后台任务 | 幂等登记（同键同文回放/异文 409/过期复用/保存点回滚）、事务性 outbox、inbox 去重、gov.job 租约与恢复、GET /jobs/{id} 与 POST /jobs/cancel |
| F05 | 前端框架与共享组件 | AppShell、主题与响应式布局、权限显隐导航、组织切换清缓存、共享列表/筛选/抽屉/状态/审批/证据/时间线/错误与空态组件、登录与自检页、路由懒加载、Playwright 三宽度截图与键盘测试 |
| P59 | 系统管理 / 用户管理 | GET /users（游标分页/筛选/摘要）、/users/sync 目录同步、/users/transfer 调岗、/users/disable 停用、/users/handover 交接；真实前端页面与 Playwright 三宽度截图；旧会话停用后立即被拒；F06 已补旧文件下载链接被拒回归 |
| F06 | 数据接入与快照服务 | 文件上传/扫描/受控下载（签名短链逐次鉴权）、批次开闭与游标推进、承诺/库存/运段/生产/订单/签收/凭证事件去重与修订规则、历史快照封存发布与重放 |
| P63 | 系统管理 / 审计日志 | GET /audits 筛选/游标分页/关联号还原、POST /audits/export 受控 CSV 导出与导出审计、删除审计拒绝并留痕；真实前端页面与 Playwright 三宽度截图 |
| P60 | 系统管理 / 角色权限 | GET /permissions、/permissions/grant 组织边界与有效期、/permissions/preview 差异与兼岗提示、/permissions/revoke 立即撤权；真实前端页面与 Playwright 三宽度截图 |
| P61 | 系统管理 / 组织架构 | GET /organizations、/organizations/create、/preview 影响预览与摘要、/move 防环与摘要漂移校验、/close 交接前置；真实前端页面与 Playwright 三宽度截图 |
| P03 | 智能工作台 / 待办中心 | GET /tasks 筛选/游标/逾期升级通知、/tasks/claim 并发仅一次成功、/tasks/transfer 保留时限、/tasks/complete 凭证校验与父事件复核；真实前端页面与 Playwright 三宽度截图 |
| P04 | 智能工作台 / 消息中心 | GET /notifications 仅本人/脱敏原单、/subscribe 渠道订阅、/read 仅本人未读减一、/retry 失败外部通知重试不改业务状态、同渠道去重累计次数；真实前端页面与 Playwright 三宽度截图 |
| P54 | 数据中心 / 数据源 | 迁移 0003 连接器状态；GET /connectors、/configure 密钥引用校验、/test 成功记录与失败不覆盖上次成功时间、/switch 停用阻断同步并保留检查点；真实前端页面与 Playwright 三宽度截图 |
| P01 | 智能工作台 / 个人工作台 | GET /workspace 按等级与剩余时限排序/未读计数/收藏视图恢复；POST /workspace/save-view；真实前端页面与 Playwright 三宽度截图 |
| P56 | 数据中心 / 主数据 | GET /master-data、/propose 映射与待审唯一校验、/review 禁止自审与生效切换及换算率历史、/disable 停用不删除；真实前端页面与 Playwright 三宽度截图 |
| P28 | 库存管理 / 库存总览 | GET /inventory 现存/冻结/预留/可用/在途分列与流水核对、POST /inventory/correct 仅生成待核实调整单；真实前端页面与 Playwright 三宽度截图 |
| P17 | 供应商管理 / 供应商列表 | GET /suppliers 唯一主体/有效供应关系/认证有效期筛选、/register 同名不同主体不合并、/export 脱敏名录 CSV；真实前端页面与 Playwright 三宽度截图 |
| P21 | 供应商管理 / 多级供应链 | GET /tiers 多级展开/共享上游/认证状态/未知上游资料不足、POST /tiers/document 待核实补录；真实前端页面与 Playwright 三宽度截图 |
| P29 | 库存管理 / 库存健康 | GET /inventory-health 覆盖天数/安全与物理缺口/效期/呆滞分类与零日耗处理；真实前端页面与 Playwright 三宽度截图 |
| P34 | 物流运输 / 运单管理 | GET /shipments 箱号/运单/运段/采购行互查、同运单多行计数为一、运输段交接；真实前端页面与 Playwright 三宽度截图 |

## 正在执行的任务

无。

## 下一项任务

**F07 审批与外部动作内核**（依赖 F04，已就绪）

验收要点：实现审批路由、授权冻结、动作发件箱及原单查询，接入执行、仓储实物、收货与放行事件。自批、过期、重复、超额均拒绝。

建议步骤：

1. `python3 task.py F07`，按需读取 `/approvals/*`、`/actions/{id}/status`、`/events/actions`、`/events/transfers`、`/events/receipts`、`/events/inspection` 契约与 `decide.*`、`logi.receipt`、`logi.transfer_event` 表。
2. 复用现有统一链路：请求上下文、`execute_idempotent`、`enqueue_outbox`、审计、租约任务；数据库触发器 `decide.guard/flow`、`logi.accept/protect_receipt/apply_transfer` 已提供底层防线，服务层需给出可读错误与状态机。
3. 必须覆盖：申请人切岗仍不能自批、审批过期/重复投票拒绝、超额投票/放行/报损拒绝、动作必须凭成功回执才能 done、仓储实物先核原动作再记账、事实收/放行不重复入账、原单查询。
4. 测试用并发/重复投递验证只产生一笔有效结果。

关键前置事实：

- 文件与签名工具：`app/core/storage.py`；演示对象存储目录默认 `runtime/object_store`。
- 演示连接器 `00000000-0000-0000-0000-000000000050`；用户管理页 `/p/59` 已接通。
- 本机联调端口：后端 8010 / 前端 5174（8000/5173 被其他项目占用）。

## 已通过的测试

| 命令 | 结果 |
|---|---|
| `python3 scripts/validate_contract.py` | 通过：201 操作、88 表、345 需求、345 测试、200 权限点 |
| `python3 task.py --check` | 通过：94 任务、63 页、345 功能与测试、201 操作、88 表、30 场景、40 质量条件 |
| `frontend: npm ci && npm run typecheck` | 通过，无错误 |
| `frontend: npm run lint` | 通过，0 error（6 条 fast-refresh 文件组织提示） |
| `frontend: npm test` | 通过，4 个文件 20 个用例 |
| `frontend: npm run build` | 通过，路由懒加载分块；主包 903.82 kB（gzip 291.45 kB），自检页独立 chunk 245.85 kB |
| `frontend: npm run verify:api` | 通过，重新生成后与提交物无差异 |
| `backend: uv sync --frozen && uv run ruff check .` | 通过，无告警 |
| `backend: uv run pytest` | 通过，139 个用例（P02 见前：F02 35 + F03 23 + F04 22 + P59 5 + F06 12 + P63 3 + P60 6 + P61 4 + P03 5 + P04 5 + P54 4 + P01 2 + P56 4 + P28 2 + P17 3 + P21 2 + P29 1 + P34 1） |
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
| O-08 | 业务页面尚未实现 | F05 仅完成框架与共享组件，63 页当前为 PagePlaceholder，由后续 P 任务逐一实现真实接口与交互 |
| O-09 | Playwright 仅覆盖 Chromium | 企业认可的其他浏览器留待 Q06 验证 |
| O-10 | 前端 lint 有 6 条 fast-refresh 提示 | 非错误；后续拆分公司常量/工具文件可消除 |
| O-11 | 文件存储与病毒扫描为本地模拟实现 | 已抽象 `LocalObjectStore` 与 `scan_bytes`，企业 S3/扫描服务就绪后替换；生产需设置 `NEXUS_FILE_SIGNING_SECRET` |
| O-12 | 连接器连通性验证为本地模拟服务 | 已抽象 MockConnectorTester，真实 ERP/WMS/MES/TMS 适配器按企业接口替换；凭据只接受密钥服务引用 |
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
