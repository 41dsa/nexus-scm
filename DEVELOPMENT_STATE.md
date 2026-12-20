# 开发状态

最后更新：2026-12-20 · 负责人：Claude Code

## 当前进度

| 指标 | 值 |
|---|---|
| 任务总数 | 94 |
| 已完成 | 38（F01、F02、F03、F04、F05、F06、F07、F08、F09、P01、P03、P04、P08、P11、P14、P17、P21、P24、P27、P28、P29、P30、P33、P34、P35、P43、P44、P47、P48、P50、P51、P53、P54、P55、P56、P59、P60、P61、P63） |
| 进行中 | 无（P55 已完成，待提交后进入下一项） |
| 下一项 | P05 供应链控制塔 / 全球地图（另有 P10/P36/P45/P57/P62/P09/P13/P22/P32/P06/P31 可开始） |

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
| F07 | 审批与外部动作内核 | 审批路由精确匹配与重叠/缺失阻断、封存快照授权冻结、禁止自批与重复/跳步/过期/摘要冲突表决、撤回与驳回、审批通过生成逐行动作发件箱、执行前库存与可行性复验、幂等执行与并发单次发送、外部回执状态归一与查证原单、仓储实物流/收货/质检累计上限、冲正与凭证补交 |
| F08 | 计算与指标框架 | 版本化计算输入摘要与依据冻结、截止时刻有效单位换算、快照锁定汇率与缺汇率显式失败、工厂日历与节假日/时区工作分钟、spawn 隔离子进程求解/预测（确定性/超时/取消/异常回传）、固定输入复算摘要一致、缺值不当零的指标比例/不适用与观察持久化 |
| F09 | AI 网关与审计 | 模型适配与模拟提供方、工具白名单与字段级参数校验、服务端上下文注入与受限字段递归脱敏、写工具审批核验、知识检索组织/审核/有效期授权与引用复核失效、提示注入阻断、费用/令牌/步骤/工具/时限熔断、断模降级与熔断恢复、ai.run/tool_call/cite 与 gov.audit 留痕 |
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
| P08 | 供应链控制塔 / 指标分析 | OTIF 口径/签收来源/到期范围/排除条件、多行整单齐套与分批签收集齐套时刻、目标偏差百分点、跨期趋势与口径可比性及变动日期、分母明细含到期未签收订单、无到期订单不适用不报满分；真实页面与 Playwright 三宽度截图 |
| P14 | 风险监控 / 预警规则 | 阈值/方向/包含关系/滞回区与恢复值校验、发布前强制历史回放、去重命中与已裁定误报、连续命中合并追加证据、恢复复发关联前案、发布/停用/回退历史与旧版自动停止；真实页面与 Playwright 三宽度截图 |
| P24 | 采购与订单 / 订单履约 | 订单头去重笔数与客户筛选、去重风险数量并集与未交量封顶、部分取消调整、报告币种与指定汇率日折算、缺当日汇率保留原币且不给不完整合计、金额字段脱敏；真实页面与 Playwright 三宽度截图 |
| P44 | AI 中心 / 智能体管理 | 目录职责/责任组织/允许工具/启停状态、成功失败与失败率/费用趋势、手动运行授权只读工具与预算熔断、停用与定时触发阻断、在途与已发动作保留对账；真实页面与 Playwright 三宽度截图 |
| P47 | AI 中心 / 企业知识库 | 文档录入与分片、审核通过才入索引/禁止自审、驳回与到期续期、同源新修订替代、撤回后退出检索且历史引用失效、组织/权限隔离与过滤分页；迁移 0004；真实页面与 Playwright 三宽度截图 |
| P50 | 业务价值 / 效率分析 | 可比任务组工时对比、人工与等待时间分开、共同趋势修正前后差值、单位分钟差×完成量÷60折算释放工时、单位耗时不变不产生节省与负改善如实保留、不折算现金；真实页面与 Playwright 三宽度截图 |
| P51 | 业务价值 / 成本收益 | 费用基线冻结、凭证分摊净额上限、登记/复核人分离、仅直接节省可分摊、负差额保留、全额冲销关联原分摊并恢复余额；金额字段权限、组织隔离与过滤分页；真实页面与 Playwright 三宽度截图 |
| P11 | 风险监控 / 事件中心 | 负责人+状态/等级/关键字组合筛选、按等级与截止日稳定排序分页、批量指派逐条校验版本/状态/权限并列出跳过原因、更新负责人与协同任务、授权 CSV 导出含快照元数据与公式转义；真实页面与 Playwright 三宽度截图 |
| P27 | 采购与订单 / 订单详情 | 按订单行承诺与里程碑、快照内工单/物料/需求时间依赖、分批签收累计有效量按交付量封顶、部分签收仅减未交量余量计入履约风险且 100 签收 65 余 35 不齐套、逾期取消保留原承诺与考核依据；真实页面与 Playwright 三宽度截图 |
| P30 | 库存管理 / 需求预测 | 冻结训练截止日与异常订单标记排除、基准与情景双保留及增幅调整、人工修订独立留痕与版本冲突、WAPE 回测不使用未来样本与零分母不适用、新品无样本类比/人工录入提示；迁移 0005 与真实页面/Playwright 三宽度截图 |
| P33 | 物流运输 / 运输地图 | 计划线路与实际轨迹分离、快照截点过滤未来里程碑、定位过期只显示最后定位及时间不虚构当前位置、无定位仅计划线路、序号/时间断点无信号区间、迟到旧消息不回退、离线 SVG 地图与节点时间线；真实页面与 Playwright 三宽度截图 |
| P35 | 物流运输 / 运输详情 | 发生时间排序时间线、ETA 修订历史与更新来源、快照截点回退、签收冻结预测并触发到货对账任务/通知、联系承运人创建带运单号核验任务与站内通知、晚到位置只补历史不回退签收；迁移 0006 与真实页面/Playwright 三宽度截图 |
| P43 | AI 中心 / AI助手 | 授权库存/风险/根因/收益/物流/ETA 工具取证、知识引用与注入阻断、证据数值冲突差异、事实假设分列、上下文显式更新重鉴权、工具/模型不可用降级与原始明细入口、审批前运营简报草稿、回答下载保留来源；迁移 0007 与真实页面/Playwright 三宽度截图 |
| P48 | AI 中心 / 运行日志 | 关联号追踪步骤耗时/费用/错误、工具参数双重脱敏、只读步骤重放生成关联新运行且不重复写入、写/敏感参数步骤禁止重放、证据导出含模型标识与人工修订；迁移 0008 与真实页面/Playwright 三宽度截图 |
| P53 | 业务价值 / ROI分析 | 一次性/持续投入不重复汇总、确认直接节省进入 ROI 且估算独立、负收益保留、回收期按逐月净现金流、零投入与负现金流边界、多币种快照汇率与缺汇率不完整、兑现率/情景投入隔离试算；真实页面与 Playwright 三宽度截图 |
| P55 | 数据中心 / 数据接入 | 模板列映射、逐行重复/未知单位/外键/负数预校验、新增/更新/冲突/拒绝差异、同文件返回原批次、提交前复核目标修订号与快照（并发变更/新增/删除 409 零写入）、错误文件整批拒绝、提交写库存并追加 raw_event；迁移 0009 与真实页面/Playwright 三宽度截图 |

## 正在执行的任务

无。

## 下一项任务

**P05 供应链控制塔 / 全球地图**（依赖 F05 P08，已就绪）

验收要点：以 `python3 task.py P05` 输出为准；可复用 P33 离线 SVG 地图与 P11 事件数据、P24 订单敞口口径。

建议步骤：

1. `python3 task.py P05`，按需读取全球地图相关契约与 `logi.site`、`gov.snapshot`、`risk.*` 等表及 docs/DESIGN_SYSTEM.md / 原型。
2. 实现节点经纬度地图、风险/在途/库存等叠加层与区域筛选；无坐标节点与空数据明确提示。
3. 补后端测试与 Playwright 三宽度截图到 `docs/evidence/P05/`。

关键前置事实：

- 离线地图参考：`app/modules/gov/tracking.py`、`frontend/src/pages/TrackingPage.tsx`；迁移 head：`0009_import_batch`。
- 本机联调端口：后端 8010 / 前端 5174（8000/5173 被其他项目占用）。

## 已通过的测试

| 命令 | 结果 |
|---|---|
| `python3 scripts/validate_contract.py` | 通过：201 操作、88 表、345 需求、345 测试、200 权限点 |
| `python3 task.py --check` | 通过：94 任务、63 页、345 功能与测试、201 操作、88 表、30 场景、40 质量条件 |
| `frontend: npm ci && npm run typecheck` | 通过，无错误 |
| `frontend: npm run lint` | 通过，0 error（11 条 fast-refresh 文件组织提示） |
| `frontend: npm test` | 通过，4 个文件 20 个用例 |
| `frontend: npm run build` | 通过，路由懒加载分块；主包 908.61 kB（gzip 292.73 kB） |
| `frontend: npm run verify:api` | 通过，重新生成后与提交物无差异 |
| `backend: uv sync --frozen && uv run ruff check .` | 通过，无告警 |
| `backend: uv run pytest` | 通过，217 个用例（F02 35 + F03 23 + F04 22 + P59 5 + F06 12 + F07 10 + F08 6 + F09 10 + P08 6 + P11 3 + P14 4 + P24 4 + P27 3 + P30 3 + P33 3 + P35 3 + P43 3 + P44 3 + P47 3 + P48 3 + P50 2 + P51 3 + P53 3 + P55 3 + P63 3 + P60 6 + P61 4 + P03 5 + P04 5 + P54 4 + P01 2 + P56 4 + P28 2 + P17 3 + P21 2 + P29 1 + P34 1） |
| `backend: alembic upgrade head`（nexus_scm 库） | 通过，建 88 表，版本推进到 `0003_connector_state` |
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
docker compose up --build          # 前端 5173 / 后端 8000 / PG 55433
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
