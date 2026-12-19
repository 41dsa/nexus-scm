// 由 docs/AI开发/开发索引.md 与 docs/Nexus-OpenAPI.json 生成的导航元数据，请勿手改。
export interface PageMeta {
  id: string;
  index: number;
  module: string;
  title: string;
  path: string;
  permissions: string[];
}

export interface ModuleMeta {
  name: string;
  pageIds: string[];
}

export const MODULES: ModuleMeta[] = [
  {
    "name": "智能工作台",
    "pageIds": [
      "P01",
      "P02",
      "P03",
      "P04"
    ]
  },
  {
    "name": "供应链控制塔",
    "pageIds": [
      "P05",
      "P06",
      "P07",
      "P08",
      "P09"
    ]
  },
  {
    "name": "风险监控",
    "pageIds": [
      "P10",
      "P11",
      "P12",
      "P13",
      "P14",
      "P15",
      "P16"
    ]
  },
  {
    "name": "供应商管理",
    "pageIds": [
      "P17",
      "P18",
      "P19",
      "P20",
      "P21"
    ]
  },
  {
    "name": "采购与订单",
    "pageIds": [
      "P22",
      "P23",
      "P24",
      "P25",
      "P26",
      "P27"
    ]
  },
  {
    "name": "库存管理",
    "pageIds": [
      "P28",
      "P29",
      "P30",
      "P31",
      "P32"
    ]
  },
  {
    "name": "物流运输",
    "pageIds": [
      "P33",
      "P34",
      "P35",
      "P36",
      "P37"
    ]
  },
  {
    "name": "智能决策",
    "pageIds": [
      "P38",
      "P39",
      "P40",
      "P41",
      "P42"
    ]
  },
  {
    "name": "AI 中心",
    "pageIds": [
      "P43",
      "P44",
      "P45",
      "P46",
      "P47",
      "P48"
    ]
  },
  {
    "name": "业务价值",
    "pageIds": [
      "P49",
      "P50",
      "P51",
      "P52",
      "P53"
    ]
  },
  {
    "name": "数据中心",
    "pageIds": [
      "P54",
      "P55",
      "P56",
      "P57",
      "P58"
    ]
  },
  {
    "name": "系统管理",
    "pageIds": [
      "P59",
      "P60",
      "P61",
      "P62",
      "P63"
    ]
  }
];

export const PAGES: PageMeta[] = [
  {
    "id": "P01",
    "index": 1,
    "module": "智能工作台",
    "title": "个人工作台",
    "path": "/p/1",
    "permissions": [
      "workspace.save-view",
      "workspace.read"
    ]
  },
  {
    "id": "P02",
    "index": 2,
    "module": "智能工作台",
    "title": "管理驾驶舱",
    "path": "/p/2",
    "permissions": [
      "dashboard.refresh",
      "dashboard.read"
    ]
  },
  {
    "id": "P03",
    "index": 3,
    "module": "智能工作台",
    "title": "待办中心",
    "path": "/p/3",
    "permissions": [
      "tasks.claim",
      "tasks.transfer",
      "tasks.complete",
      "tasks.read"
    ]
  },
  {
    "id": "P04",
    "index": 4,
    "module": "智能工作台",
    "title": "消息中心",
    "path": "/p/4",
    "permissions": [
      "notifications.subscribe",
      "notifications.read",
      "notifications.retry"
    ]
  },
  {
    "id": "P05",
    "index": 5,
    "module": "供应链控制塔",
    "title": "全球地图",
    "path": "/p/5",
    "permissions": [
      "map.import-nodes",
      "map.read"
    ]
  },
  {
    "id": "P06",
    "index": 6,
    "module": "供应链控制塔",
    "title": "网络拓扑",
    "path": "/p/6",
    "permissions": [
      "network.link",
      "network.read"
    ]
  },
  {
    "id": "P07",
    "index": 7,
    "module": "供应链控制塔",
    "title": "运营监控",
    "path": "/p/7",
    "permissions": [
      "operations.read"
    ]
  },
  {
    "id": "P08",
    "index": 8,
    "module": "供应链控制塔",
    "title": "指标分析",
    "path": "/p/8",
    "permissions": [
      "indicators.read"
    ]
  },
  {
    "id": "P09",
    "index": 9,
    "module": "供应链控制塔",
    "title": "节点详情",
    "path": "/p/9",
    "permissions": [
      "nodes.read"
    ]
  },
  {
    "id": "P10",
    "index": 10,
    "module": "风险监控",
    "title": "风险总览",
    "path": "/p/10",
    "permissions": [
      "risk-trends.read"
    ]
  },
  {
    "id": "P11",
    "index": 11,
    "module": "风险监控",
    "title": "事件中心",
    "path": "/p/11",
    "permissions": [
      "risks.assign",
      "risks.export",
      "risks.read"
    ]
  },
  {
    "id": "P12",
    "index": 12,
    "module": "风险监控",
    "title": "风险详情",
    "path": "/p/12",
    "permissions": [
      "risk-evidence.comment",
      "risk-evidence.simulate",
      "risk-evidence.read"
    ]
  },
  {
    "id": "P13",
    "index": 13,
    "module": "风险监控",
    "title": "外部情报",
    "path": "/p/13",
    "permissions": [
      "intelligence.ingest",
      "intelligence.confirm",
      "intelligence.dismiss",
      "intelligence.read"
    ]
  },
  {
    "id": "P14",
    "index": 14,
    "module": "风险监控",
    "title": "预警规则",
    "path": "/p/14",
    "permissions": [
      "policies.draft",
      "policies.replay",
      "policies.publish",
      "policies.disable",
      "policies.read"
    ]
  },
  {
    "id": "P15",
    "index": 15,
    "module": "风险监控",
    "title": "处置中心",
    "path": "/p/15",
    "permissions": [
      "resolution.claim",
      "resolution.delegate",
      "resolution.evidence",
      "resolution.accept",
      "resolution.verify",
      "resolution.read"
    ]
  },
  {
    "id": "P16",
    "index": 16,
    "module": "风险监控",
    "title": "风险复盘",
    "path": "/p/16",
    "permissions": [
      "reviews.archive",
      "reviews.improve",
      "reviews.relate",
      "reviews.reopen",
      "reviews.read"
    ]
  },
  {
    "id": "P17",
    "index": 17,
    "module": "供应商管理",
    "title": "供应商列表",
    "path": "/p/17",
    "permissions": [
      "suppliers.export",
      "suppliers.register",
      "suppliers.read"
    ]
  },
  {
    "id": "P18",
    "index": 18,
    "module": "供应商管理",
    "title": "供应商画像",
    "path": "/p/18",
    "permissions": [
      "supplier-profiles.remedy",
      "supplier-profiles.read"
    ]
  },
  {
    "id": "P19",
    "index": 19,
    "module": "供应商管理",
    "title": "风险评分",
    "path": "/p/19",
    "permissions": [
      "scores.weights",
      "scores.calculate",
      "scores.read"
    ]
  },
  {
    "id": "P20",
    "index": 20,
    "module": "供应商管理",
    "title": "绩效分析",
    "path": "/p/20",
    "permissions": [
      "supplier-performance.read"
    ]
  },
  {
    "id": "P21",
    "index": 21,
    "module": "供应商管理",
    "title": "多级供应链",
    "path": "/p/21",
    "permissions": [
      "tiers.document",
      "tiers.read"
    ]
  },
  {
    "id": "P22",
    "index": 22,
    "module": "采购与订单",
    "title": "采购订单",
    "path": "/p/22",
    "permissions": [
      "purchase-lines.expedite",
      "purchase-lines.reply",
      "purchase-lines.read"
    ]
  },
  {
    "id": "P23",
    "index": 23,
    "module": "采购与订单",
    "title": "采购详情",
    "path": "/p/23",
    "permissions": [
      "commitments.revise",
      "commitments.read"
    ]
  },
  {
    "id": "P24",
    "index": 24,
    "module": "采购与订单",
    "title": "订单履约",
    "path": "/p/24",
    "permissions": [
      "orders.read"
    ]
  },
  {
    "id": "P25",
    "index": 25,
    "module": "采购与订单",
    "title": "交付预测",
    "path": "/p/25",
    "permissions": [
      "delivery-forecast.predict",
      "delivery-forecast.read"
    ]
  },
  {
    "id": "P26",
    "index": 26,
    "module": "采购与订单",
    "title": "缺料分析",
    "path": "/p/26",
    "permissions": [
      "shortages.allocate",
      "shortages.transfer",
      "shortages.read"
    ]
  },
  {
    "id": "P27",
    "index": 27,
    "module": "采购与订单",
    "title": "订单详情",
    "path": "/p/27",
    "permissions": [
      "order-history.read"
    ]
  },
  {
    "id": "P28",
    "index": 28,
    "module": "库存管理",
    "title": "库存总览",
    "path": "/p/28",
    "permissions": [
      "inventory.correct",
      "inventory.read"
    ]
  },
  {
    "id": "P29",
    "index": 29,
    "module": "库存管理",
    "title": "库存健康",
    "path": "/p/29",
    "permissions": [
      "inventory-health.read"
    ]
  },
  {
    "id": "P30",
    "index": 30,
    "module": "库存管理",
    "title": "需求预测",
    "path": "/p/30",
    "permissions": [
      "forecasts.predict",
      "forecasts.adjust",
      "forecasts.backtest",
      "forecasts.read"
    ]
  },
  {
    "id": "P31",
    "index": 31,
    "module": "库存管理",
    "title": "智能补货",
    "path": "/p/31",
    "permissions": [
      "replenishments.calculate",
      "replenishments.submit",
      "replenishments.read"
    ]
  },
  {
    "id": "P32",
    "index": 32,
    "module": "库存管理",
    "title": "库存调拨",
    "path": "/p/32",
    "permissions": [
      "transfers.propose",
      "transfers.reserve",
      "transfers.dispatch",
      "transfers.release",
      "transfers.cancel",
      "transfers.loss",
      "transfers.read"
    ]
  },
  {
    "id": "P33",
    "index": 33,
    "module": "物流运输",
    "title": "运输地图",
    "path": "/p/33",
    "permissions": [
      "tracking.read"
    ]
  },
  {
    "id": "P34",
    "index": 34,
    "module": "物流运输",
    "title": "运单管理",
    "path": "/p/34",
    "permissions": [
      "shipments.read"
    ]
  },
  {
    "id": "P35",
    "index": 35,
    "module": "物流运输",
    "title": "运输详情",
    "path": "/p/35",
    "permissions": [
      "journeys.contact",
      "journeys.read"
    ]
  },
  {
    "id": "P36",
    "index": 36,
    "module": "物流运输",
    "title": "异常分析",
    "path": "/p/36",
    "permissions": [
      "delays.correct",
      "delays.read"
    ]
  },
  {
    "id": "P37",
    "index": 37,
    "module": "物流运输",
    "title": "承运商绩效",
    "path": "/p/37",
    "permissions": [
      "carriers.read"
    ]
  },
  {
    "id": "P38",
    "index": 38,
    "module": "智能决策",
    "title": "决策中心",
    "path": "/p/38",
    "permissions": [
      "decisions.read"
    ]
  },
  {
    "id": "P39",
    "index": 39,
    "module": "智能决策",
    "title": "情景模拟",
    "path": "/p/39",
    "permissions": [
      "scenarios.clone",
      "scenarios.save",
      "scenarios.simulate",
      "scenarios.read"
    ]
  },
  {
    "id": "P40",
    "index": 40,
    "module": "智能决策",
    "title": "方案比较",
    "path": "/p/40",
    "permissions": [
      "alternatives.select",
      "alternatives.read"
    ]
  },
  {
    "id": "P41",
    "index": 41,
    "module": "智能决策",
    "title": "决策审批",
    "path": "/p/41",
    "permissions": [
      "approvals.submit",
      "approvals.withdraw",
      "approvals.vote",
      "approvals.read"
    ]
  },
  {
    "id": "P42",
    "index": 42,
    "module": "智能决策",
    "title": "执行追踪",
    "path": "/p/42",
    "permissions": [
      "actions.execute",
      "actions.reconcile",
      "actions.reverse",
      "actions.attach",
      "actions.read"
    ]
  },
  {
    "id": "P43",
    "index": 43,
    "module": "AI 中心",
    "title": "AI助手",
    "path": "/p/43",
    "permissions": [
      "assistant.ask",
      "assistant.brief",
      "assistant.read"
    ]
  },
  {
    "id": "P44",
    "index": 44,
    "module": "AI 中心",
    "title": "智能体管理",
    "path": "/p/44",
    "permissions": [
      "agents.run",
      "agents.pause",
      "agents.read"
    ]
  },
  {
    "id": "P45",
    "index": 45,
    "module": "AI 中心",
    "title": "智能体配置",
    "path": "/p/45",
    "permissions": [
      "agent-config.save",
      "agent-config.publish",
      "agent-config.rollback",
      "agent-config.read"
    ]
  },
  {
    "id": "P46",
    "index": 46,
    "module": "AI 中心",
    "title": "工作流编排",
    "path": "/p/46",
    "permissions": [
      "workflows.save",
      "workflows.trial",
      "workflows.retry",
      "workflows.read"
    ]
  },
  {
    "id": "P47",
    "index": 47,
    "module": "AI 中心",
    "title": "企业知识库",
    "path": "/p/47",
    "permissions": [
      "knowledge.create",
      "knowledge.review",
      "knowledge.revoke",
      "knowledge.read"
    ]
  },
  {
    "id": "P48",
    "index": 48,
    "module": "AI 中心",
    "title": "运行日志",
    "path": "/p/48",
    "permissions": [
      "runs.replay",
      "runs.export",
      "runs.read"
    ]
  },
  {
    "id": "P49",
    "index": 49,
    "module": "业务价值",
    "title": "价值总览",
    "path": "/p/49",
    "permissions": [
      "value-summary.rebuild",
      "value-summary.read"
    ]
  },
  {
    "id": "P50",
    "index": 50,
    "module": "业务价值",
    "title": "效率分析",
    "path": "/p/50",
    "permissions": [
      "efficiency.compare",
      "efficiency.read"
    ]
  },
  {
    "id": "P51",
    "index": 51,
    "module": "业务价值",
    "title": "成本收益",
    "path": "/p/51",
    "permissions": [
      "savings.baseline",
      "savings.allocate",
      "savings.reverse",
      "savings.read"
    ]
  },
  {
    "id": "P52",
    "index": 52,
    "module": "业务价值",
    "title": "价值事件",
    "path": "/p/52",
    "permissions": [
      "benefits.register",
      "benefits.adjust",
      "benefits.review",
      "benefits.read"
    ]
  },
  {
    "id": "P53",
    "index": 53,
    "module": "业务价值",
    "title": "ROI分析",
    "path": "/p/53",
    "permissions": [
      "returns.read"
    ]
  },
  {
    "id": "P54",
    "index": 54,
    "module": "数据中心",
    "title": "数据源",
    "path": "/p/54",
    "permissions": [
      "connectors.test",
      "connectors.configure",
      "connectors.switch",
      "connectors.read"
    ]
  },
  {
    "id": "P55",
    "index": 55,
    "module": "数据中心",
    "title": "数据接入",
    "path": "/p/55",
    "permissions": [
      "imports.preview",
      "imports.commit",
      "imports.read"
    ]
  },
  {
    "id": "P56",
    "index": 56,
    "module": "数据中心",
    "title": "主数据",
    "path": "/p/56",
    "permissions": [
      "master-data.propose",
      "master-data.review",
      "master-data.disable",
      "master-data.read"
    ]
  },
  {
    "id": "P57",
    "index": 57,
    "module": "数据中心",
    "title": "数据质量",
    "path": "/p/57",
    "permissions": [
      "quality.scan",
      "quality.fix",
      "quality.verify",
      "quality.read"
    ]
  },
  {
    "id": "P58",
    "index": 58,
    "module": "数据中心",
    "title": "同步任务",
    "path": "/p/58",
    "permissions": [
      "sync.retry",
      "sync.read"
    ]
  },
  {
    "id": "P59",
    "index": 59,
    "module": "系统管理",
    "title": "用户管理",
    "path": "/p/59",
    "permissions": [
      "users.sync",
      "users.transfer",
      "users.disable",
      "users.handover",
      "users.read"
    ]
  },
  {
    "id": "P60",
    "index": 60,
    "module": "系统管理",
    "title": "角色权限",
    "path": "/p/60",
    "permissions": [
      "permissions.grant",
      "permissions.preview",
      "permissions.revoke",
      "permissions.read"
    ]
  },
  {
    "id": "P61",
    "index": 61,
    "module": "系统管理",
    "title": "组织架构",
    "path": "/p/61",
    "permissions": [
      "organizations.create",
      "organizations.preview",
      "organizations.move",
      "organizations.close",
      "organizations.read"
    ]
  },
  {
    "id": "P62",
    "index": 62,
    "module": "系统管理",
    "title": "审批流程",
    "path": "/p/62",
    "permissions": [
      "approval-routes.configure",
      "approval-routes.preview",
      "approval-routes.delegate",
      "approval-routes.reroute",
      "approval-routes.read"
    ]
  },
  {
    "id": "P63",
    "index": 63,
    "module": "系统管理",
    "title": "审计日志",
    "path": "/p/63",
    "permissions": [
      "audits.export",
      "audits.read"
    ]
  }
];

export const PAGES_BY_ID: Record<string, PageMeta> = Object.fromEntries(
  PAGES.map((page) => [page.id, page]),
);
