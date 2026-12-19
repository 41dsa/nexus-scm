# Nexus SCM · Claude Code 入口

企业供应链监控系统，中文沟通。当前为开发准备资料，先检查实际工程状态。

## 启动

1. 在根目录运行 `python3 task.py --check --next`。按用户指定任务执行，未指定时取首个可开始项。首次开发运行 `python3 task.py F01`，读取 docs/TECH_STACK.md。只做当前任务。
2. 由 task.py 提取关联需求，不预读完整索引、原型或历史文档。前端查 docs/DESIGN_SYSTEM.md 和 docs/design/，数据与接口改动查 docs/REVIEW.md。算法与部署按需查 docs 下对应章节，技术选型以 TECH_STACK.md 为准。
3. 按需提取，例如 `python3 docs/AI开发/extract.py --api /events/receipts --table logi.receipt`。契约以 docs 下 201 操作的 Nexus-OpenAPI.json 和 88 表的 Nexus-SCM.sql 为准。需求决定验收，原型只参考交互。缺口先补契约和测试。
4. 完成后把验证证据写入 docs/PLAN.md 末尾，达标才勾选任务，再运行结构检查。说明变更、测试、风险及未验证项。SCM-FR 对应同后缀 SCM-TC。

## 业务底线

- 单仓 React + Vite + Ant Design、FastAPI + SQLAlchemy。生成接口类型，禁止手改生成物。
- 服务端逐请求校验租户、组织、动作、字段。禁止自批。模拟不占库存，审批不代表执行。超时先查原单，重试复用业务键。AI 只可经授权工具取证或起草。
- 仅用脱敏样本和隔离测试库。禁止读取真实凭据、连接生产、在存量库重跑初始化或自动发送业务指令。
