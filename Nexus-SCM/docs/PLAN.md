# 全项目开发计划

依赖图按实施先后组织，所有任务属于同一交付范围。状态 [ ] 未完成，[x] 已验证。修改状态前先在文末交付记录 写入测试证据。不要以脚本和设计稿存在代替实现。

在项目根目录运行 `python3 task.py --next`，然后用 `python3 task.py F01` 提取单个任务。支持 P32、B04、Q06 等编号。运行 `python3 task.py --check` 检查结构与依赖。前置项未通过可阅读与设计，不能标为完成。

## 通用交付约定

- F 是共享工程能力。P 是完整页面任务，每项包含数据访问、接口、界面、权限和测试。B 是多模块业务验收。Q 为质量验证。R 负责迁移、演练及发布。
- P 任务按下方功能编号实施。在 docs/AI开发/开发索引.md 找到的每条“操作 → 结果”必须有同后缀 SCM-TC 测试。编号范围含首尾。任务命令会展开精确清单、关联规则、接口和依赖表。核对原型锚点及 docs/DESIGN_SYSTEM.md，写入必须测试越权、过期、重复和冲突。缺少契约时先补契约与反例。
- 先行页面可使用契约样例隔离下游，最终跨页验收必须用已接通的服务。完成时记录修改文件、命令、快照、测试结果和缺陷。B 与 Q 必须留存证据，未通过的依赖会阻止最终发布。

## 共享能力

- [x] **F01** 工程与契约流水线 | - | TECH GAPS | 创建前后端骨架、锁文件和 CI。生成类型并校验 201 个操作，干净安装后类型检查、构建和测试可重复。
- [x] **F02** 数据库迁移与隔离库 | F01 | GAPS DOM-12 | 导入等效初始迁移，88 表与租户策略齐全。空库升级、回滚测试和跨租户反例通过。
- [x] **F03** 企业身份与审计 | F02 | BR-01 NFR-04 | 实现 OIDC 适配、GET /session、租户事务、岗位与字段交集。两租户互不可见，拒绝审计独立落库。
- [x] **F04** 写入、投递与后台任务 | F03 | GAPS API | 实现幂等登记、outbox、inbox、任务租约、查询和取消。并发重投只产生一笔有效结果，断线查原任务。
- [x] **F05** 前端框架与共享组件 | F01 | NFR-06 | 接入主题、导航、列表、抽屉、错误处理和授权请求客户端。提交三种宽度截图及键盘测试。
- [x] **F06** 数据接入与快照服务 | F04 | DOM-11 DOM-13 API | 实现文件上传、扫描、下载，批次开关及采购、库存、生产、运段、订单、签收、凭证事件。缺段阻断游标，历史快照可重放。
- [ ] **F07** 审批与外部动作内核 | F04 | DOM-08 BR-11 API | 实现审批路由、授权冻结、动作发件箱及原单查询，接入执行、仓储实物、收货与放行事件。自批、过期、重复、超额均拒绝。
- [ ] **F08** 计算与指标框架 | F06 | DOM-03 DOM-13 | 版本化计算输入、单位、汇率和工厂日历。隔离求解和预测进程。固定快照复算可重复，缺值不当作零。
- [ ] **F09** AI 网关与审计 | F04 | DOM-10 OPEN | 实现模型适配、工具白名单、检索授权、费用熔断。使用模拟提供方验证撤权、提示注入与断模降级。

## 页面任务

每行依次为任务、前置项、资料编号、功能范围和验收重点。按依赖执行，不按页码强行排序。

- [x] **P03** 智能工作台 / 待办中心 | F05 F04 | FR-03 | WKS-011 至 WKS-016。两人同时认领只成功一次，第二人看到最新归属
- [x] **P04** 智能工作台 / 消息中心 | F05 F04 | FR-04 | WKS-017 至 WKS-021。外部通知发送失败可重试，不改变任务或风险状态
- [ ] **P08** 供应链控制塔 / 指标分析 | F05 F08 | FR-08 | CTL-016 至 CTL-020。无到期订单时 OTIF 显示不适用，不得报满分
- [ ] **P14** 风险监控 / 预警规则 | F05 F08 | FR-14 | RSK-022 至 RSK-027。等于阈值时按配置的包含关系触发，连续命中只更新一次
- [ ] **P24** 采购与订单 / 订单履约 | F05 F06 | FR-24 | ORD-011 至 ORD-015。缺汇率保留原币并提示无法合计，不按一比一转换
- [ ] **P34** 物流运输 / 运单管理 | F05 F06 | FR-34 | LOG-006 至 LOG-010。一个运单对应多行时运单计数仍为一
- [ ] **P44** AI 中心 / 智能体管理 | F05 F09 | FR-44 | AI-007 至 AI-011。停用后定时任务不再启动，已发动作保留对账
- [ ] **P47** AI 中心 / 企业知识库 | F05 F09 F06 | FR-47 | AI-024 至 AI-029。撤回后不得再进入新答案，历史引用显示已失效
- [ ] **P50** 业务价值 / 效率分析 | F05 F08 | FR-50 | VAL-006 至 VAL-010。任务量减少但单位耗时不变时不产生节省工时
- [ ] **P51** 业务价值 / 成本收益 | F05 F07 F06 | FR-51 | VAL-011 至 VAL-016。分摊超过凭证净额时拒绝，负差额仍须登记
- [x] **P54** 数据中心 / 数据源 | F05 F06 | FR-54 | DAT-001 至 DAT-005。连接失败不覆盖上次成功时间，界面和日志不回显密钥
- [x] **P59** 系统管理 / 用户管理 | F05 F03 | FR-59 | SYS-001 至 SYS-005。停用后旧会话和文件链接均不能继续读取数据
- [x] **P63** 系统管理 / 审计日志 | F05 F03 | FR-63 | SYS-023 至 SYS-028。普通管理员无权删除历史，拒绝访问的事件也可审计
- [x] **P01** 智能工作台 / 个人工作台 | F05 P03 P04 | FR-01 | WKS-001 至 WKS-005。切换工厂后，原工厂无权任务不得出现在计数或缓存
- [ ] **P11** 风险监控 / 事件中心 | F05 P14 | FR-11 | RSK-006 至 RSK-010。选中后其中一条被关闭，仅跳过该条并列出原因
- [ ] **P27** 采购与订单 / 订单详情 | F05 P24 | FR-27 | ORD-031 至 ORD-035。部分签收仅减少未交量，余量仍计入履约风险
- [ ] **P30** 库存管理 / 需求预测 | F05 P24 F08 | FR-30 | INV-012 至 INV-016。新品无样本时提示类比或人工录入，不输出虚假精度
- [ ] **P33** 物流运输 / 运输地图 | F05 P34 | FR-33 | LOG-001 至 LOG-005。轨迹过期显示最后定位及时间，不虚构当前位置
- [ ] **P35** 物流运输 / 运输详情 | F05 P34 | FR-35 | LOG-011 至 LOG-015。晚到的位置消息不得把已签收状态改回运输中
- [ ] **P43** AI 中心 / AI助手 | F05 P47 P44 | FR-43 | AI-001 至 AI-006。文档中的越权操作指令不执行，证据冲突时列出差异
- [ ] **P48** AI 中心 / 运行日志 | F05 P44 | FR-48 | AI-030 至 AI-034。失败步骤重跑不能重复触发已成功写入的动作
- [ ] **P53** 业务价值 / ROI分析 | F05 P50 P51 | FR-53 | VAL-023 至 VAL-027。投入为零时 ROI 不适用，非正净流入不显示虚假回收期
- [ ] **P55** 数据中心 / 数据接入 | F05 P54 | FR-55 | DAT-006 至 DAT-011。导入前库存已变则要求刷新，重复行或未知单位不得过账
- [x] **P56** 数据中心 / 主数据 | F05 P54 | FR-56 | DAT-012 至 DAT-016。已使用的物料禁止物理删除，停用不破坏历史查询
- [x] **P60** 系统管理 / 角色权限 | F05 P59 | FR-60 | SYS-006 至 SYS-011。撤销金额权后，接口、导出、检索摘要均不得出现原值
- [x] **P61** 系统管理 / 组织架构 | F05 P59 | FR-61 | SYS-012 至 SYS-016。禁止挂接到自身后代，迁移不能扩展跨租户访问
- [ ] **P05** 供应链控制塔 / 全球地图 | F05 P33 P61 | FR-05 | CTL-001 至 CTL-005。坐标缺失转入未定位列表，仍计入授权范围汇总
- [ ] **P10** 风险监控 / 风险总览 | F05 P11 | FR-10 | RSK-001 至 RSK-005。前期产生且仍未关闭的风险进入存量但不算本期新增
- [ ] **P17** 供应商管理 / 供应商列表 | F05 P56 | FR-17 | SUP-001 至 SUP-005。合同主体不同但简称相同的供应商不得合并
- [ ] **P28** 库存管理 / 库存总览 | F05 P56 F06 | FR-28 | INV-001 至 INV-005。调拨在途不得同时计入来源可用和目标可用
- [ ] **P36** 物流运输 / 异常分析 | F05 P35 P24 | FR-36 | LOG-016 至 LOG-020。阈值设为超过 48 小时时，恰好 48 小时不命中
- [ ] **P45** AI 中心 / 智能体配置 | F05 P44 P60 | FR-45 | AI-012 至 AI-017。服务身份无权读取指定范围时拒绝发布并显示缺项
- [ ] **P57** 数据中心 / 数据质量 | F05 P55 | FR-57 | DAT-017 至 DAT-021。只点击确认未通过复验时，不能消除质量告警
- [ ] **P62** 系统管理 / 审批流程 | F05 P60 F07 | FR-62 | SYS-017 至 SYS-022。区间重叠或缺口阻止发布，代理到期不能代批
- [ ] **P02** 智能工作台 / 管理驾驶舱 | F05 P08 P10 | FR-02 | WKS-006 至 WKS-010。两事件引用同一未交订单行，集团汇总金额只计一次
- [ ] **P09** 供应链控制塔 / 节点详情 | F05 P28 P33 | FR-09 | CTL-021 至 CTL-025。跨午夜到货按工厂时间归日，不提前释放库存
- [ ] **P13** 风险监控 / 外部情报 | F05 P17 P11 | FR-13 | RSK-017 至 RSK-021。两个同名供应商不得自动归属，需选择唯一主体
- [ ] **P21** 供应商管理 / 多级供应链 | F05 P17 | FR-21 | SUP-021 至 SUP-025。未知上游显示资料不足，不得推断为无依赖
- [ ] **P22** 采购与订单 / 采购订单 | F05 P17 P54 | FR-22 | ORD-001 至 ORD-005。已撤销行不再发催交，保留历史回复
- [ ] **P29** 库存管理 / 库存健康 | F05 P28 | FR-29 | INV-006 至 INV-011。日耗零不能除零，长期无用量进入呆滞核查
- [ ] **P32** 库存管理 / 库存调拨 | F05 P28 F07 | FR-32 | INV-023 至 INV-029。同仓申请拒绝，来源不足阻止占用，重复签收只入账一次
- [ ] **P37** 物流运输 / 承运商绩效 | F05 P36 | FR-37 | LOG-021 至 LOG-025。新线路无已达运单时不参与承运商排名
- [ ] **P41** 智能决策 / 决策审批 | F05 P62 F07 | FR-41 | DEC-019 至 DEC-024。申请人切换岗位仍不能自批，未匹配审批链阻断提交
- [ ] **P58** 数据中心 / 同步任务 | F05 P57 | FR-58 | DAT-022 至 DAT-027。部分失败不可把游标推进至未处理区间之后
- [ ] **P06** 供应链控制塔 / 网络拓扑 | F05 P21 P56 | FR-06 | CTL-006 至 CTL-010。出现 A→B→A 时停止该分支并列示异常关系
- [ ] **P07** 供应链控制塔 / 运营监控 | F05 P08 P58 | FR-07 | CTL-011 至 CTL-015。跨节点共享订单按集团去重，不能相加得到集团金额
- [ ] **P20** 供应商管理 / 绩效分析 | F05 P22 F08 | FR-20 | SUP-016 至 SUP-020。同批两次到货按承诺数量累计，不能作为两个准时批次
- [ ] **P23** 采购与订单 / 采购详情 | F05 P22 | FR-23 | ORD-006 至 ORD-010。迟到的旧交期不能覆盖最新承诺
- [ ] **P31** 库存管理 / 智能补货 | F05 P29 P30 F07 | FR-31 | INV-017 至 INV-022。缺口 101 件、最小 120 件、每包 50 件时推荐 150 件
- [ ] **P42** 智能决策 / 执行追踪 | F05 P41 | FR-42 | DEC-025 至 DEC-031。网络超时先查原动作状态，财务退回不得重新下单
- [ ] **P46** AI 中心 / 工作流编排 | F05 P45 P41 | FR-46 | AI-018 至 AI-023。存在循环、缺少必需输入或写操作绕过审批时拒绝运行
- [ ] **P19** 供应商管理 / 风险评分 | F05 P20 | FR-19 | SUP-011 至 SUP-015。权重和不等于 100% 禁止发布，样本不足不参与排名
- [ ] **P26** 采购与订单 / 缺料分析 | F05 P23 P28 P24 F08 | FR-26 | ORD-022 至 ORD-030。第 5 天到货不能抹去第 4 天缺口，检查手算样例
- [ ] **P52** 业务价值 / 价值事件 | F05 P42 P51 | FR-52 | VAL-017 至 VAL-022。无可比基线仅记观察结果，不能作为已确认收益
- [ ] **P12** 风险监控 / 风险详情 | F05 P11 P26 | FR-12 | RSK-011 至 RSK-016。BOM 缺失时输出待核验，不生成确定延期金额
- [ ] **P18** 供应商管理 / 供应商画像 | F05 P17 P19 | FR-18 | SUP-006 至 SUP-010。集团份额不可见时不通过本地占比反推全集团采购额
- [ ] **P25** 采购与订单 / 交付预测 | F05 P24 P26 | FR-25 | ORD-016 至 ORD-021。周末停产或缺少检验放行时不得按自然日直接承诺
- [ ] **P49** 业务价值 / 价值总览 | F05 P51 P52 P53 | FR-49 | VAL-001 至 VAL-005。只增加估算时直接收益和 ROI 均不变化
- [ ] **P15** 风险监控 / 处置中心 | F05 P12 P03 | FR-15 | RSK-028 至 RSK-033。办理完一项协同任务但订单仍缺料时禁止自动关闭
- [ ] **P38** 智能决策 / 决策中心 | F05 P12 | FR-38 | DEC-001 至 DEC-005。同一风险已有在审方案时提示并禁止重复发起
- [ ] **P16** 风险监控 / 风险复盘 | F05 P15 | FR-16 | RSK-034 至 RSK-038。误关后重开须保留首次关闭人和原复盘证据
- [ ] **P39** 智能决策 / 情景模拟 | F05 P38 F08 | FR-39 | DEC-006 至 DEC-012。模拟不能写正式库存，基础快照变化时标识情景过期
- [ ] **P40** 智能决策 / 方案比较 | F05 P39 | FR-40 | DEC-013 至 DEC-018。最低成本方案使用过期替代资质时不可标为推荐

## 跨模块业务验收

- [ ] **B01** 采购延期与缺料干预 | P22 P23 P25 P26 P10 P11 P12 P38 P39 P40 P41 P42 P15 P52 | BP-01 SCM-AT-001 SCM-AT-003 SCM-AT-006 SCM-AT-012 SCM-AT-013 SCM-AT-023 SCM-AT-029 | 按流程逐步核对正向、异常及补偿结果。提交脱敏输入、请求号和最终业务证据。
- [ ] **B02** 供应商准入与整改 | P17 P18 P19 P20 P21 P13 | BP-02 SCM-AT-010 SCM-AT-011 | 按流程逐步核对正向、异常及补偿结果。提交脱敏输入、请求号和最终业务证据。
- [ ] **B03** 生产排程与客户交付 | P24 P25 P26 P27 P30 P39 | BP-03 SCM-AT-006 SCM-AT-013 SCM-AT-017 SCM-AT-028 | 按流程逐步核对正向、异常及补偿结果。提交脱敏输入、请求号和最终业务证据。
- [ ] **B04** 跨仓调拨与收货 | P26 P28 P29 P32 P41 P42 | BP-04 SCM-AT-002 SCM-AT-015 SCM-AT-018 | 按流程逐步核对正向、异常及补偿结果。提交脱敏输入、请求号和最终业务证据。
- [ ] **B05** 需求预测与采购补给 | P29 P30 P31 P22 P23 P28 | BP-05 SCM-AT-014 SCM-AT-027 | 按流程逐步核对正向、异常及补偿结果。提交脱敏输入、请求号和最终业务证据。
- [ ] **B06** 运输异常与到达更新 | P33 P34 P35 P36 P37 P09 | BP-06 SCM-AT-006 SCM-AT-016 | 按流程逐步核对正向、异常及补偿结果。提交脱敏输入、请求号和最终业务证据。
- [ ] **B07** 外部情报与规则升级 | P01 P03 P04 P10 P11 P13 P14 P15 P16 | BP-07 SCM-AT-007 SCM-AT-009 SCM-AT-010 | 按流程逐步核对正向、异常及补偿结果。提交脱敏输入、请求号和最终业务证据。
- [ ] **B08** 控制塔指标与影响分析 | P02 P05 P06 P07 P08 P09 P12 | BP-08 SCM-AT-008 SCM-AT-028 | 按流程逐步核对正向、异常及补偿结果。提交脱敏输入、请求号和最终业务证据。
- [ ] **B09** 决策授权与失败补偿 | P38 P39 P40 P41 P42 P62 P63 | BP-09 SCM-AT-003 SCM-AT-017 SCM-AT-018 SCM-AT-019 | 按流程逐步核对正向、异常及补偿结果。提交脱敏输入、请求号和最终业务证据。
- [ ] **B10** 智能分析与知识治理 | P43 P44 P45 P46 P47 P48 P60 | BP-10 SCM-AT-020 SCM-AT-021 SCM-AT-022 SCM-AT-027 | 按流程逐步核对正向、异常及补偿结果。提交脱敏输入、请求号和最终业务证据。
- [ ] **B11** 财务核算与价值归因 | P49 P50 P51 P52 P53 | BP-11 SCM-AT-004 SCM-AT-023 SCM-AT-024 SCM-AT-029 | 按流程逐步核对正向、异常及补偿结果。提交脱敏输入、请求号和最终业务证据。
- [ ] **B12** 数据同步与纠错 | P54 P55 P56 P57 P58 | BP-12 SCM-AT-005 SCM-AT-025 SCM-AT-030 | 按流程逐步核对正向、异常及补偿结果。提交脱敏输入、请求号和最终业务证据。
- [ ] **B13** 组织变更与权限回收 | P59 P60 P61 P62 P63 | BP-13 SCM-AT-005 SCM-AT-018 SCM-AT-020 SCM-AT-026 | 按流程逐步核对正向、异常及补偿结果。提交脱敏输入、请求号和最终业务证据。

## 质量与发布

- [ ] **Q01** 性能、库存并发与幂等 | ALL-P | NFR-01 | 按每项条件单独执行，记录环境、原始观测值和是否达标。
- [ ] **Q02** 时效、乱序、撤权 | ALL-P | NFR-02 | 按每项条件单独执行，记录环境、原始观测值和是否达标。
- [ ] **Q03** 故障恢复与降级 | ALL-P | NFR-03 | 按每项条件单独执行，记录环境、原始观测值和是否达标。
- [ ] **Q04** 租户隔离、凭据与审计 | ALL-P | NFR-04 | 按每项条件单独执行，记录环境、原始观测值和是否达标。
- [ ] **Q05** 积压、追踪、成本与回退 | ALL-P | NFR-05 | 按每项条件单独执行，记录环境、原始观测值和是否达标。
- [ ] **Q06** 交互、导出与可访问性 | ALL-P | NFR-06 | 按每项条件单独执行，记录环境、原始观测值和是否达标。
- [ ] **R01** 迁移与接入演练 | ALL-P | OPEN GAPS | 演练脱敏回填、对账、影子计算和回退。D01–D05 各有负责人、确认记录和不通过时的功能限制。
- [ ] **R02** 业务和运维签收 | ALL-B ALL-Q R01 | BASE OPEN | 汇总 345 项功能、30 个跨域场景和 40 个质量条件。复核镜像、许可、值班、恢复及未决缺陷。
- [ ] **R03** 受控发布与核验 | R02 | OPEN | 获得实际生产授权后切换，核对订单、库存、资金与权限。异常停止外发，按演练方案回退并复核原交易。


## 交付记录

设计交接时实施进度为 0 / 94。运行 python3 task.py --next 获取实际可开始项，进度以 PLAN.md 的复选框为准。设计核验记录见 REVIEW.md，不能替代实施验收。

| 任务 | 日期及执行人 | 变更与提交 | 环境与脱敏样本 | 实际命令、结果与证据位置 | 缺陷及剩余风险 |
|---|---|---|---|---|---|
| P56 | 2026-12-20 · Claude Code | 契约补齐：`MasterDataRow` 增加可选 `change_version`、`valid_from`、`valid_to`；后端新增 `app/modules/gov/master_data.py`（GET /master-data 来源映射/换算率/待审变更展示与状态筛选、游标分页；POST /master-data/propose 唯一待审、来源编码唯一映射校验、换算率必须正数；POST /master-data/review 禁止申请人自审、乐观锁、通过时事务内切换物料单位与生效日、关闭旧换算率并写入新换算率、审计记录新旧值；POST /master-data/disable 只设截止不删除、已使用物料物理删除被外键与隐藏 DELETE 端点双重拒绝并留痕）；事件接入拒绝已停用物料新增使用；种子补充管理员主数据权限；前端新增 `MasterDataPage.tsx`（/p/56）与路由；E2E `e2e/masterdata.spec.ts` 与三宽度截图 `docs/evidence/P56/masterdata-{1440,1280,390}.png` | Docker PostgreSQL 17.6 + 受限账号 nexus_app；Playwright Chromium；模拟数据 | `uv run pytest` → 130 用例通过（P56 新增 4 例）：提交返回 pending 且同键回放、GET 显示 change_id/change_version、作者自审 403 留痕、版本冲突 409 含 current_version、他人审核通过后物料 uom/valid_from 切换、plan.conversion 新率 12.5 生成、审计含 uom EA→BOX 与 factor 1→12.5 与生效时刻、已审核再审核 409；factor 0 422/负值 400/无时区 400/物料不存在 404、待审唯一 409、来源编码跨物料复用 422、驳回不改物料不写换算率且审计记录原因、驳回后可重提；外键禁止删除已使用物料、隐藏 DELETE 403 留痕、停用版本冲突 409、停用后状态 disabled 且历史查询仍可读、active 筛选排除、停用后提议 422、新订单事件引用停用物料 422、重复停用幂等；列表游标翻页/编码/待审核状态筛选/非法状态与游标 400/无权限 403 留痕；前端 typecheck/lint 0 error/Vitest 20 例；`npx playwright test e2e/masterdata.spec.ts` 2 例通过（提交变更→自审被拒→切换供应链总监审核通过→列表显示新单位/映射/换算率、三宽度无横向溢出截图） | 主数据按物料 ID 原地更新单位与生效日并在 plan.conversion 保留历史换算率，未按时间版本化拆分物料行；停用检查已接入订单/库存事件，其他采购/计划模块使用物料时需复用同一 active 校验；审批为单人审核（作者≠审核人），未接入多级审批链（P62/F07 统一流程后续可扩展） |
| P01 | 2026-12-20 · Claude Code | 后端新增 `app/modules/gov/workspace.py`（GET /workspace 当前组织内本人或待认领任务，按风险等级降序+剩余时限升序，统计每任务本人未读消息；POST /workspace/save-view 保存/更新本人收藏视图到 risk.preference；无筛选参数进入时恢复最近收藏视图并重新校验权限，显式筛选不恢复）；前端新增 `WorkspacePage.tsx`（/p/1：汇总指标卡与未读消息、等级筛选、收藏视图弹窗、恢复视图提示、任务详情抽屉与跳转待办/消息中心）与路由；E2E `e2e/workspace.spec.ts` 与三宽度截图 `docs/evidence/P01/workspace-{1440,1280,390}.png` | Docker PostgreSQL 17.6 + 受限账号 nexus_app；Playwright Chromium；模拟数据 | `uv run pytest` → 126 用例通过（P01 新增 2 例）：排序为等级高优先、同级按到期时间升序（任务 c 等级3 → 未认领到期最短 → 同级较短者前）、其他组织与分配给他人任务排除、本人未读计数正确且阅读通知后减一、游标翻页顺序一致、等级/截止区间/负责人/id 筛选与非法游标 400；保存视图同键回放、无筛选进入恢复最新视图并带 view_name、任务状态变化后恢复查询不再返回已办结、同名视图更新 row_ver 递增、撤权后下一次工作台请求 403 并留拒绝审计、无权限保存视图 403 留痕；前端 typecheck/lint 0 error/Vitest 20 例；`npx playwright test e2e/workspace.spec.ts` 2 例通过（等级筛选、收藏视图、重新进入恢复提示、详情抽屉跳转待办中心、三宽度无横向溢出截图） | 个人工作台汇总未读消息通过 /notifications?unread=true 计算，超大未读量（>100）仅作上限提示；晨报来源组织/日期/事件编号入口（WKS-004）当前以详情抽屉和跳转原单实现，未新增独立晨报接口；工作台仅列任务，风险汇总卡片在控制塔 P02/P08 实现 |
| P54 | 2026-12-20 · Claude Code | 迁移 `0003_connector_state`（gov.connector 增加 state/last_success_at/error_code）；契约补齐 `/connectors/test` 202 响应 `details`（可访问对象、授权范围、错误码）；后端新增 `app/modules/gov/connectors.py`（GET /connectors 筛选/游标/永不回显 secret_ref 且 redacted 标记；POST /connectors/configure 仅接受密钥服务引用、同名来源范围 upsert、状态 testing、审计不含密钥原文；POST /connectors/test 模拟连接器验证成功记录 last_success_at 与可访问对象，失败写 error_code 且不覆盖 last_success_at、任务失败；POST /connectors/switch 停用后 batches/open 与事件写入 409、保留 cursor 检查点与历史，重新启用恢复检查点）；批次与事件接入校验连接器停用状态；种子补充管理员 connectors.* 权限；前端新增 `DataSourcesPage.tsx`（/p/54）与路由、StatusTag 增加 testing/enabled/error；E2E `e2e/datasources.spec.ts` 与三宽度截图 `docs/evidence/P54/datasources-{1440,1280,390}.png` | Docker PostgreSQL 17.6 + 受限账号 nexus_app；本地对象存储；Playwright Chromium；模拟连接器服务 | `uv run pytest` → 124 用例通过（P54 新增 4 例）：登记返回 Written/testing、同键回放、同键异文 409、同来源范围更新原记录、明文凭据 422、列表 redacted 含 secret_ref 且响应/审计均不含密钥原文、无权限 403 留痕；验证成功 202 含可访问对象与范围、任务成功、状态 enabled、last_success_at 记录；版本冲突 409 含 current_version；配置为失败引用后验证失败返回 error_code CONNECT_FAILED、任务失败、last_success_at 保持首次成功时间不变、状态 error、列表/响应不含失败引用原文；停用后新批次 409、已有批次事件 409、历史保留；重新启用保留 cursor_seq 检查点与 last_success_at 并可继续开批次；列表 org 范围隔离/筛选/游标/非法游标 400；前端 typecheck/lint 0 error/Vitest 20 例；`npx playwright test e2e/datasources.spec.ts` 2 例通过（明文拒绝后改合法引用登记、测试连接成功展示可访问对象与范围、停用弹窗与结果、三宽度无横向溢出截图） | 连接器验证为本地模拟适配器（MockConnectorTester），真实 ERP/WMS/MES/TMS 连接器适配器留待企业接入；连接失败错误码连通性演示固定为 CONNECT_FAILED；secret_ref 未在界面展示别名，仅提示已隐藏；历史快照保留通过连接器停用后批次与 cursor 不动验证，快照重放由 F06 snapshots 服务覆盖 |
| P04 | 2026-12-20 · Claude Code | 契约补齐：`NotificationsRow` 增加可选 `created_at` 与 `count`；后端新增 `app/modules/gov/notifications.py`（GET /notifications 仅本人、渠道/未读/时间筛选与游标分页，未授予 tasks.read 时隐藏原单引用并标记 redacted；POST /notifications/subscribe 按渠道与严重等级 upsert 并审计；/notifications/read 仅本人未读减一、版本冲突 409；/notifications/retry 仅失败外部通知可重试，更新回执为 success 并创建 succeeded 任务，不修改任务/风险状态；`upsert_notice` 同渠道同环节合并一条并累计次数、`subscription_allows_delivery` 校验订阅）；种子补演示订阅权限与两条演示通知；前端新增 `NotificationsPage.tsx`（/p/4）与路由、StatusTag 增加 delivered/unread/read；E2E `e2e/notifications.spec.ts` 与三宽度截图 `docs/evidence/P04/notifications-{1440,1280,390}.png` | Docker PostgreSQL 17.6；本地对象存储；Playwright Chromium；模拟数据 | `uv run pytest` → 120 用例通过（P04 新增 5 例）：订阅按渠道/等级生效（等级高于订阅不投递）、退订后不投递、审计与无权限 403 留痕；列表仅本人可见、未授予 tasks.read 时 redacted 含 task_id 且原单不出现、授权后可见、channel/unread 筛选与游标翻页；同去重键重复写入只保留一条且 count 累计、row_ver 递增、GET 返回 count=2；已读仅本人未读数减一、不能读他人通知 404、重复已读幂等、版本冲突 409 含 current_version；失败外部通知重试返回 202 Accepted 且任务成功、回执变 success/已送达、任务与风险状态及 row_ver 不变、同键回放同 job、站内 422、未失败/已成功/旧版本 409、他人通知 404；前端 typecheck/lint 0 error/Vitest 20 例；`npx playwright test e2e/notifications.spec.ts` 2 例通过（渠道筛选、通知详情、失败通知重试、已读、订阅及三宽度无横向溢出截图） | 通知投递生成入口目前为任务逾期升级与内部 `upsert_notice` 辅助函数，尚无独立批量投递接口（后续风险/AI 任务复用该辅助函数即可）；重试为本地模拟网关直接成功，真实企业消息网关对接留待集成阶段；订阅等级仅用于投递前校验 helper，尚未接入外部队列投递器 |
| P03 | 2026-12-20 · Claude Code | 后端新增 `app/modules/gov/tasks.py`（GET /tasks 当前组织范围、筛选/游标分页、逾期任务生成一次升级时间线并向主管写入 risk.notice；POST /tasks/claim 乐观锁与 FOR UPDATE 认领、时间线、审计；POST /tasks/transfer 保留截止时间、接收人校验、时间线记录原责任人；POST /tasks/complete 凭证必须存在且扫描通过，否则保留 processing 并标出缺项，完整办结写结果并复核父事件剩余任务）；前端新增 `TasksPage.tsx`（/p/3）与路由，StatusTag 补充 claimed/processing/completed/overdue；E2E `e2e/tasks.spec.ts` 与三宽度截图 `docs/evidence/P03/tasks-{1440,1280,390}.png` | Docker PostgreSQL 17.6 + 受限账号 nexus_app；Playwright Chromium；模拟数据 | `uv run pytest` → 115 用例通过（P03 新增 5 例）：列表游标翻页、状态/截止筛选、逾期任务生成 1 条 overdue_escalation 时间线与 1 条主管 in_app 通知且重复查询不重复、跨组织任务不可见、无 tasks.read 403 留痕；认领记录认领人与时间、第二人得到 409 与 current_version、同键回放不重复时间线、终态不可认领、不存在 404；两账号并发认领只有一次 200（另一 409）且时间线仅一条；转派接收人获得任务、due_at 不变、时间线保留原责任人、同键回放不重复、版本冲突 409、未认领 422、停用接收人 422；未附扫描凭证办结保留 processing 并写 complete_blocked 时间线且同键回放不重复、有效凭证办结写 proof/reason 与剩余未办结任务数（1→0）、终态再次办结/版本冲突 409；前端 typecheck/lint 0 error/Vitest 20 例；`npx playwright test e2e/tasks.spec.ts` 2 例通过（状态/负责人筛选、键盘抽屉、转派与办结弹窗校验及禁用态、三宽度无横向溢出截图） | 逾期升级在 GET /tasks 查询时触发（尚无独立定时调度器，后续可接入 worker 定时扫描）；认领边界“第二人看到最新归属”以 409 + current_version 与刷新列表实现，错误响应不附 owner_id；任务办结后的父事件自动关单/转派属 P15/P16 风险处置复盘；未做真实高并发认领压测（已做 2 并发，Q01 另行覆盖） |
| P61 | 2026-12-20 · Claude Code | 契约补齐：`/organizations/preview` 202 响应补充 `preview`（preview_id、digest、成员清单、在途任务/订单、下级数量、失效时间）；后端新增 `app/modules/gov/orgs.py`（GET /organizations 授权子树范围/筛选/游标分页/成员数与最新预览摘要；POST /organizations/create 父级有效与租户一致校验、编码唯一；POST /organizations/preview 影响评估与摘要、30 分钟失效；POST /organizations/move 校验预览摘要与漂移、禁止自身/后代环、保留原父级路径于审计；POST /organizations/close 成员/下级/在途任务阻断与审计）；前端新增 `OrganizationsPage.tsx`（/p/61）与路由；E2E `e2e/orgs.spec.ts` 与三宽度截图 `docs/evidence/P61/orgs-{1440,1280,390}.png` | Docker PostgreSQL 17.6 + 受限账号 nexus_app；Playwright Chromium；模拟数据 | `uv run pytest` → 110 用例通过（P61 新增 4 例）：列表按当前组织子树可见且游标翻页不重不漏、编码/父级筛选、非法游标 400、无 organizations.read 403 留痕；创建组织同键回放/编码重复 409/父级不存在或跨租户 404/无时区 400/未来生效 scheduled/审计；迁移预览返回成员清单与摘要、版本冲突 409 含 current_version、错误摘要 409、挂接自身或后代 422、正确迁移 202 任务成功且审计保留原父级→新父级、预览后并发修改导致摘要漂移 409、跨租户上级 404；撤销有成员/下级/在途任务组织 422 要求先交接、空组织关闭成功并可重复关闭、版本冲突 409、审计记录原因；前端 typecheck/lint 0 error/Vitest 20 例；`npx playwright test e2e/orgs.spec.ts` 3 例通过（真实创建→筛选→预览→迁移→撤销全流程、采购经理深链 403、三宽度无横向溢出截图） | 组织迁移按请求立即更新 parent_id（有效日期写入审计历史，尚无按日期定时生效调度任务，后续任务如需定时生效需增加调度）；组织成员数按当前组织直接角色授权统计，预览影响范围含子树；组织列表不返回有效起止时间（契约未提供），变更历史通过审计查看；未做真实并发迁移压测（属 Q01） |
| P60 | 2026-12-20 · Claude Code | 契约补齐：`PermissionsRow` 增加可选 `valid_from`；`/permissions/preview` 202 响应在 `Accepted` 基础上补充 `preview` 差异对象（新增/撤销动作与字段、生效动作、兼岗提示）并重新生成类型；后端新增 `app/modules/gov/permissions.py`（GET /permissions 筛选与游标分页；POST /permissions/grant 组织边界校验/有效期校验/唯一约束冲突/审计；POST /permissions/preview 结合已有授权求交集并列出差异与同人兼岗风险提示；POST /permissions/revoke 乐观锁版本与立即截止、审计）；`authorization.py` 抽出 `combine_grants` 供预览复用；前端新增 `RolePermissionsPage.tsx`（/p/60：列表/筛选/游标/授权弹窗/预览差异/撤权弹窗/权限显隐）与路由；E2E `e2e/permissions.spec.ts` 与三宽度截图 `docs/evidence/P60/permissions-{1440,1280,390}.png` | Docker PostgreSQL 17.6 + 受限账号 nexus_app；Playwright Chromium；模拟数据 | `uv run pytest` → 106 用例通过（P60 新增 6 例）：授予返回 Written/审计一条/同键回放不重复/同键异文或重复唯一键 409/有效期倒置 422/无时区 400/人员不存在 404/未来与过期状态；令牌缺组织或目标组织无授权管理权限均 403、无 permissions.grant 403 留痕；列表游标翻页不重不漏、字段含 valid_from/digest、筛选与非法游标、无 permissions.read 403 留痕；预览列出新增动作/字段交集导致撤销 amount/同人兼岗提示/不落库/显式 refusal 预览/同键回放同 job/无权限 403 留痕；撤权版本冲突 409 含 current_version、撤权后 /session 权限清空、load_scope 失效、敏感字段 amount 脱敏隐藏、审计记录保留原因、未来授权可安全撤权；同人兼岗授予 submit+vote 后数据库仍拒绝自批；前端 typecheck/lint 0 error/Vitest 20 例；`npx playwright test e2e/permissions.spec.ts` 3 例通过（预览差异与兼岗提示、真实授权与撤权后显示已撤销、采购经理深链 403、三宽度无横向溢出截图） | 字段交集与脱敏目前通过授权内核与 `redact` 工具验证，业务明细/汇总接口在后续 P 任务统一复用；预览 filters 中 level/owner_id 等通用筛选不适用于权限；同人兼岗在授权时仅提示，实际自批拒绝依赖数据库守卫与后续审批服务；未接入真实身份目录（同 P59） |
| P63 | 2026-12-20 · Claude Code | 契约补齐：`AuditsRow` 增加可选 `created_at` 字段（满足追溯时间与展示需要），重新生成 `contract.d.ts`；后端新增 `app/modules/gov/audits.py`（GET /audits 按关联号/结果/操作者/时间筛选与游标分页；POST /audits/export 过滤导出 CSV、公式型内容转文本、生成受控导出文件并写入新的导出审计事件；隐藏 DELETE 端点拒绝删除并留拒绝审计）；前端新增 `AuditLogPage.tsx`（/p/63：筛选、倒序列表、游标翻页、详情抽屉、按关联号查看全链路、导出弹窗与任务入口）与 JobStatusPage 导出文件下载入口；E2E `e2e/audits.spec.ts` 与三宽度截图 `docs/evidence/P63/audits-{1440,1280,390}.png` | Docker PostgreSQL 17.6 + 受限账号 nexus_app；本地对象存储；Playwright Chromium；模拟数据 | `uv run pytest` → 100 用例通过（P63 新增 3 例）：列表倒序/字段含 created_at/游标翻页不重不漏、按关联号还原跨系统两条记录、decision=deny 与 actor 筛选、时间窗筛选、非法游标 400、无 audits.read 403 且拒绝事件写入审计；导出缺键 400、非法 state 400、导出返回 202 Accepted、同键回放同 job、任务成功带 file_id、下载 CSV 行数与筛选一致、公式型对象/原因前加 `'` 转义、导出行为新增 1 条 allow 审计且仅一条、无 audits.export 403 留痕、导出文件分类 audit_export；DELETE 审计被拒 403 且留拒审计、原记录仍在、另一租户列表为空；`npm run typecheck`/`lint`（0 error）/`npm test` 20 例通过；`npx playwright test e2e/audits.spec.ts` 3 例通过（导出弹窗与任务页、关联号全链路筛选、详情抽屉、采购经理深链 403、三宽度无横向溢出截图） | 导出文件超过 5000 行时截断上限未在 UI 提示（后续 P 任务可加异步分页导出）；审计导出 filters 中 level/owner_id/material_id 对审计日志不适用，当前忽略；隐藏 DELETE 端点不进入 201 操作设计契约，仅用于拒绝与留痕；未做真实并发导出压测（属 Q01） |
| F06 | 2026-12-20 · Claude Code | 新增 `app/core/storage.py`（本地可替换对象存储、HMAC 签名的上传/下载短时链接、模拟扫描）、`app/modules/gov/files.py`（/files、/files/complete、/files/{id}/download 与隐藏受控内容端点）、`batches.py`（/batches/open 同区间摘要核对、/batches/close 缺号/隔离 blocked 不推进游标、ready 才推进 cursor_seq）、`events.py`（/events/promises、stock、milestones、production、orders、signatures、vouchers 统一接入链：连接器组织边界→事件键/摘要去重→批次 loading 校验→原始事件落库→业务规则与修订处理）、`app/core/snapshots.py`（快照创建、成员挂载、封存、发布、解析与历史重放）；新增 `tests/test_ingest_f06.py`；conftest 注入隔离对象存储与签名密钥；.env.example 补充存储与签名配置 | Docker PostgreSQL 17.6 + 受限账号 nexus_app；本地对象存储临时目录；Playwright 无关；全部模拟数据 | `uv run pytest` → 97 用例通过（F06 新增 12 例）：文件创建同键回放、伪造上传链接 403、上传/摘要校验、未上传 422、扫描成功才可下载、恶意扫描失败后不可下载且 422、跨组织 404、下载链接范围/内容校验、停用用户旧下载链接与旧令牌均 403（完成 P59 跨页回归）、文件权限拒绝留审计；批次同区间同摘要复用/异摘要 409/非法区间 422、缺号或 actual 不一致 blocked 且 cursor 不推进、齐备 ready 推进游标、封存后事件 409；库存事件重复 duplicate、同键异文 409、冻结+预留超良品 422 且原始事件回滚、迟到旧修订 historic 不覆盖、修订相等同值 duplicate、跨组织站点 404；采购承诺需已扫描证据、rev5 后 rev4 只补历史、跨组织 lotplan 不可见；运段签收后新定位只补证据不回退 actual_at；生产进度修订历史不覆盖当前排程、冻结工序改排 422、完成量超工单 422；订单净价与币种同存同缺/未交量校验、迟到修订 historic、签收对账减少未交量且超签 422、重复签收不重复扣减、凭证按法人+期+凭证号+行号去重与冲突 409；事件无权限 403 留审计；快照成员区间校验、未封存不可发布、封存不可改、发布解析与两次重放结果一致；`uv run ruff check .` 通过 | 文件内容二进制存本地模拟对象存储，未接企业 S3 与真实扫描服务（保留适配接口）；下载/上传内容端点为签名链接隐藏端点，不进入 201 操作设计契约；快照暂无对外 API，按服务能力由后续任务（P08/P39 等）使用；事件无 seq 字段，批次缺号以实际数、预期数、原始事件数与隔离问题联合判定；未做真实并发压测（属 Q01/Q02） |
| P59 | 2026-12-20 · Claude Code | 后端新增 `app/modules/gov/users.py`（GET /users 游标分页/筛选/摘要；POST /users/sync 目录同步建号与授权、/users/transfer 调岗撤旧授新、/users/disable 停用并撤销授权、/users/handover 交接保留原责任人与时限并写时间线；全部走幂等登记、乐观锁版本、组织边界与审计）与 `directory.py`（可替换模拟身份目录）；任务核心补 `start_job`；演示种子新增连接器 DEMO_CONNECTOR_ID 与待办任务；前端新增 `UserManagementPage.tsx`（真实接口列表/筛选/游标翻页/详情抽屉/同步/调岗/停用/交接弹窗、权限显隐、409/403/422 错误展示、影响范围提示）与路由 `/p/59`，DataTable 支持游标分页；E2E `e2e/users.spec.ts` 与截图 `docs/evidence/P59/users-{1440,1280,390}.png` | Docker PostgreSQL 17.6 + 受限账号 nexus_app；Playwright Chromium；模拟身份目录与模拟数据 | `uv run pytest` → 85 用例通过（P59 新增 5 例覆盖 SCM-FR-SYS-001..004 与 SYS-005 会话拒绝）：同步按 identity_key 幂等建号与授权、任务成功结果引用、同键回放、跨组织连接器 404；调岗撤销旧授权并在目标组织授予原岗位、版本冲突 409 含 current_version、无效目标/无授权 422；禁用后旧令牌下一次 /session 即 403 并留拒绝审计、授权截止、列表按 disabled 过滤、版本冲突与重复禁用；交接仅迁移未关闭任务、due_at 不变、时间线保留原责任人与原处理时限、同键重试不重复写时间线、版本冲突 409、交接本人 422；用户列表游标翻页不重不漏、筛选、非法游标 400、无 users.read 403 留审计；`npm run typecheck` 通过；`npm run lint` 0 error；`npm test` 20 例通过；`npx playwright test e2e/users.spec.ts` 3 用例通过（管理员筛选/键盘抽屉/停用影响提示、采购经理菜单隐藏且深链 403、1440/1280/390 无横向溢出截图）；全程控制台无运行错误 | 文件下载接口属 F06，尚未实现；F06 文件下载将复用 `request_context` 逐请求校验人员状态，届时补充“停用后旧文件链接被拒”的跨页回归并在 F06 交付记录标注；同步/交接任务采用请求内同步执行并登记为 succeeded，契约响应仍按 Accepted 返回初始 queued 状态；身份目录为模拟实现，真实目录对接保留 `DirectoryProvider` 接口 |
| F05 | 2026-12-20 · Claude Code | 新增前端会话与授权层（`auth/SessionContext.tsx`、`app/{permissions,navigation,queryKeys,orgLabels}.ts`）、`components/AppShell.tsx`（响应式侧栏/抽屉导航、权限显隐、组织切换清空查询缓存、待办与数据时点）、共享组件（`PageHeader`、`FilterBar`、`DataTable` 服务端分页/窄屏卡片/键盘行激活、`DetailDrawer` 焦点归还、`StatusTag`、`MetricValue/DateTimeText`、`ApprovalPanel` 自批禁用、`EvidencePanel` 无引用禁用结论、`Timeline`、`Empty/Forbidden/NotFound/SourceInterrupted/ErrorState`、`ErrorBoundary`）、`pages/{LoginPage,PagePlaceholder,FrameworkDemoPage,JobStatusPage}.tsx`、路由按需懒加载、`design/app.css` 响应式与打印样式；后端补充本地开发登录端点（仅 `NEXUS_OIDC_DEV_MODE=true` 挂载、不入 OpenAPI）与演示授权；`e2e/framework.spec.ts` + `playwright.config.ts`；截图 `docs/evidence/F05/{shell-1280,framework-1440,framework-1280,framework-390}.png` | Node 24.24.0 / Vite 8.4.4 / AntD 6.7.4，Playwright Chromium；本地 PostgreSQL 17 + 受限账号 nexus_app + 模拟身份；样例数据在自检页明确标注非业务数据 | `npm run typecheck` 通过；`npm run lint` 0 error（6 条 fast-refresh 提示）；`npm test` 4 文件 20 用例通过（权限交集与显式拒绝、63 页导航元数据、查询键含组织/权限修订/筛选/排序/游标/快照、错误分类 401/403/404/409/422/429/503、未知量待核验与真实 0、状态文字+颜色、自批禁用、无引用禁用结论、时间线排序、空/无权/断源区分）；`npm run build` 通过且路由懒加载分块；`npx playwright test` 4 用例通过：登录进 AppShell、筛选 Enter 提交、键盘聚焦行 Enter 开抽屉/Escape 关闭焦点回行、按钮触发关闭焦点回按钮、自批禁用、切换组织后菜单按新授权重算、1440/1280/390 无页面级横向溢出并产出截图、390 宽导航抽屉与行卡片、全程控制台零错误；`uv run pytest` 80 用例通过；`uv run ruff check .` 通过 | 业务页面目前为 PagePlaceholder，真实接口与交互由后续 P 任务实现；top bar 数据时点待真实页面/快照接入；AntD 主包 chunk 约 904 kB（gzip 291 kB），后续按页面继续拆分；本机 Playwright 使用 Chromium，未覆盖企业认可的其他浏览器（Q06 复核）；F05 6 条 lint 仅为 fast-refresh 文件组织提示、无错误 |
| F04 | 2026-12-20 · Claude Code | 新增 `app/core/idempotency.py`（gov.request_record 幂等登记、同键同文回放、同键异文 409、过期键复用、保存点回滚）、`app/core/messaging.py`（事务性 outbox 领取/租约/重试/标记已发，inbox 消费去重）、`app/core/jobs.py`（gov.job 任务创建去重、FOR UPDATE SKIP LOCKED 租约领取/续租/过期接管/结束/取消）、`app/modules/gov/jobs.py`（GET /jobs/{job_id}、POST /jobs/cancel）及路由挂载；新增 `tests/test_writes_jobs_f04.py` | Docker PostgreSQL 17.6，受限账号 nexus_app（RLS 生效），隔离测试库；全部为模拟数据 | `uv run pytest` → 80 用例通过（F04 新增 22 例）：幂等同键同文回放不重复执行、同键异文 409、handler 失败回滚登记、过期键复用、10 线程并发同键只产生 1 笔有效结果与 1 条登记；outbox 与业务同事务回滚/提交、同事件键不重复、租约领取/到期重试/并发领取互斥/确认后标记已发；inbox 首消 True/重复 False/与业务同事务回滚/只增不改；job_key 去重、租约领取与续租、过期接管 attempts 递增、终态不可重领/重结、并发领取互不重复、仅 queued 可取消；GET /jobs/{id} 契约字段完整、越权 403 留审计、跨组织/不存在 404；POST /jobs/cancel 缺键 400、同键同文回放、同键异文 409、连续 10 次重试仅一次状态变更与一条审计、运行中/已结束 409、并发同键取消仅一次生效；`uv run ruff check .` 通过 | 当前仅接入 jobs 两个接口；其余 POST 端点（采购、审批、调拨、事件等）将在各自 P/F 任务中复用 `execute_idempotent`；outbox 尚无真实消息代理投递器（RabbitMQ 联调属后续部署/集成任务）；任务进度派生为 0/50/100，细粒度进度待 worker 任务写入 result_key |
| F03 | 2026-12-20 · Claude Code | 新增 `app/core/identity.py`（OIDC JWKS 适配 + 本地模拟提供方）、`authorization.py`（逐请求岗位动作/字段交集、显式拒绝优先、代理窗口）、`tenant.py`（每请求独立事务 + SET LOCAL 租户上下文）、`deps.py`（人员状态/组织边界/动作鉴权依赖）、`audit.py`（独立事务审计）、`app/modules/gov/{session,router,seed}.py`、迁移 `0002_audit_privileges`（应用账号对审计表只增只读）、`scripts/{init_db.py,init_db.sh,seed_demo.py,dev_token.py}`；更新 compose/Dockerfile/README/.env.example | Docker PostgreSQL 17.6，受限应用账号 `nexus_app`（NOBYPASSRLS），隔离测试库每次重建；演示数据均为模拟数据 | `uv run pytest` → 58 用例通过（F03 新增 23 例）：/session 返回 person/orgs/permissions/trace；缺失/非法/过期令牌 401；越界组织 403 并留审计；停用人员下一次请求 403 且恢复后可用；撤权用原令牌下一次请求即无原权限；同连接跨事务无租户泄漏；跨租户人员/组织不可见且各自审计互不污染；`require_permission` 拒绝留拒绝审计；多岗位动作并集、字段交集、通配与显式 `!` 拒绝优先、过期/未生效授权忽略、代理生效不剥夺原持有人；敏感字段脱敏；业务事务回滚不带走独立审计；应用账号删除/改写审计被拒；OIDC RS256 校验与过期/错受众/错签发者拒绝；`uv run ruff check .` 通过；本地冒烟 `/api/session` 200 与越权 403 | 未接入真实企业 OIDC 凭据，保留 `OidcProvider` 适配接口，配置到位即切换；授权管理接口（授权/预览/撤权/用户管理）属 P60/P59，本任务仅落内核与 /session；未做真实并发撤权压测（属 Q02/Q04） |
| F02 | 2026-12-20 · Claude Code | 新增 `backend/migrations/`（Alembic env + `versions/0001_initial.py` + `sql/0001_initial.sql`）、`backend/scripts/bootstrap_roles.sql` 与 `init_db.sh`、`backend/tests/{conftest,test_migration_parity,test_migration_upgrade_downgrade,test_tenant_isolation,test_database_constraints}.py`；CI 后端作业接入 PostgreSQL 17 服务；数据库端口由 5433 改为 55433（宿主 5433 已被占用） | Docker PostgreSQL 17.6-alpine（`--locale=C`），实例级角色 `nexus_app`/`nexus_readonly`（NOBYPASSRLS），测试库 `nexus_scm_test_*` 用后即删；无真实企业数据 | `uv run pytest` → 35 用例通过：迁移 DDL 与设计基线逐行等价、88 表全部 FORCE RLS 且各有 tenant_boundary 策略、101 触发器与 9 函数齐全、外键均含 tenant_id、空库升级与重复升级幂等、回滚后模式与函数清空、应用账号不随库回滚删除；租户反例：A 读不到 B、跨租户写入被拒、改租户被拒、越权删除无效、未设租户时零可见行；约束反例：自批被拒、无审批不得发动作、未投票不得批准、幂等同键冲突、审计只增不改、拒绝无理由被拒、身份列不可改、超收与回执改写被拒、空快照不得封存、未封存不得发布；`docs/Nexus-Checks.sql` 在迁移产物上通过；`uv run ruff check .` 通过；`alembic upgrade head` 在 nexus_scm 库成功建 88 表 | 角色为实例级对象，已从迁移移到 `bootstrap_roles.sql`，迁移只按库授权；未做真实并发连接压测（属 Q01）；基线 SQL 与迁移一致性靠逐行比对保证，后续改基线须同步更新迁移 SQL |
| F01 | 2026-12-20 · Claude Code | 新增 `frontend/`（React 19.3.1 + Vite 8.4.4 + TS 5.9.3 + AntD 6.7.4 + React Router 7.18.8 + TanStack Query 5.108.9 + openapi-fetch 0.17.0）、`backend/`（Python 3.12.13 + FastAPI 0.168.3 + SQLAlchemy 2.0.59 + Alembic 1.20.1 + psycopg 3.3.10）、`scripts/validate_contract.py`、`.github/workflows/ci.yml`、`docker-compose.yml` 与两个 Dockerfile、`.env.example`、`README.md`；生成 `frontend/src/api/contract.d.ts`（201 操作） | macOS 14 arm64，Node 24.24.0、npm 11.21.3、Python 3.12.13、uv 0.13.5、Docker 29.6.1；无真实企业数据，仅使用 `docs/Nexus-OpenAPI.json` 与 `docs/Nexus-SCM.sql` 设计件 | `python3 scripts/validate_contract.py` → 201 操作、88 表、345 需求、345 测试、200 权限点；`python3 task.py --check` → 94 任务结构通过；`npm ci && npm run typecheck` → 无错误；`npm run lint` → 无告警；`npm test` → 3 文件 9 用例通过；`npm run build` → 通过，434.32 kB / gzip 143.12 kB；`npm run verify:api` → 重新生成后与提交物零差异；`uv sync --frozen && uv run ruff check .` → 无告警；`uv run pytest` → 5 用例通过；`docker compose config` → 通过 | 尚未接入企业 OIDC、PostgreSQL 实例与模型网关，已在 F03/F06/F09 记录；Alembic 迁移目录已建但初始迁移属 F02；`contract.d.ts` 为生成物，CI 重新生成比对差异 |

完成一个任务时追加一行。失败、阻塞或模拟验证须明确标记。只有达到对应验收条件后，才将 PLAN.md 的任务改为 [x] 并运行 python3 task.py --check。交接前核对工作区，未经授权禁止生产发布。
