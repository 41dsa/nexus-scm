-- Nexus SCM 初始迁移 DDL
--
-- 与 docs/Nexus-SCM.sql 等效：88 张表、租户行策略、约束、触发器与函数。
-- 迁移只在隔离空库上执行一次。docs/Nexus-SCM.sql 是设计基线，
-- 不与本迁移在同一个库重复执行；两者一致性由 tests/test_migration_parity.py 校验。

CREATE SCHEMA buy;
CREATE SCHEMA plan;
CREATE SCHEMA logi;
CREATE SCHEMA risk;
CREATE SCHEMA decide;
CREATE SCHEMA fin;
CREATE SCHEMA ai;
CREATE SCHEMA gov;

-- 供应商
CREATE TABLE buy.supplier (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  org_id uuid NOT NULL,
  legal_no text NOT NULL,
  name text NOT NULL,
  state text NOT NULL,
  valid_from timestamptz NOT NULL,
  valid_to timestamptz,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,org_id,legal_no),
  CHECK (legal_no<>''),
  CHECK (name<>''),
  CHECK (state<>''),
  CHECK (valid_to>valid_from)
);
COMMENT ON TABLE buy.supplier IS '供应商';
COMMENT ON COLUMN buy.supplier.org_id IS '组织 / org_id';
COMMENT ON COLUMN buy.supplier.legal_no IS '法人号';
COMMENT ON COLUMN buy.supplier.name IS '法定名称';
COMMENT ON COLUMN buy.supplier.state IS '准入状态';
COMMENT ON COLUMN buy.supplier.valid_from IS '生效时刻';
COMMENT ON COLUMN buy.supplier.valid_to IS '排他截止';
ALTER TABLE buy.supplier ENABLE ROW LEVEL SECURITY;
ALTER TABLE buy.supplier FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON buy.supplier USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 供货关系
CREATE TABLE buy.source (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  supplier_id uuid NOT NULL,
  material_id uuid NOT NULL,
  site_id uuid NOT NULL,
  ratio numeric(12,9),
  valid_from timestamptz NOT NULL,
  valid_to timestamptz,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,supplier_id,material_id,site_id,valid_from),
  CHECK (ratio BETWEEN 0 AND 1),
  CHECK (valid_to>valid_from)
);
COMMENT ON TABLE buy.source IS '供货关系';
COMMENT ON COLUMN buy.source.supplier_id IS '供应商 / supplier_id';
COMMENT ON COLUMN buy.source.material_id IS '物料 / material_id';
COMMENT ON COLUMN buy.source.site_id IS '履约节点 / site_id';
COMMENT ON COLUMN buy.source.ratio IS '有效份额';
COMMENT ON COLUMN buy.source.valid_from IS '生效时刻';
COMMENT ON COLUMN buy.source.valid_to IS '排他截止';
CREATE INDEX ON buy.source (tenant_id,material_id,site_id,valid_from);
CREATE INDEX ON buy.source (tenant_id,site_id);
ALTER TABLE buy.source ENABLE ROW LEVEL SECURITY;
ALTER TABLE buy.source FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON buy.source USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 资质
CREATE TABLE buy.cert (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  source_id uuid NOT NULL,
  customer text NOT NULL,
  lots text NOT NULL,
  cap numeric(12,9) NOT NULL,
  expires date NOT NULL,
  evidence text NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,source_id,evidence),
  CHECK (customer<>''),
  CHECK (lots<>''),
  CHECK (cap BETWEEN 0 AND 1),
  CHECK (evidence<>'')
);
COMMENT ON TABLE buy.cert IS '资质';
COMMENT ON COLUMN buy.cert.source_id IS '供货关系 / source_id';
COMMENT ON COLUMN buy.cert.customer IS '客户范围';
COMMENT ON COLUMN buy.cert.lots IS '批次范围';
COMMENT ON COLUMN buy.cert.cap IS '替代上限';
COMMENT ON COLUMN buy.cert.expires IS '到期日';
COMMENT ON COLUMN buy.cert.evidence IS '资质文件键';
CREATE INDEX ON buy.cert (tenant_id,expires);
ALTER TABLE buy.cert ENABLE ROW LEVEL SECURITY;
ALTER TABLE buy.cert FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON buy.cert USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 上游依赖
CREATE TABLE buy.edge (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  upstream_id uuid NOT NULL,
  downstream_id uuid NOT NULL,
  evidence text NOT NULL,
  valid_from timestamptz NOT NULL,
  valid_to timestamptz,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,upstream_id,downstream_id,valid_from),
  CHECK (evidence<>''),
  CHECK (valid_to>valid_from AND upstream_id<>downstream_id)
);
COMMENT ON TABLE buy.edge IS '上游依赖';
COMMENT ON COLUMN buy.edge.upstream_id IS '供应商 / upstream_id';
COMMENT ON COLUMN buy.edge.downstream_id IS '供应商 / downstream_id';
COMMENT ON COLUMN buy.edge.evidence IS '调查依据';
COMMENT ON COLUMN buy.edge.valid_from IS '生效时刻';
COMMENT ON COLUMN buy.edge.valid_to IS '排他截止';
CREATE INDEX ON buy.edge (tenant_id,downstream_id);
ALTER TABLE buy.edge ENABLE ROW LEVEL SECURITY;
ALTER TABLE buy.edge FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON buy.edge USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 绩效快照
CREATE TABLE buy.score (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  supplier_id uuid NOT NULL,
  snapshot_id uuid NOT NULL,
  period date NOT NULL,
  samples bigint NOT NULL,
  weights jsonb NOT NULL,
  scores jsonb NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,supplier_id,snapshot_id,period),
  CHECK (samples>=0)
);
COMMENT ON TABLE buy.score IS '绩效快照';
COMMENT ON COLUMN buy.score.supplier_id IS '供应商 / supplier_id';
COMMENT ON COLUMN buy.score.snapshot_id IS '业务快照 / snapshot_id';
COMMENT ON COLUMN buy.score.period IS '统计期初';
COMMENT ON COLUMN buy.score.samples IS '样本数';
COMMENT ON COLUMN buy.score.weights IS '评分权重';
COMMENT ON COLUMN buy.score.scores IS '分项得分';
CREATE INDEX ON buy.score (tenant_id,snapshot_id);
ALTER TABLE buy.score ENABLE ROW LEVEL SECURITY;
ALTER TABLE buy.score FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON buy.score USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 采购行
CREATE TABLE buy.po (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  source_id uuid NOT NULL,
  action_id uuid,
  replen_id uuid,
  org_id uuid NOT NULL,
  doc_no text NOT NULL,
  seq bigint NOT NULL,
  uom text NOT NULL,
  due_at timestamptz NOT NULL,
  qty numeric(22,6) NOT NULL,
  cancelled numeric(22,6) NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,org_id,doc_no,seq),
  CHECK (doc_no<>''),
  CHECK (seq>0),
  CHECK (uom<>''),
  CHECK (qty>0),
  CHECK (qty<>'NaN'),
  CHECK (cancelled>=0),
  CHECK (cancelled<>'NaN'),
  CHECK (cancelled<=qty)
);
COMMENT ON TABLE buy.po IS '采购行';
COMMENT ON COLUMN buy.po.source_id IS '供货关系 / source_id';
COMMENT ON COLUMN buy.po.action_id IS '执行动作 / action_id';
COMMENT ON COLUMN buy.po.replen_id IS '补货申请 / replen_id';
COMMENT ON COLUMN buy.po.org_id IS '组织 / org_id';
COMMENT ON COLUMN buy.po.doc_no IS '采购单号';
COMMENT ON COLUMN buy.po.seq IS '行号';
COMMENT ON COLUMN buy.po.uom IS '采购单位';
COMMENT ON COLUMN buy.po.due_at IS '原交期';
COMMENT ON COLUMN buy.po.qty IS '订购量';
COMMENT ON COLUMN buy.po.cancelled IS '取消量';
CREATE INDEX ON buy.po (tenant_id,due_at);
CREATE INDEX ON buy.po (tenant_id,source_id);
CREATE INDEX ON buy.po (tenant_id,action_id);
CREATE INDEX ON buy.po (tenant_id,replen_id);
ALTER TABLE buy.po ENABLE ROW LEVEL SECURITY;
ALTER TABLE buy.po FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON buy.po USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 交付分段
CREATE TABLE buy.lotplan (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  po_id uuid NOT NULL,
  seq bigint NOT NULL,
  from_at timestamptz NOT NULL,
  end_at timestamptz NOT NULL,
  qty numeric(22,6) NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,po_id,seq),
  CHECK (seq>0),
  CHECK (qty>0),
  CHECK (qty<>'NaN'),
  CHECK (end_at>from_at)
);
COMMENT ON TABLE buy.lotplan IS '交付分段';
COMMENT ON COLUMN buy.lotplan.po_id IS '采购行 / po_id';
COMMENT ON COLUMN buy.lotplan.seq IS '分段号';
COMMENT ON COLUMN buy.lotplan.from_at IS '窗口起';
COMMENT ON COLUMN buy.lotplan.end_at IS '窗口止';
COMMENT ON COLUMN buy.lotplan.qty IS '计划量';
ALTER TABLE buy.lotplan ENABLE ROW LEVEL SECURITY;
ALTER TABLE buy.lotplan FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON buy.lotplan USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 承诺修订
CREATE TABLE buy.promise (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  lotplan_id uuid NOT NULL,
  rev bigint NOT NULL,
  qty numeric(22,6) NOT NULL,
  due_at timestamptz NOT NULL,
  evidence text NOT NULL,
  received_at timestamptz NOT NULL,
  verified boolean NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,lotplan_id,rev),
  CHECK (rev>0),
  CHECK (qty>=0),
  CHECK (qty<>'NaN'),
  CHECK (evidence<>'')
);
COMMENT ON TABLE buy.promise IS '承诺修订';
COMMENT ON COLUMN buy.promise.lotplan_id IS '交付分段 / lotplan_id';
COMMENT ON COLUMN buy.promise.rev IS '来源修订';
COMMENT ON COLUMN buy.promise.qty IS '确认量';
COMMENT ON COLUMN buy.promise.due_at IS '承诺交期';
COMMENT ON COLUMN buy.promise.evidence IS '回复凭据';
COMMENT ON COLUMN buy.promise.received_at IS '接收时刻';
COMMENT ON COLUMN buy.promise.verified IS '核验通过';
CREATE INDEX ON buy.promise (tenant_id,due_at);
ALTER TABLE buy.promise ENABLE ROW LEVEL SECURITY;
ALTER TABLE buy.promise FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON buy.promise USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 供应商整改
CREATE TABLE buy.remedy (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  supplier_id uuid NOT NULL,
  task_id uuid NOT NULL,
  issue text NOT NULL,
  evidence text,
  result text,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,task_id),
  CHECK (issue<>''),
  CHECK (evidence<>''),
  CHECK (result<>'')
);
COMMENT ON TABLE buy.remedy IS '供应商整改';
COMMENT ON COLUMN buy.remedy.supplier_id IS '供应商 / supplier_id';
COMMENT ON COLUMN buy.remedy.task_id IS '协同任务 / task_id';
COMMENT ON COLUMN buy.remedy.issue IS '问题描述';
COMMENT ON COLUMN buy.remedy.evidence IS '验证文件';
COMMENT ON COLUMN buy.remedy.result IS '复验结论';
CREATE INDEX ON buy.remedy (tenant_id,supplier_id);
ALTER TABLE buy.remedy ENABLE ROW LEVEL SECURITY;
ALTER TABLE buy.remedy FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON buy.remedy USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 物料
CREATE TABLE plan.material (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  code text NOT NULL,
  uom text NOT NULL,
  family text NOT NULL,
  valid_from timestamptz NOT NULL,
  valid_to timestamptz,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,code,valid_from),
  CHECK (code<>''),
  CHECK (uom<>''),
  CHECK (family<>''),
  CHECK (valid_to>valid_from)
);
COMMENT ON TABLE plan.material IS '物料';
COMMENT ON COLUMN plan.material.code IS '编码';
COMMENT ON COLUMN plan.material.uom IS '基本单位';
COMMENT ON COLUMN plan.material.family IS '物料组';
COMMENT ON COLUMN plan.material.valid_from IS '生效时刻';
COMMENT ON COLUMN plan.material.valid_to IS '排他截止';
ALTER TABLE plan.material ENABLE ROW LEVEL SECURITY;
ALTER TABLE plan.material FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON plan.material USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 用料关系
CREATE TABLE plan.bom (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  parent_id uuid NOT NULL,
  component_id uuid NOT NULL,
  usage_qty numeric(22,6) NOT NULL,
  yield_rate numeric(12,9) NOT NULL,
  alt_group text,
  valid_from timestamptz NOT NULL,
  valid_to timestamptz,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,parent_id,component_id,valid_from),
  CHECK (usage_qty>0),
  CHECK (usage_qty<>'NaN'),
  CHECK (yield_rate BETWEEN 0 AND 1),
  CHECK (alt_group<>''),
  CHECK (valid_to>valid_from AND parent_id<>component_id AND yield_rate>0)
);
COMMENT ON TABLE plan.bom IS '用料关系';
COMMENT ON COLUMN plan.bom.parent_id IS '物料 / parent_id';
COMMENT ON COLUMN plan.bom.component_id IS '物料 / component_id';
COMMENT ON COLUMN plan.bom.usage_qty IS '单位耗量';
COMMENT ON COLUMN plan.bom.yield_rate IS '良率';
COMMENT ON COLUMN plan.bom.alt_group IS '替代组';
COMMENT ON COLUMN plan.bom.valid_from IS '生效时刻';
COMMENT ON COLUMN plan.bom.valid_to IS '排他截止';
CREATE INDEX ON plan.bom (tenant_id,component_id);
ALTER TABLE plan.bom ENABLE ROW LEVEL SECURITY;
ALTER TABLE plan.bom FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON plan.bom USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 工单
CREATE TABLE plan.work_order (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  material_id uuid NOT NULL,
  site_id uuid NOT NULL,
  work_no text NOT NULL,
  qty numeric(22,6) NOT NULL,
  shift text NOT NULL,
  priority bigint NOT NULL,
  frozen boolean NOT NULL,
  due_at timestamptz NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,site_id,work_no),
  CHECK (work_no<>''),
  CHECK (qty>0),
  CHECK (qty<>'NaN'),
  CHECK (shift<>''),
  CHECK (priority>=0)
);
COMMENT ON TABLE plan.work_order IS '工单';
COMMENT ON COLUMN plan.work_order.material_id IS '物料 / material_id';
COMMENT ON COLUMN plan.work_order.site_id IS '履约节点 / site_id';
COMMENT ON COLUMN plan.work_order.work_no IS '工单号';
COMMENT ON COLUMN plan.work_order.qty IS '计划量';
COMMENT ON COLUMN plan.work_order.shift IS '班次';
COMMENT ON COLUMN plan.work_order.priority IS '优先级';
COMMENT ON COLUMN plan.work_order.frozen IS '是否冻结';
COMMENT ON COLUMN plan.work_order.due_at IS '完工期限';
CREATE INDEX ON plan.work_order (tenant_id,site_id,due_at);
CREATE INDEX ON plan.work_order (tenant_id,material_id);
ALTER TABLE plan.work_order ENABLE ROW LEVEL SECURITY;
ALTER TABLE plan.work_order FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON plan.work_order USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 物料需求
CREATE TABLE plan.need (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  work_id uuid NOT NULL,
  bom_id uuid NOT NULL,
  need_at timestamptz NOT NULL,
  qty numeric(22,6) NOT NULL,
  issued numeric(22,6) NOT NULL,
  priority bigint NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,work_id,bom_id,need_at),
  CHECK (qty>0),
  CHECK (qty<>'NaN'),
  CHECK (issued>=0),
  CHECK (issued<>'NaN'),
  CHECK (priority>=0),
  CHECK (issued<=qty)
);
COMMENT ON TABLE plan.need IS '物料需求';
COMMENT ON COLUMN plan.need.work_id IS '工单 / work_id';
COMMENT ON COLUMN plan.need.bom_id IS '用料关系 / bom_id';
COMMENT ON COLUMN plan.need.need_at IS '需求时间';
COMMENT ON COLUMN plan.need.qty IS '需求量';
COMMENT ON COLUMN plan.need.issued IS '已发量';
COMMENT ON COLUMN plan.need.priority IS '优先级';
CREATE INDEX ON plan.need (tenant_id,need_at,priority);
CREATE INDEX ON plan.need (tenant_id,bom_id);
ALTER TABLE plan.need ENABLE ROW LEVEL SECURITY;
ALTER TABLE plan.need FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON plan.need USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 产能时段
CREATE TABLE plan.capacity (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  site_id uuid NOT NULL,
  line_code text NOT NULL,
  calendar text NOT NULL,
  from_at timestamptz NOT NULL,
  end_at timestamptz NOT NULL,
  hours numeric(22,6) NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,site_id,line_code,from_at),
  CHECK (line_code<>''),
  CHECK (calendar<>''),
  CHECK (hours>=0),
  CHECK (hours<>'NaN'),
  CHECK (end_at>from_at)
);
COMMENT ON TABLE plan.capacity IS '产能时段';
COMMENT ON COLUMN plan.capacity.site_id IS '履约节点 / site_id';
COMMENT ON COLUMN plan.capacity.line_code IS '产线';
COMMENT ON COLUMN plan.capacity.calendar IS '班历';
COMMENT ON COLUMN plan.capacity.from_at IS '时段起';
COMMENT ON COLUMN plan.capacity.end_at IS '时段止';
COMMENT ON COLUMN plan.capacity.hours IS '可排工时';
ALTER TABLE plan.capacity ENABLE ROW LEVEL SECURITY;
ALTER TABLE plan.capacity FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON plan.capacity USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 需求预测
CREATE TABLE plan.forecast (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  material_id uuid NOT NULL,
  site_id uuid NOT NULL,
  snapshot_id uuid NOT NULL,
  cutoff date NOT NULL,
  period date NOT NULL,
  qty numeric(22,6) NOT NULL,
  method text NOT NULL,
  reason text,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,material_id,site_id,snapshot_id,period,method),
  CHECK (qty>=0),
  CHECK (qty<>'NaN'),
  CHECK (method<>''),
  CHECK (reason<>''),
  CHECK (period>cutoff)
);
COMMENT ON TABLE plan.forecast IS '需求预测';
COMMENT ON COLUMN plan.forecast.material_id IS '物料 / material_id';
COMMENT ON COLUMN plan.forecast.site_id IS '履约节点 / site_id';
COMMENT ON COLUMN plan.forecast.snapshot_id IS '业务快照 / snapshot_id';
COMMENT ON COLUMN plan.forecast.cutoff IS '训练截止';
COMMENT ON COLUMN plan.forecast.period IS '预测期初';
COMMENT ON COLUMN plan.forecast.qty IS '预测量';
COMMENT ON COLUMN plan.forecast.method IS '模型版本';
COMMENT ON COLUMN plan.forecast.reason IS '调整依据';
CREATE INDEX ON plan.forecast (tenant_id,site_id);
CREATE INDEX ON plan.forecast (tenant_id,snapshot_id);
ALTER TABLE plan.forecast ENABLE ROW LEVEL SECURITY;
ALTER TABLE plan.forecast FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON plan.forecast USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 销售订单
CREATE TABLE plan.sales (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  org_id uuid NOT NULL,
  customer text NOT NULL,
  period date NOT NULL,
  order_no text NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,org_id,order_no),
  CHECK (customer<>''),
  CHECK (order_no<>'')
);
COMMENT ON TABLE plan.sales IS '销售订单';
COMMENT ON COLUMN plan.sales.org_id IS '组织 / org_id';
COMMENT ON COLUMN plan.sales.customer IS '客户号';
COMMENT ON COLUMN plan.sales.period IS '考核期初';
COMMENT ON COLUMN plan.sales.order_no IS '销售单号';
ALTER TABLE plan.sales ENABLE ROW LEVEL SECURITY;
ALTER TABLE plan.sales FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON plan.sales USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 销售行
CREATE TABLE plan.line (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  sales_id uuid NOT NULL,
  material_id uuid NOT NULL,
  seq bigint NOT NULL,
  due_at timestamptz NOT NULL,
  qty numeric(22,6) NOT NULL,
  open_qty numeric(22,6) NOT NULL,
  price numeric(22,6),
  currency varchar(3),
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,sales_id,seq),
  CHECK (seq>0),
  CHECK (qty>0),
  CHECK (qty<>'NaN'),
  CHECK (open_qty>=0),
  CHECK (open_qty<>'NaN'),
  CHECK (price>=0),
  CHECK (price<>'NaN'),
  CHECK (currency ~ '^[A-Z]{3}$'),
  CHECK ((price IS NULL)=(currency IS NULL) AND open_qty<=qty)
);
COMMENT ON TABLE plan.line IS '销售行';
COMMENT ON COLUMN plan.line.sales_id IS '销售订单 / sales_id';
COMMENT ON COLUMN plan.line.material_id IS '物料 / material_id';
COMMENT ON COLUMN plan.line.seq IS '行号';
COMMENT ON COLUMN plan.line.due_at IS '承诺交期';
COMMENT ON COLUMN plan.line.qty IS '订购量';
COMMENT ON COLUMN plan.line.open_qty IS '未交量';
COMMENT ON COLUMN plan.line.price IS '基本单位净价';
COMMENT ON COLUMN plan.line.currency IS '币种';
CREATE INDEX ON plan.line (tenant_id,due_at);
CREATE INDEX ON plan.line (tenant_id,material_id);
ALTER TABLE plan.line ENABLE ROW LEVEL SECURITY;
ALTER TABLE plan.line FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON plan.line USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 工单分配
CREATE TABLE plan.peg (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  line_id uuid NOT NULL,
  work_id uuid NOT NULL,
  snapshot_id uuid NOT NULL,
  qty numeric(22,6) NOT NULL,
  need_at timestamptz NOT NULL,
  seq bigint NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,line_id,snapshot_id,seq),
  CHECK (qty>0),
  CHECK (qty<>'NaN'),
  CHECK (seq>0)
);
COMMENT ON TABLE plan.peg IS '工单分配';
COMMENT ON COLUMN plan.peg.line_id IS '销售行 / line_id';
COMMENT ON COLUMN plan.peg.work_id IS '工单 / work_id';
COMMENT ON COLUMN plan.peg.snapshot_id IS '业务快照 / snapshot_id';
COMMENT ON COLUMN plan.peg.qty IS '分配量';
COMMENT ON COLUMN plan.peg.need_at IS '需求时刻';
COMMENT ON COLUMN plan.peg.seq IS '顺序';
CREATE INDEX ON plan.peg (tenant_id,work_id);
CREATE INDEX ON plan.peg (tenant_id,snapshot_id);
ALTER TABLE plan.peg ENABLE ROW LEVEL SECURITY;
ALTER TABLE plan.peg FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON plan.peg USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 签收行
CREATE TABLE plan.pod (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  line_id uuid NOT NULL,
  external text NOT NULL,
  qty numeric(22,6) NOT NULL,
  signed_at timestamptz NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,external),
  CHECK (external<>''),
  CHECK (qty>0),
  CHECK (qty<>'NaN')
);
COMMENT ON TABLE plan.pod IS '签收行';
COMMENT ON COLUMN plan.pod.line_id IS '销售行 / line_id';
COMMENT ON COLUMN plan.pod.external IS '签收回执行键';
COMMENT ON COLUMN plan.pod.qty IS '有效签收量';
COMMENT ON COLUMN plan.pod.signed_at IS '实际签收';
CREATE INDEX ON plan.pod (tenant_id,line_id,signed_at);
ALTER TABLE plan.pod ENABLE ROW LEVEL SECURITY;
ALTER TABLE plan.pod FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON plan.pod USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 快照来源
CREATE TABLE plan.member (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  snapshot_id uuid NOT NULL,
  batch_id uuid NOT NULL,
  from_seq bigint NOT NULL,
  to_seq bigint NOT NULL,
  rev text NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,snapshot_id,batch_id),
  CHECK (from_seq>=0),
  CHECK (to_seq>=0),
  CHECK (rev<>''),
  CHECK (to_seq>=from_seq)
);
COMMENT ON TABLE plan.member IS '快照来源';
COMMENT ON COLUMN plan.member.snapshot_id IS '业务快照 / snapshot_id';
COMMENT ON COLUMN plan.member.batch_id IS '接入批次 / batch_id';
COMMENT ON COLUMN plan.member.from_seq IS '覆盖起点';
COMMENT ON COLUMN plan.member.to_seq IS '覆盖终点';
COMMENT ON COLUMN plan.member.rev IS '来源版本';
CREATE INDEX ON plan.member (tenant_id,batch_id);
ALTER TABLE plan.member ENABLE ROW LEVEL SECURITY;
ALTER TABLE plan.member FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON plan.member USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 工序占用
CREATE TABLE plan.load (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  capacity_id uuid NOT NULL,
  work_id uuid NOT NULL,
  seq bigint NOT NULL,
  hours numeric(22,6) NOT NULL,
  frozen numeric(22,6) NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,capacity_id,work_id,seq),
  CHECK (seq>0),
  CHECK (hours>0),
  CHECK (hours<>'NaN'),
  CHECK (frozen>=0),
  CHECK (frozen<>'NaN'),
  CHECK (frozen<=hours)
);
COMMENT ON TABLE plan.load IS '工序占用';
COMMENT ON COLUMN plan.load.capacity_id IS '产能时段 / capacity_id';
COMMENT ON COLUMN plan.load.work_id IS '工单 / work_id';
COMMENT ON COLUMN plan.load.seq IS '工序号';
COMMENT ON COLUMN plan.load.hours IS '使用工时';
COMMENT ON COLUMN plan.load.frozen IS '冻结工时';
CREATE INDEX ON plan.load (tenant_id,work_id);
ALTER TABLE plan.load ENABLE ROW LEVEL SECURITY;
ALTER TABLE plan.load FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON plan.load USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 调拨占用
CREATE TABLE plan.pick (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  stock_id uuid NOT NULL,
  move_id uuid NOT NULL,
  external text NOT NULL,
  qty numeric(22,6) NOT NULL,
  released numeric(22,6) NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,external),
  CHECK (external<>''),
  CHECK (qty>0),
  CHECK (qty<>'NaN'),
  CHECK (released>=0),
  CHECK (released<>'NaN'),
  CHECK (released<=qty)
);
COMMENT ON TABLE plan.pick IS '调拨占用';
COMMENT ON COLUMN plan.pick.stock_id IS '库存批次 / stock_id';
COMMENT ON COLUMN plan.pick.move_id IS '调拨行 / move_id';
COMMENT ON COLUMN plan.pick.external IS '占用回执行键';
COMMENT ON COLUMN plan.pick.qty IS '占用量';
COMMENT ON COLUMN plan.pick.released IS '已释放量';
CREATE INDEX ON plan.pick (tenant_id,stock_id);
CREATE INDEX ON plan.pick (tenant_id,move_id);
ALTER TABLE plan.pick ENABLE ROW LEVEL SECURITY;
ALTER TABLE plan.pick FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON plan.pick USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 预计供给分配
CREATE TABLE plan.supply (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  promise_id uuid NOT NULL,
  need_id uuid NOT NULL,
  snapshot_id uuid NOT NULL,
  qty numeric(22,6) NOT NULL,
  available_at timestamptz NOT NULL,
  replaced numeric(22,6) NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,promise_id,need_id,snapshot_id),
  CHECK (qty>0),
  CHECK (qty<>'NaN'),
  CHECK (replaced>=0),
  CHECK (replaced<>'NaN'),
  CHECK (replaced<=qty)
);
COMMENT ON TABLE plan.supply IS '预计供给分配';
COMMENT ON COLUMN plan.supply.promise_id IS '承诺修订 / promise_id';
COMMENT ON COLUMN plan.supply.need_id IS '物料需求 / need_id';
COMMENT ON COLUMN plan.supply.snapshot_id IS '业务快照 / snapshot_id';
COMMENT ON COLUMN plan.supply.qty IS '分配量';
COMMENT ON COLUMN plan.supply.available_at IS '可用时间';
COMMENT ON COLUMN plan.supply.replaced IS '已由实收替代';
CREATE INDEX ON plan.supply (tenant_id,need_id);
CREATE INDEX ON plan.supply (tenant_id,snapshot_id);
ALTER TABLE plan.supply ENABLE ROW LEVEL SECURITY;
ALTER TABLE plan.supply FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON plan.supply USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 计量换算
CREATE TABLE plan.conversion (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  material_id uuid NOT NULL,
  uom text NOT NULL,
  factor numeric(22,6) NOT NULL,
  valid_from timestamptz NOT NULL,
  valid_to timestamptz,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,material_id,uom,valid_from),
  CHECK (uom<>''),
  CHECK (factor>0),
  CHECK (factor<>'NaN'),
  CHECK (valid_to>valid_from)
);
COMMENT ON TABLE plan.conversion IS '计量换算';
COMMENT ON COLUMN plan.conversion.material_id IS '物料 / material_id';
COMMENT ON COLUMN plan.conversion.uom IS '来源单位';
COMMENT ON COLUMN plan.conversion.factor IS '乘数转基本单位';
COMMENT ON COLUMN plan.conversion.valid_from IS '生效时刻';
COMMENT ON COLUMN plan.conversion.valid_to IS '排他截止';
ALTER TABLE plan.conversion ENABLE ROW LEVEL SECURITY;
ALTER TABLE plan.conversion FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON plan.conversion USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 履约节点
CREATE TABLE logi.site (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  org_id uuid NOT NULL,
  code text NOT NULL,
  kind text NOT NULL,
  zone text NOT NULL,
  calendar text NOT NULL,
  lat numeric(22,6),
  lon numeric(22,6),
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,org_id,code),
  CHECK (code<>''),
  CHECK (kind<>''),
  CHECK (zone<>''),
  CHECK (calendar<>''),
  CHECK (lat<>'NaN'),
  CHECK (lon<>'NaN'),
  CHECK ((lat IS NULL)=(lon IS NULL) AND lat BETWEEN -90 AND 90 AND lon BETWEEN -180 AND 180)
);
COMMENT ON TABLE logi.site IS '履约节点';
COMMENT ON COLUMN logi.site.org_id IS '组织 / org_id';
COMMENT ON COLUMN logi.site.code IS '节点编码';
COMMENT ON COLUMN logi.site.kind IS '节点类型';
COMMENT ON COLUMN logi.site.zone IS '时区名';
COMMENT ON COLUMN logi.site.calendar IS '日历';
COMMENT ON COLUMN logi.site.lat IS '纬度';
COMMENT ON COLUMN logi.site.lon IS '经度';
ALTER TABLE logi.site ENABLE ROW LEVEL SECURITY;
ALTER TABLE logi.site FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON logi.site USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 库存批次
CREATE TABLE logi.stock (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  site_id uuid NOT NULL,
  material_id uuid NOT NULL,
  bin_code text NOT NULL,
  lot text NOT NULL,
  good numeric(22,6) NOT NULL,
  blocked numeric(22,6) NOT NULL,
  reserved numeric(22,6) NOT NULL,
  rev bigint NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,site_id,material_id,bin_code,lot),
  CHECK (bin_code<>''),
  CHECK (lot<>''),
  CHECK (good>=0),
  CHECK (good<>'NaN'),
  CHECK (blocked>=0),
  CHECK (blocked<>'NaN'),
  CHECK (reserved>=0),
  CHECK (reserved<>'NaN'),
  CHECK (rev>=0),
  CHECK (reserved+blocked<=good)
);
COMMENT ON TABLE logi.stock IS '库存批次';
COMMENT ON COLUMN logi.stock.site_id IS '履约节点 / site_id';
COMMENT ON COLUMN logi.stock.material_id IS '物料 / material_id';
COMMENT ON COLUMN logi.stock.bin_code IS '库位';
COMMENT ON COLUMN logi.stock.lot IS '批号';
COMMENT ON COLUMN logi.stock.good IS '合格总量';
COMMENT ON COLUMN logi.stock.blocked IS '良品内互斥冻结隔离量';
COMMENT ON COLUMN logi.stock.reserved IS '合格中已预留';
COMMENT ON COLUMN logi.stock.rev IS '来源版本';
CREATE INDEX ON logi.stock (tenant_id,material_id,site_id);
ALTER TABLE logi.stock ENABLE ROW LEVEL SECURITY;
ALTER TABLE logi.stock FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON logi.stock USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 需求占用
CREATE TABLE logi.reserve (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  need_id uuid NOT NULL,
  stock_id uuid NOT NULL,
  external text NOT NULL,
  qty numeric(22,6) NOT NULL,
  held_at timestamptz NOT NULL,
  released_at timestamptz,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,external),
  CHECK (external<>''),
  CHECK (qty>0),
  CHECK (qty<>'NaN'),
  CHECK (released_at>=held_at)
);
COMMENT ON TABLE logi.reserve IS '需求占用';
COMMENT ON COLUMN logi.reserve.need_id IS '物料需求 / need_id';
COMMENT ON COLUMN logi.reserve.stock_id IS '库存批次 / stock_id';
COMMENT ON COLUMN logi.reserve.external IS '仓储占用号';
COMMENT ON COLUMN logi.reserve.qty IS '预留量';
COMMENT ON COLUMN logi.reserve.held_at IS '占用时刻';
COMMENT ON COLUMN logi.reserve.released_at IS '释放时刻';
CREATE INDEX ON logi.reserve (tenant_id,stock_id,released_at);
CREATE INDEX ON logi.reserve (tenant_id,need_id);
ALTER TABLE logi.reserve ENABLE ROW LEVEL SECURITY;
ALTER TABLE logi.reserve FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON logi.reserve USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 补货申请
CREATE TABLE logi.replen (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  material_id uuid NOT NULL,
  site_id uuid NOT NULL,
  qty numeric(22,6) NOT NULL,
  min_qty numeric(22,6) NOT NULL,
  pack_size numeric(22,6) NOT NULL,
  due_at timestamptz NOT NULL,
  snapshot_id uuid NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,material_id,site_id,snapshot_id,due_at),
  CHECK (qty>0),
  CHECK (qty<>'NaN'),
  CHECK (min_qty>=0),
  CHECK (min_qty<>'NaN'),
  CHECK (pack_size>0),
  CHECK (pack_size<>'NaN')
);
COMMENT ON TABLE logi.replen IS '补货申请';
COMMENT ON COLUMN logi.replen.material_id IS '物料 / material_id';
COMMENT ON COLUMN logi.replen.site_id IS '履约节点 / site_id';
COMMENT ON COLUMN logi.replen.qty IS '建议量';
COMMENT ON COLUMN logi.replen.min_qty IS '起订量';
COMMENT ON COLUMN logi.replen.pack_size IS '包装量';
COMMENT ON COLUMN logi.replen.due_at IS '最晚到货';
COMMENT ON COLUMN logi.replen.snapshot_id IS '业务快照 / snapshot_id';
CREATE INDEX ON logi.replen (tenant_id,site_id);
CREATE INDEX ON logi.replen (tenant_id,snapshot_id);
ALTER TABLE logi.replen ENABLE ROW LEVEL SECURITY;
ALTER TABLE logi.replen FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON logi.replen USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 调拨行
CREATE TABLE logi.move (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  origin_id uuid NOT NULL,
  target_id uuid NOT NULL,
  material_id uuid NOT NULL,
  action_id uuid,
  ref_no text NOT NULL,
  qty numeric(22,6) NOT NULL,
  lost numeric(22,6) NOT NULL DEFAULT 0 CHECK(lost>=0),
  returned numeric(22,6) NOT NULL DEFAULT 0 CHECK(returned>=0),
  cancelled numeric(22,6) NOT NULL DEFAULT 0 CHECK(cancelled>=0),
  shipped numeric(22,6) NOT NULL,
  received numeric(22,6) NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,ref_no),
  CHECK (ref_no<>''),
  CHECK (qty>0),
  CHECK (qty<>'NaN'),
  CHECK (shipped>=0),
  CHECK (shipped<>'NaN'),
  CHECK (received>=0),
  CHECK (received<>'NaN'),
  CHECK (origin_id<>target_id AND received+lost+returned<=shipped AND shipped+cancelled<=qty)
);
COMMENT ON TABLE logi.move IS '调拨行';
COMMENT ON COLUMN logi.move.origin_id IS '履约节点 / origin_id';
COMMENT ON COLUMN logi.move.target_id IS '履约节点 / target_id';
COMMENT ON COLUMN logi.move.material_id IS '物料 / material_id';
COMMENT ON COLUMN logi.move.action_id IS '执行动作 / action_id';
COMMENT ON COLUMN logi.move.ref_no IS '调拨行号';
COMMENT ON COLUMN logi.move.qty IS '申请数量';
COMMENT ON COLUMN logi.move.shipped IS '已发数量';
COMMENT ON COLUMN logi.move.received IS '累计实收';
CREATE INDEX ON logi.move (tenant_id,target_id,material_id);
CREATE INDEX ON logi.move (tenant_id,origin_id);
CREATE INDEX ON logi.move (tenant_id,material_id);
CREATE INDEX ON logi.move (tenant_id,action_id);
ALTER TABLE logi.move ENABLE ROW LEVEL SECURITY;
ALTER TABLE logi.move FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON logi.move USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 收货行
CREATE TABLE logi.receipt (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  move_id uuid,
  lotplan_id uuid,
  external text NOT NULL,
  qty numeric(22,6) NOT NULL,
  released numeric(22,6) NOT NULL,
  rejected numeric(22,6) NOT NULL,
  received_at timestamptz NOT NULL,
  released_at timestamptz,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,external),
  CHECK (external<>''),
  CHECK (qty>0),
  CHECK (qty<>'NaN'),
  CHECK (released>=0),
  CHECK (released<>'NaN'),
  CHECK (rejected>=0),
  CHECK (rejected<>'NaN'),
  CHECK (num_nonnulls(move_id,lotplan_id)=1 AND released+rejected<=qty AND (released>0)=(released_at IS NOT NULL) AND released_at>=received_at)
);
COMMENT ON TABLE logi.receipt IS '收货行';
COMMENT ON COLUMN logi.receipt.move_id IS '调拨行 / move_id';
COMMENT ON COLUMN logi.receipt.lotplan_id IS '交付分段 / lotplan_id';
COMMENT ON COLUMN logi.receipt.external IS '来源单据行键';
COMMENT ON COLUMN logi.receipt.qty IS '实收量';
COMMENT ON COLUMN logi.receipt.released IS '放行量';
COMMENT ON COLUMN logi.receipt.rejected IS '拒收量';
COMMENT ON COLUMN logi.receipt.received_at IS '到货时刻';
COMMENT ON COLUMN logi.receipt.released_at IS '放行时刻';
CREATE INDEX ON logi.receipt (tenant_id,received_at);
CREATE INDEX ON logi.receipt (tenant_id,move_id);
CREATE INDEX ON logi.receipt (tenant_id,lotplan_id);
ALTER TABLE logi.receipt ENABLE ROW LEVEL SECURITY;
ALTER TABLE logi.receipt FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON logi.receipt USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 库存流水
CREATE TABLE logi.journal (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  stock_id uuid NOT NULL,
  receipt_id uuid,
  reversal_id uuid,
  external text NOT NULL,
  delta numeric(22,6) NOT NULL,
  before_state text NOT NULL,
  after_state text NOT NULL,
  occurred_at timestamptz NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,external),
  CHECK (external<>''),
  CHECK (delta<>'NaN'),
  CHECK (before_state<>''),
  CHECK (after_state<>'')
);
COMMENT ON TABLE logi.journal IS '库存流水';
COMMENT ON COLUMN logi.journal.stock_id IS '库存批次 / stock_id';
COMMENT ON COLUMN logi.journal.receipt_id IS '收货行 / receipt_id';
COMMENT ON COLUMN logi.journal.reversal_id IS '库存流水 / reversal_id';
COMMENT ON COLUMN logi.journal.external IS '来源流水键';
COMMENT ON COLUMN logi.journal.delta IS '数量变化';
COMMENT ON COLUMN logi.journal.before_state IS '原状态';
COMMENT ON COLUMN logi.journal.after_state IS '新状态';
COMMENT ON COLUMN logi.journal.occurred_at IS '过账时刻';
CREATE INDEX ON logi.journal (tenant_id,stock_id,occurred_at);
CREATE INDEX ON logi.journal (tenant_id,receipt_id);
CREATE INDEX ON logi.journal (tenant_id,reversal_id);
ALTER TABLE logi.journal ENABLE ROW LEVEL SECURITY;
ALTER TABLE logi.journal FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON logi.journal USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 运单
CREATE TABLE logi.shipment (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  ref_no text NOT NULL,
  mode text NOT NULL,
  carrier text NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,carrier,ref_no),
  CHECK (ref_no<>''),
  CHECK (mode<>''),
  CHECK (carrier<>'')
);
COMMENT ON TABLE logi.shipment IS '运单';
COMMENT ON COLUMN logi.shipment.ref_no IS '运单号';
COMMENT ON COLUMN logi.shipment.mode IS '运输方式';
COMMENT ON COLUMN logi.shipment.carrier IS '承运商';
ALTER TABLE logi.shipment ENABLE ROW LEVEL SECURITY;
ALTER TABLE logi.shipment FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON logi.shipment USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 运输段
CREATE TABLE logi.leg (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  shipment_id uuid NOT NULL,
  origin_id uuid NOT NULL,
  target_id uuid NOT NULL,
  seq bigint NOT NULL,
  planned_at timestamptz NOT NULL,
  eta timestamptz,
  actual_at timestamptz,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,shipment_id,seq),
  CHECK (seq>0),
  CHECK (origin_id<>target_id)
);
COMMENT ON TABLE logi.leg IS '运输段';
COMMENT ON COLUMN logi.leg.shipment_id IS '运单 / shipment_id';
COMMENT ON COLUMN logi.leg.origin_id IS '履约节点 / origin_id';
COMMENT ON COLUMN logi.leg.target_id IS '履约节点 / target_id';
COMMENT ON COLUMN logi.leg.seq IS '段号';
COMMENT ON COLUMN logi.leg.planned_at IS '计划到达';
COMMENT ON COLUMN logi.leg.eta IS '预计到达';
COMMENT ON COLUMN logi.leg.actual_at IS '实际到达';
CREATE INDEX ON logi.leg (tenant_id,eta);
CREATE INDEX ON logi.leg (tenant_id,origin_id);
CREATE INDEX ON logi.leg (tenant_id,target_id);
ALTER TABLE logi.leg ENABLE ROW LEVEL SECURITY;
ALTER TABLE logi.leg FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON logi.leg USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 装载分配
CREATE TABLE logi.cargo (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  shipment_id uuid NOT NULL,
  line_id uuid,
  lotplan_id uuid,
  move_id uuid,
  box text NOT NULL,
  seq bigint NOT NULL,
  qty numeric(22,6) NOT NULL,
  uom text NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,shipment_id,box,seq),
  CHECK (box<>''),
  CHECK (seq>0),
  CHECK (qty>0),
  CHECK (qty<>'NaN'),
  CHECK (uom<>''),
  CHECK (num_nonnulls(line_id,lotplan_id,move_id)=1)
);
COMMENT ON TABLE logi.cargo IS '装载分配';
COMMENT ON COLUMN logi.cargo.shipment_id IS '运单 / shipment_id';
COMMENT ON COLUMN logi.cargo.line_id IS '销售行 / line_id';
COMMENT ON COLUMN logi.cargo.lotplan_id IS '交付分段 / lotplan_id';
COMMENT ON COLUMN logi.cargo.move_id IS '调拨行 / move_id';
COMMENT ON COLUMN logi.cargo.box IS '箱号';
COMMENT ON COLUMN logi.cargo.seq IS '箱内序';
COMMENT ON COLUMN logi.cargo.qty IS '装载量';
COMMENT ON COLUMN logi.cargo.uom IS '单位';
CREATE INDEX ON logi.cargo (tenant_id,line_id);
CREATE INDEX ON logi.cargo (tenant_id,lotplan_id);
CREATE INDEX ON logi.cargo (tenant_id,move_id);
ALTER TABLE logi.cargo ENABLE ROW LEVEL SECURITY;
ALTER TABLE logi.cargo FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON logi.cargo USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 运输事件
CREATE TABLE logi.milestone (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  leg_id uuid NOT NULL,
  seq bigint NOT NULL,
  location text NOT NULL,
  occurred_at timestamptz NOT NULL,
  received_at timestamptz NOT NULL,
  zone text NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,leg_id,seq),
  CHECK (seq>=0),
  CHECK (location<>''),
  CHECK (zone<>'')
);
COMMENT ON TABLE logi.milestone IS '运输事件';
COMMENT ON COLUMN logi.milestone.leg_id IS '运输段 / leg_id';
COMMENT ON COLUMN logi.milestone.seq IS '来源序号';
COMMENT ON COLUMN logi.milestone.location IS '位置';
COMMENT ON COLUMN logi.milestone.occurred_at IS '实际发生';
COMMENT ON COLUMN logi.milestone.received_at IS '系统接收';
COMMENT ON COLUMN logi.milestone.zone IS '原始时区';
CREATE INDEX ON logi.milestone (tenant_id,leg_id,occurred_at);
ALTER TABLE logi.milestone ENABLE ROW LEVEL SECURITY;
ALTER TABLE logi.milestone FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON logi.milestone USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 预警策略
CREATE TABLE risk.policy (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  family text NOT NULL,
  rev bigint NOT NULL,
  thresholds jsonb NOT NULL,
  window_sec bigint NOT NULL,
  valid_from timestamptz NOT NULL,
  valid_to timestamptz,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,family,rev),
  CHECK (family<>''),
  CHECK (rev>0),
  CHECK (window_sec>0),
  CHECK (valid_to>valid_from)
);
COMMENT ON TABLE risk.policy IS '预警策略';
COMMENT ON COLUMN risk.policy.family IS '规则族';
COMMENT ON COLUMN risk.policy.rev IS '版本';
COMMENT ON COLUMN risk.policy.thresholds IS '阈值和单位';
COMMENT ON COLUMN risk.policy.window_sec IS '窗口秒数';
COMMENT ON COLUMN risk.policy.valid_from IS '生效时刻';
COMMENT ON COLUMN risk.policy.valid_to IS '排他截止';
ALTER TABLE risk.policy ENABLE ROW LEVEL SECURITY;
ALTER TABLE risk.policy FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON risk.policy USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 风险信号
CREATE TABLE risk.signal (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  policy_id uuid,
  risk_id uuid,
  origin text NOT NULL,
  external text NOT NULL,
  subject text NOT NULL,
  observed_at timestamptz NOT NULL,
  evidence text NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,origin,external),
  CHECK (origin<>''),
  CHECK (external<>''),
  CHECK (subject<>''),
  CHECK (evidence<>'')
);
COMMENT ON TABLE risk.signal IS '风险信号';
COMMENT ON COLUMN risk.signal.policy_id IS '预警策略 / policy_id';
COMMENT ON COLUMN risk.signal.risk_id IS '风险事件 / risk_id';
COMMENT ON COLUMN risk.signal.origin IS '来源';
COMMENT ON COLUMN risk.signal.external IS '信号号';
COMMENT ON COLUMN risk.signal.subject IS '主体键';
COMMENT ON COLUMN risk.signal.observed_at IS '证据时刻';
COMMENT ON COLUMN risk.signal.evidence IS '来源定位';
CREATE INDEX ON risk.signal (tenant_id,subject,observed_at);
CREATE INDEX ON risk.signal (tenant_id,policy_id);
CREATE INDEX ON risk.signal (tenant_id,risk_id);
ALTER TABLE risk.signal ENABLE ROW LEVEL SECURITY;
ALTER TABLE risk.signal FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON risk.signal USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 风险事件
CREATE TABLE risk.risk (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  org_id uuid NOT NULL,
  owner_id uuid,
  fingerprint text NOT NULL,
  level bigint NOT NULL,
  detected_at timestamptz NOT NULL,
  claimed_at timestamptz,
  closed_at timestamptz,
  state text NOT NULL,
  conclusion text,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,org_id,fingerprint,detected_at),
  CHECK (fingerprint<>''),
  CHECK (level>0),
  CHECK (state<>''),
  CHECK (conclusion<>''),
  CHECK (state IN ('open','active','closed') AND (state='closed')=(closed_at IS NOT NULL) AND (closed_at IS NULL OR conclusion IS NOT NULL) AND closed_at>=detected_at)
);
COMMENT ON TABLE risk.risk IS '风险事件';
COMMENT ON COLUMN risk.risk.org_id IS '组织 / org_id';
COMMENT ON COLUMN risk.risk.owner_id IS '人员 / owner_id';
COMMENT ON COLUMN risk.risk.fingerprint IS '业务指纹';
COMMENT ON COLUMN risk.risk.level IS '风险等级';
COMMENT ON COLUMN risk.risk.detected_at IS '首次检测';
COMMENT ON COLUMN risk.risk.claimed_at IS '首次认领';
COMMENT ON COLUMN risk.risk.closed_at IS '结案时间';
COMMENT ON COLUMN risk.risk.state IS '状态';
COMMENT ON COLUMN risk.risk.conclusion IS '结案依据';
CREATE INDEX ON risk.risk (tenant_id,org_id,state,level,detected_at);
CREATE INDEX ON risk.risk (tenant_id,owner_id);
ALTER TABLE risk.risk ENABLE ROW LEVEL SECURITY;
ALTER TABLE risk.risk FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON risk.risk USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 影响明细
CREATE TABLE risk.impact (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  risk_id uuid NOT NULL,
  line_id uuid NOT NULL,
  snapshot_id uuid NOT NULL,
  need_id uuid,
  supply_id uuid,
  path_key text NOT NULL,
  qty numeric(22,6) NOT NULL,
  from_at timestamptz NOT NULL,
  end_at timestamptz NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,risk_id,line_id,snapshot_id,path_key,from_at),
  CHECK (path_key<>''),
  CHECK (qty>0),
  CHECK (qty<>'NaN'),
  CHECK (end_at>from_at)
);
COMMENT ON TABLE risk.impact IS '影响明细';
COMMENT ON COLUMN risk.impact.risk_id IS '风险事件 / risk_id';
COMMENT ON COLUMN risk.impact.line_id IS '销售行 / line_id';
COMMENT ON COLUMN risk.impact.snapshot_id IS '业务快照 / snapshot_id';
COMMENT ON COLUMN risk.impact.need_id IS '物料需求 / need_id';
COMMENT ON COLUMN risk.impact.supply_id IS '预计供给分配 / supply_id';
COMMENT ON COLUMN risk.impact.path_key IS '路径键';
COMMENT ON COLUMN risk.impact.qty IS '影响量';
COMMENT ON COLUMN risk.impact.from_at IS '影响起';
COMMENT ON COLUMN risk.impact.end_at IS '影响止';
CREATE INDEX ON risk.impact (tenant_id,snapshot_id,line_id);
CREATE INDEX ON risk.impact (tenant_id,line_id);
CREATE INDEX ON risk.impact (tenant_id,need_id);
CREATE INDEX ON risk.impact (tenant_id,supply_id);
ALTER TABLE risk.impact ENABLE ROW LEVEL SECURITY;
ALTER TABLE risk.impact FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON risk.impact USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 协同任务
CREATE TABLE risk.task (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  risk_id uuid,
  owner_id uuid,
  due_at timestamptz NOT NULL,
  claimed_at timestamptz,
  state text NOT NULL,
  reason text,
  proof text,
  PRIMARY KEY (tenant_id,id),
  CHECK (state<>''),
  CHECK (reason<>''),
  CHECK (proof<>'')
);
COMMENT ON TABLE risk.task IS '协同任务';
COMMENT ON COLUMN risk.task.risk_id IS '风险事件 / risk_id';
COMMENT ON COLUMN risk.task.owner_id IS '人员 / owner_id';
COMMENT ON COLUMN risk.task.due_at IS '原始时限';
COMMENT ON COLUMN risk.task.claimed_at IS '首次认领';
COMMENT ON COLUMN risk.task.state IS '进度';
COMMENT ON COLUMN risk.task.reason IS '转派原因';
COMMENT ON COLUMN risk.task.proof IS '办结凭据';
CREATE INDEX ON risk.task (tenant_id,owner_id,state,due_at);
CREATE INDEX ON risk.task (tenant_id,risk_id);
ALTER TABLE risk.task ENABLE ROW LEVEL SECURITY;
ALTER TABLE risk.task FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON risk.task USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 消息投递
CREATE TABLE risk.notice (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  task_id uuid,
  recipient_id uuid NOT NULL,
  channel text NOT NULL,
  stage text NOT NULL,
  dedup text NOT NULL,
  receipt text,
  read_at timestamptz,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,recipient_id,channel,stage,dedup),
  CHECK (channel<>''),
  CHECK (stage<>''),
  CHECK (dedup<>''),
  CHECK (receipt<>'')
);
COMMENT ON TABLE risk.notice IS '消息投递';
COMMENT ON COLUMN risk.notice.task_id IS '协同任务 / task_id';
COMMENT ON COLUMN risk.notice.recipient_id IS '人员 / recipient_id';
COMMENT ON COLUMN risk.notice.channel IS '渠道';
COMMENT ON COLUMN risk.notice.stage IS '环节';
COMMENT ON COLUMN risk.notice.dedup IS '业务去重键';
COMMENT ON COLUMN risk.notice.receipt IS '送达回执';
COMMENT ON COLUMN risk.notice.read_at IS '阅读时刻';
CREATE INDEX ON risk.notice (tenant_id,recipient_id,read_at);
CREATE INDEX ON risk.notice (tenant_id,task_id);
ALTER TABLE risk.notice ENABLE ROW LEVEL SECURITY;
ALTER TABLE risk.notice FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON risk.notice USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 协作时间线
CREATE TABLE risk.timeline (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  task_id uuid NOT NULL,
  actor_id uuid NOT NULL,
  event_type text NOT NULL,
  reason text NOT NULL,
  occurred_at timestamptz NOT NULL,
  PRIMARY KEY (tenant_id,id),
  CHECK (event_type<>''),
  CHECK (reason<>'')
);
COMMENT ON TABLE risk.timeline IS '协作时间线';
COMMENT ON COLUMN risk.timeline.task_id IS '协同任务 / task_id';
COMMENT ON COLUMN risk.timeline.actor_id IS '人员 / actor_id';
COMMENT ON COLUMN risk.timeline.event_type IS '动作';
COMMENT ON COLUMN risk.timeline.reason IS '操作说明';
COMMENT ON COLUMN risk.timeline.occurred_at IS '发生时间';
CREATE INDEX ON risk.timeline (tenant_id,task_id,occurred_at);
CREATE INDEX ON risk.timeline (tenant_id,actor_id);
ALTER TABLE risk.timeline ENABLE ROW LEVEL SECURITY;
ALTER TABLE risk.timeline FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON risk.timeline USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 个人视图
CREATE TABLE risk.preference (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  person_id uuid NOT NULL,
  org_id uuid NOT NULL,
  name text NOT NULL,
  filters jsonb NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,person_id,org_id,name),
  CHECK (name<>'')
);
COMMENT ON TABLE risk.preference IS '个人视图';
COMMENT ON COLUMN risk.preference.person_id IS '人员 / person_id';
COMMENT ON COLUMN risk.preference.org_id IS '组织 / org_id';
COMMENT ON COLUMN risk.preference.name IS '视图名';
COMMENT ON COLUMN risk.preference.filters IS '筛选条件';
CREATE INDEX ON risk.preference (tenant_id,org_id);
ALTER TABLE risk.preference ENABLE ROW LEVEL SECURITY;
ALTER TABLE risk.preference FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON risk.preference USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 模拟情景
CREATE TABLE decide.scene (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  risk_id uuid NOT NULL,
  snapshot_id uuid NOT NULL,
  creator_id uuid NOT NULL,
  assumptions jsonb NOT NULL,
  limits jsonb NOT NULL,
  base_hash text NOT NULL,
  PRIMARY KEY (tenant_id,id),
  CHECK (base_hash<>'')
);
COMMENT ON TABLE decide.scene IS '模拟情景';
COMMENT ON COLUMN decide.scene.risk_id IS '风险事件 / risk_id';
COMMENT ON COLUMN decide.scene.snapshot_id IS '业务快照 / snapshot_id';
COMMENT ON COLUMN decide.scene.creator_id IS '人员 / creator_id';
COMMENT ON COLUMN decide.scene.assumptions IS '情景参数';
COMMENT ON COLUMN decide.scene.limits IS '硬约束';
COMMENT ON COLUMN decide.scene.base_hash IS '基线摘要';
CREATE INDEX ON decide.scene (tenant_id,risk_id,created_at);
CREATE INDEX ON decide.scene (tenant_id,snapshot_id);
CREATE INDEX ON decide.scene (tenant_id,creator_id);
ALTER TABLE decide.scene ENABLE ROW LEVEL SECURITY;
ALTER TABLE decide.scene FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON decide.scene USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 处置方案
CREATE TABLE decide.plan (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  scene_id uuid NOT NULL,
  seq bigint NOT NULL,
  cost numeric(22,6) NOT NULL,
  currency varchar(3) NOT NULL,
  affected jsonb NOT NULL,
  shortage numeric(22,6) NOT NULL,
  feasible boolean NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,scene_id,seq),
  CHECK (seq>0),
  CHECK (cost>=0),
  CHECK (cost<>'NaN'),
  CHECK (currency ~ '^[A-Z]{3}$'),
  CHECK (shortage>=0),
  CHECK (shortage<>'NaN')
);
COMMENT ON TABLE decide.plan IS '处置方案';
COMMENT ON COLUMN decide.plan.scene_id IS '模拟情景 / scene_id';
COMMENT ON COLUMN decide.plan.seq IS '候选号';
COMMENT ON COLUMN decide.plan.cost IS '增量成本';
COMMENT ON COLUMN decide.plan.currency IS '币种';
COMMENT ON COLUMN decide.plan.affected IS '影响行明细';
COMMENT ON COLUMN decide.plan.shortage IS '未满足量';
COMMENT ON COLUMN decide.plan.feasible IS '全部约束通过';
ALTER TABLE decide.plan ENABLE ROW LEVEL SECURITY;
ALTER TABLE decide.plan FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON decide.plan USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 审批实例
CREATE TABLE decide.approval (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  plan_id uuid,
  move_id uuid,
  replen_id uuid,
  route_id uuid NOT NULL,
  applicant_id uuid NOT NULL,
  digest text NOT NULL,
  chain jsonb NOT NULL,
  state text NOT NULL,
  expires_at timestamptz NOT NULL,
  PRIMARY KEY (tenant_id,id),
  CHECK (digest<>''),
  CHECK (state<>''),
  CHECK (num_nonnulls(plan_id,move_id,replen_id)=1 AND state IN ('pending','approved','rejected','void'))
);
COMMENT ON TABLE decide.approval IS '审批实例';
COMMENT ON COLUMN decide.approval.plan_id IS '处置方案 / plan_id';
COMMENT ON COLUMN decide.approval.move_id IS '调拨行 / move_id';
COMMENT ON COLUMN decide.approval.replen_id IS '补货申请 / replen_id';
COMMENT ON COLUMN decide.approval.route_id IS '审批策略 / route_id';
COMMENT ON COLUMN decide.approval.applicant_id IS '人员 / applicant_id';
COMMENT ON COLUMN decide.approval.digest IS '冻结申请摘要';
COMMENT ON COLUMN decide.approval.chain IS '审批链';
COMMENT ON COLUMN decide.approval.state IS '审批状态';
COMMENT ON COLUMN decide.approval.expires_at IS '授权截止';
CREATE INDEX ON decide.approval (tenant_id,applicant_id,state);
CREATE INDEX ON decide.approval (tenant_id,plan_id);
CREATE INDEX ON decide.approval (tenant_id,move_id);
CREATE INDEX ON decide.approval (tenant_id,replen_id);
CREATE INDEX ON decide.approval (tenant_id,route_id);
ALTER TABLE decide.approval ENABLE ROW LEVEL SECURITY;
ALTER TABLE decide.approval FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON decide.approval USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 审批意见
CREATE TABLE decide.vote (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  approval_id uuid NOT NULL,
  reviewer_id uuid NOT NULL,
  step bigint NOT NULL,
  verdict text NOT NULL,
  reason text NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,approval_id,step,reviewer_id),
  CHECK (step>0),
  CHECK (verdict<>''),
  CHECK (reason<>''),
  CHECK (verdict IN ('approve','reject'))
);
COMMENT ON TABLE decide.vote IS '审批意见';
COMMENT ON COLUMN decide.vote.approval_id IS '审批实例 / approval_id';
COMMENT ON COLUMN decide.vote.reviewer_id IS '人员 / reviewer_id';
COMMENT ON COLUMN decide.vote.step IS '步骤';
COMMENT ON COLUMN decide.vote.verdict IS '意见';
COMMENT ON COLUMN decide.vote.reason IS '审批说明';
CREATE INDEX ON decide.vote (tenant_id,reviewer_id);
ALTER TABLE decide.vote ENABLE ROW LEVEL SECURITY;
ALTER TABLE decide.vote FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON decide.vote USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 执行动作
CREATE TABLE decide.action (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  approval_id uuid NOT NULL,
  request_key text NOT NULL,
  target text NOT NULL,
  seq bigint NOT NULL,
  payload jsonb NOT NULL,
  state text NOT NULL,
  retry_at timestamptz,
  reversal_id uuid,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,request_key),
  UNIQUE (tenant_id,approval_id,seq),
  CHECK (request_key<>''),
  CHECK (target<>''),
  CHECK (seq>0),
  CHECK (state<>''),
  CHECK (state IN ('ready','sent','unknown','done','failed','void'))
);
COMMENT ON TABLE decide.action IS '执行动作';
COMMENT ON COLUMN decide.action.approval_id IS '审批实例 / approval_id';
COMMENT ON COLUMN decide.action.request_key IS '请求号';
COMMENT ON COLUMN decide.action.target IS '目标系统';
COMMENT ON COLUMN decide.action.seq IS '动作序号';
COMMENT ON COLUMN decide.action.payload IS '不可变参数';
COMMENT ON COLUMN decide.action.state IS '执行状态';
COMMENT ON COLUMN decide.action.retry_at IS '下次核验';
COMMENT ON COLUMN decide.action.reversal_id IS '执行动作 / reversal_id';
CREATE INDEX ON decide.action (tenant_id,state,retry_at);
CREATE INDEX ON decide.action (tenant_id,reversal_id);
ALTER TABLE decide.action ENABLE ROW LEVEL SECURITY;
ALTER TABLE decide.action FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON decide.action USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 执行回执
CREATE TABLE decide.ack (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  action_id uuid NOT NULL,
  external text NOT NULL,
  state text NOT NULL,
  rev bigint NOT NULL,
  event_key text NOT NULL,
  evidence text NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,event_key),
  UNIQUE (tenant_id,external,rev),
  CHECK (external<>''),
  CHECK (state<>''),
  CHECK (rev>0),
  CHECK (event_key<>''),
  CHECK (evidence<>'')
);
COMMENT ON TABLE decide.ack IS '执行回执';
COMMENT ON COLUMN decide.ack.action_id IS '执行动作 / action_id';
COMMENT ON COLUMN decide.ack.external IS '外部交易行键';
COMMENT ON COLUMN decide.ack.state IS '来源状态';
COMMENT ON COLUMN decide.ack.rev IS '回执修订';
COMMENT ON COLUMN decide.ack.event_key IS '来源事件键';
COMMENT ON COLUMN decide.ack.evidence IS '回执文件键';
CREATE INDEX ON decide.ack (tenant_id,action_id,rev);
ALTER TABLE decide.ack ENABLE ROW LEVEL SECURITY;
ALTER TABLE decide.ack FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON decide.ack USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 归因基线
CREATE TABLE fin.baseline (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  org_id uuid NOT NULL,
  period date NOT NULL,
  cohort text NOT NULL,
  volume numeric(22,6) NOT NULL,
  rate numeric(22,6) NOT NULL,
  currency varchar(3) NOT NULL,
  snapshot_id uuid NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,org_id,period,cohort,snapshot_id,currency),
  CHECK (cohort<>''),
  CHECK (volume>0),
  CHECK (volume<>'NaN'),
  CHECK (rate>=0),
  CHECK (rate<>'NaN'),
  CHECK (currency ~ '^[A-Z]{3}$')
);
COMMENT ON TABLE fin.baseline IS '归因基线';
COMMENT ON COLUMN fin.baseline.org_id IS '组织 / org_id';
COMMENT ON COLUMN fin.baseline.period IS '对照期';
COMMENT ON COLUMN fin.baseline.cohort IS '可比组';
COMMENT ON COLUMN fin.baseline.volume IS '业务量';
COMMENT ON COLUMN fin.baseline.rate IS '基准费率';
COMMENT ON COLUMN fin.baseline.currency IS '币种';
COMMENT ON COLUMN fin.baseline.snapshot_id IS '业务快照 / snapshot_id';
CREATE INDEX ON fin.baseline (tenant_id,snapshot_id);
ALTER TABLE fin.baseline ENABLE ROW LEVEL SECURITY;
ALTER TABLE fin.baseline FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON fin.baseline USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 价值事件
CREATE TABLE fin.benefit (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  risk_id uuid,
  plan_id uuid,
  action_id uuid,
  baseline_id uuid,
  author_id uuid NOT NULL,
  kind text NOT NULL,
  cost numeric(22,6) NOT NULL,
  residual numeric(22,6) NOT NULL,
  overlap numeric(22,6) NOT NULL,
  gross numeric(22,6) NOT NULL,
  hours numeric(22,6) NOT NULL,
  currency varchar(3) NOT NULL,
  conclusion text NOT NULL,
  PRIMARY KEY (tenant_id,id),
  CHECK (kind<>''),
  CHECK (cost>=0),
  CHECK (cost<>'NaN'),
  CHECK (residual>=0),
  CHECK (residual<>'NaN'),
  CHECK (overlap>=0),
  CHECK (overlap<>'NaN'),
  CHECK (gross>=0),
  CHECK (gross<>'NaN'),
  CHECK (hours>=0),
  CHECK (hours<>'NaN'),
  CHECK (currency ~ '^[A-Z]{3}$'),
  CHECK (conclusion<>''),
  CHECK (kind IN ('direct','estimate','hours') AND (kind='hours' OR hours=0) AND (kind<>'hours' OR gross+cost+residual+overlap=0))
);
COMMENT ON TABLE fin.benefit IS '价值事件';
COMMENT ON COLUMN fin.benefit.risk_id IS '风险事件 / risk_id';
COMMENT ON COLUMN fin.benefit.plan_id IS '处置方案 / plan_id';
COMMENT ON COLUMN fin.benefit.action_id IS '执行动作 / action_id';
COMMENT ON COLUMN fin.benefit.baseline_id IS '归因基线 / baseline_id';
COMMENT ON COLUMN fin.benefit.author_id IS '人员 / author_id';
COMMENT ON COLUMN fin.benefit.kind IS '价值类型';
COMMENT ON COLUMN fin.benefit.cost IS '干预成本';
COMMENT ON COLUMN fin.benefit.residual IS '剩余损失';
COMMENT ON COLUMN fin.benefit.overlap IS '重叠金额';
COMMENT ON COLUMN fin.benefit.gross IS '毛节省或估损';
COMMENT ON COLUMN fin.benefit.hours IS '释放工时';
COMMENT ON COLUMN fin.benefit.currency IS '币种';
COMMENT ON COLUMN fin.benefit.conclusion IS '归因说明';
CREATE INDEX ON fin.benefit (tenant_id,risk_id,kind);
CREATE INDEX ON fin.benefit (tenant_id,plan_id);
CREATE INDEX ON fin.benefit (tenant_id,action_id);
CREATE INDEX ON fin.benefit (tenant_id,baseline_id);
CREATE INDEX ON fin.benefit (tenant_id,author_id);
ALTER TABLE fin.benefit ENABLE ROW LEVEL SECURITY;
ALTER TABLE fin.benefit FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON fin.benefit USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 凭证行
CREATE TABLE fin.voucher (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  org_id uuid NOT NULL,
  period date NOT NULL,
  ref_no text NOT NULL,
  seq bigint NOT NULL,
  item text NOT NULL,
  amount numeric(22,6) NOT NULL,
  currency varchar(3) NOT NULL,
  used numeric(22,6) NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,org_id,period,ref_no,seq),
  CHECK (ref_no<>''),
  CHECK (seq>0),
  CHECK (item<>''),
  CHECK (amount>0),
  CHECK (amount<>'NaN'),
  CHECK (currency ~ '^[A-Z]{3}$'),
  CHECK (used>=0),
  CHECK (used<>'NaN'),
  CHECK (used<=amount)
);
COMMENT ON TABLE fin.voucher IS '凭证行';
COMMENT ON COLUMN fin.voucher.org_id IS '组织 / org_id';
COMMENT ON COLUMN fin.voucher.period IS '会计期初';
COMMENT ON COLUMN fin.voucher.ref_no IS '凭证号';
COMMENT ON COLUMN fin.voucher.seq IS '行号';
COMMENT ON COLUMN fin.voucher.item IS '成本项';
COMMENT ON COLUMN fin.voucher.amount IS '可分摊额';
COMMENT ON COLUMN fin.voucher.currency IS '币种';
COMMENT ON COLUMN fin.voucher.used IS '累计已分';
ALTER TABLE fin.voucher ENABLE ROW LEVEL SECURITY;
ALTER TABLE fin.voucher FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON fin.voucher USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 凭证分摊
CREATE TABLE fin.share (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  value_id uuid NOT NULL,
  voucher_id uuid NOT NULL,
  reviewer_id uuid NOT NULL,
  amount numeric(22,6) NOT NULL,
  ref_no text NOT NULL,
  reversal_id uuid,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,ref_no),
  CHECK (amount>0),
  CHECK (amount<>'NaN'),
  CHECK (ref_no<>'')
);
COMMENT ON TABLE fin.share IS '凭证分摊';
COMMENT ON COLUMN fin.share.value_id IS '价值事件 / value_id';
COMMENT ON COLUMN fin.share.voucher_id IS '凭证行 / voucher_id';
COMMENT ON COLUMN fin.share.reviewer_id IS '人员 / reviewer_id';
COMMENT ON COLUMN fin.share.amount IS '分摊原币金额';
COMMENT ON COLUMN fin.share.ref_no IS '复核请求号';
COMMENT ON COLUMN fin.share.reversal_id IS '凭证分摊 / reversal_id';
CREATE INDEX ON fin.share (tenant_id,value_id,voucher_id);
CREATE INDEX ON fin.share (tenant_id,voucher_id);
CREATE INDEX ON fin.share (tenant_id,reviewer_id);
CREATE INDEX ON fin.share (tenant_id,reversal_id);
ALTER TABLE fin.share ENABLE ROW LEVEL SECURITY;
ALTER TABLE fin.share FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON fin.share USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 汇率快照
CREATE TABLE fin.fx (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  snapshot_id uuid NOT NULL,
  currency varchar(3) NOT NULL,
  target varchar(3) NOT NULL,
  rate numeric(22,6) NOT NULL,
  rate_day date NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,snapshot_id,currency,target,rate_day),
  CHECK (currency ~ '^[A-Z]{3}$'),
  CHECK (target ~ '^[A-Z]{3}$'),
  CHECK (rate>0),
  CHECK (rate<>'NaN')
);
COMMENT ON TABLE fin.fx IS '汇率快照';
COMMENT ON COLUMN fin.fx.snapshot_id IS '业务快照 / snapshot_id';
COMMENT ON COLUMN fin.fx.currency IS '原币';
COMMENT ON COLUMN fin.fx.target IS '报表币';
COMMENT ON COLUMN fin.fx.rate IS '折算乘数';
COMMENT ON COLUMN fin.fx.rate_day IS '适用日期';
ALTER TABLE fin.fx ENABLE ROW LEVEL SECURITY;
ALTER TABLE fin.fx FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON fin.fx USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 智能体
CREATE TABLE ai.agent (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  identity_id uuid NOT NULL,
  name text NOT NULL,
  rev bigint NOT NULL,
  trigger_rule jsonb NOT NULL,
  budget numeric(22,6) NOT NULL,
  currency varchar(3) NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,name,rev),
  CHECK (name<>''),
  CHECK (rev>0),
  CHECK (budget>=0),
  CHECK (budget<>'NaN'),
  CHECK (currency ~ '^[A-Z]{3}$')
);
COMMENT ON TABLE ai.agent IS '智能体';
COMMENT ON COLUMN ai.agent.identity_id IS '人员 / identity_id';
COMMENT ON COLUMN ai.agent.name IS '智能体名称';
COMMENT ON COLUMN ai.agent.rev IS '发布版';
COMMENT ON COLUMN ai.agent.trigger_rule IS '触发条件';
COMMENT ON COLUMN ai.agent.budget IS '单次费用上限';
COMMENT ON COLUMN ai.agent.currency IS '预算币种';
CREATE INDEX ON ai.agent (tenant_id,identity_id);
ALTER TABLE ai.agent ENABLE ROW LEVEL SECURITY;
ALTER TABLE ai.agent FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON ai.agent USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 运行实例
CREATE TABLE ai.run (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  agent_id uuid NOT NULL,
  actor_id uuid NOT NULL,
  risk_id uuid,
  snapshot_id uuid,
  model text NOT NULL,
  config_hash text NOT NULL,
  cost numeric(22,6) NOT NULL,
  currency varchar(3) NOT NULL,
  tokens bigint NOT NULL,
  outcome text NOT NULL,
  answer text,
  PRIMARY KEY (tenant_id,id),
  CHECK (model<>''),
  CHECK (config_hash<>''),
  CHECK (cost>=0),
  CHECK (cost<>'NaN'),
  CHECK (currency ~ '^[A-Z]{3}$'),
  CHECK (tokens>=0),
  CHECK (outcome<>''),
  CHECK (answer<>'')
);
COMMENT ON TABLE ai.run IS '运行实例';
COMMENT ON COLUMN ai.run.agent_id IS '智能体 / agent_id';
COMMENT ON COLUMN ai.run.actor_id IS '人员 / actor_id';
COMMENT ON COLUMN ai.run.risk_id IS '风险事件 / risk_id';
COMMENT ON COLUMN ai.run.snapshot_id IS '业务快照 / snapshot_id';
COMMENT ON COLUMN ai.run.model IS '模型及版本';
COMMENT ON COLUMN ai.run.config_hash IS '配置摘要';
COMMENT ON COLUMN ai.run.cost IS '费用';
COMMENT ON COLUMN ai.run.currency IS '币种';
COMMENT ON COLUMN ai.run.tokens IS '令牌总数';
COMMENT ON COLUMN ai.run.outcome IS '结果状态';
COMMENT ON COLUMN ai.run.answer IS '脱敏结果对象键';
CREATE INDEX ON ai.run (tenant_id,actor_id,created_at);
CREATE INDEX ON ai.run (tenant_id,agent_id);
CREATE INDEX ON ai.run (tenant_id,risk_id);
CREATE INDEX ON ai.run (tenant_id,snapshot_id);
ALTER TABLE ai.run ENABLE ROW LEVEL SECURITY;
ALTER TABLE ai.run FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON ai.run USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 工具调用
CREATE TABLE ai.tool_call (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  run_id uuid NOT NULL,
  approval_id uuid,
  step bigint NOT NULL,
  tool text NOT NULL,
  args_hash text NOT NULL,
  outcome text NOT NULL,
  request_key text NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,run_id,step),
  UNIQUE (tenant_id,request_key),
  CHECK (step>0),
  CHECK (tool<>''),
  CHECK (args_hash<>''),
  CHECK (outcome<>''),
  CHECK (request_key<>'')
);
COMMENT ON TABLE ai.tool_call IS '工具调用';
COMMENT ON COLUMN ai.tool_call.run_id IS '运行实例 / run_id';
COMMENT ON COLUMN ai.tool_call.approval_id IS '审批实例 / approval_id';
COMMENT ON COLUMN ai.tool_call.step IS '步骤';
COMMENT ON COLUMN ai.tool_call.tool IS '工具名';
COMMENT ON COLUMN ai.tool_call.args_hash IS '脱敏参数摘要';
COMMENT ON COLUMN ai.tool_call.outcome IS '调用结果';
COMMENT ON COLUMN ai.tool_call.request_key IS '调用号';
CREATE INDEX ON ai.tool_call (tenant_id,approval_id);
ALTER TABLE ai.tool_call ENABLE ROW LEVEL SECURITY;
ALTER TABLE ai.tool_call FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON ai.tool_call USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 知识条目
CREATE TABLE ai.doc (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  org_id uuid NOT NULL,
  reviewer_id uuid,
  source_key text NOT NULL,
  rev bigint NOT NULL,
  object_key text NOT NULL,
  valid_from timestamptz NOT NULL,
  valid_to timestamptz,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,org_id,source_key,rev),
  CHECK (source_key<>''),
  CHECK (rev>0),
  CHECK (object_key<>''),
  CHECK (valid_to>valid_from)
);
COMMENT ON TABLE ai.doc IS '知识条目';
COMMENT ON COLUMN ai.doc.org_id IS '组织 / org_id';
COMMENT ON COLUMN ai.doc.reviewer_id IS '人员 / reviewer_id';
COMMENT ON COLUMN ai.doc.source_key IS '来源';
COMMENT ON COLUMN ai.doc.rev IS '知识修订';
COMMENT ON COLUMN ai.doc.object_key IS '文件键';
COMMENT ON COLUMN ai.doc.valid_from IS '生效时刻';
COMMENT ON COLUMN ai.doc.valid_to IS '排他截止';
CREATE INDEX ON ai.doc (tenant_id,reviewer_id);
ALTER TABLE ai.doc ENABLE ROW LEVEL SECURITY;
ALTER TABLE ai.doc FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON ai.doc USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 证据引用
CREATE TABLE ai.cite (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  run_id uuid NOT NULL,
  doc_id uuid,
  locator text NOT NULL,
  fragment text NOT NULL,
  source_at timestamptz NOT NULL,
  invalid boolean NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,run_id,locator),
  CHECK (locator<>''),
  CHECK (fragment<>'')
);
COMMENT ON TABLE ai.cite IS '证据引用';
COMMENT ON COLUMN ai.cite.run_id IS '运行实例 / run_id';
COMMENT ON COLUMN ai.cite.doc_id IS '知识条目 / doc_id';
COMMENT ON COLUMN ai.cite.locator IS '证据定位';
COMMENT ON COLUMN ai.cite.fragment IS '脱敏片段';
COMMENT ON COLUMN ai.cite.source_at IS '来源时刻';
COMMENT ON COLUMN ai.cite.invalid IS '是否已失效';
CREATE INDEX ON ai.cite (tenant_id,doc_id);
ALTER TABLE ai.cite ENABLE ROW LEVEL SECURITY;
ALTER TABLE ai.cite FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON ai.cite USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 知识分段
CREATE TABLE ai.chunk (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  doc_id uuid NOT NULL,
  seq bigint NOT NULL,
  content text NOT NULL,
  vector_key text,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,doc_id,seq),
  CHECK (seq>0),
  CHECK (content<>''),
  CHECK (vector_key<>'')
);
COMMENT ON TABLE ai.chunk IS '知识分段';
COMMENT ON COLUMN ai.chunk.doc_id IS '知识条目 / doc_id';
COMMENT ON COLUMN ai.chunk.seq IS '段号';
COMMENT ON COLUMN ai.chunk.content IS '可检索正文';
COMMENT ON COLUMN ai.chunk.vector_key IS '向量索引键';
ALTER TABLE ai.chunk ENABLE ROW LEVEL SECURITY;
ALTER TABLE ai.chunk FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON ai.chunk USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 模型评测
CREATE TABLE ai.evaluation (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  snapshot_id uuid NOT NULL,
  model text NOT NULL,
  test_set text NOT NULL,
  scores jsonb NOT NULL,
  passed boolean NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,model,test_set,snapshot_id),
  CHECK (model<>''),
  CHECK (test_set<>'')
);
COMMENT ON TABLE ai.evaluation IS '模型评测';
COMMENT ON COLUMN ai.evaluation.snapshot_id IS '业务快照 / snapshot_id';
COMMENT ON COLUMN ai.evaluation.model IS '模型版本';
COMMENT ON COLUMN ai.evaluation.test_set IS '评测集版本';
COMMENT ON COLUMN ai.evaluation.scores IS '指标结果';
COMMENT ON COLUMN ai.evaluation.passed IS '达标标记';
CREATE INDEX ON ai.evaluation (tenant_id,snapshot_id);
ALTER TABLE ai.evaluation ENABLE ROW LEVEL SECURITY;
ALTER TABLE ai.evaluation FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON ai.evaluation USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 组织
CREATE TABLE gov.org (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  parent_id uuid,
  legal_no text NOT NULL,
  code text NOT NULL,
  zone text NOT NULL,
  valid_from timestamptz NOT NULL,
  valid_to timestamptz,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,code),
  CHECK (legal_no<>''),
  CHECK (code<>''),
  CHECK (zone<>''),
  CHECK (valid_to>valid_from AND parent_id<>id)
);
COMMENT ON TABLE gov.org IS '组织';
COMMENT ON COLUMN gov.org.parent_id IS '组织 / parent_id';
COMMENT ON COLUMN gov.org.legal_no IS '法人号';
COMMENT ON COLUMN gov.org.code IS '组织码';
COMMENT ON COLUMN gov.org.zone IS '业务时区';
COMMENT ON COLUMN gov.org.valid_from IS '生效时刻';
COMMENT ON COLUMN gov.org.valid_to IS '排他截止';
CREATE INDEX ON gov.org (tenant_id,parent_id);
ALTER TABLE gov.org ENABLE ROW LEVEL SECURITY;
ALTER TABLE gov.org FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON gov.org USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 人员
CREATE TABLE gov.person (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  identity_key text NOT NULL,
  state text NOT NULL,
  valid_from timestamptz NOT NULL,
  valid_to timestamptz,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,identity_key),
  CHECK (identity_key<>''),
  CHECK (state<>''),
  CHECK (valid_to>valid_from)
);
COMMENT ON TABLE gov.person IS '人员';
COMMENT ON COLUMN gov.person.identity_key IS '统一身份号';
COMMENT ON COLUMN gov.person.state IS '在职状态';
COMMENT ON COLUMN gov.person.valid_from IS '生效时刻';
COMMENT ON COLUMN gov.person.valid_to IS '排他截止';
ALTER TABLE gov.person ENABLE ROW LEVEL SECURITY;
ALTER TABLE gov.person FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON gov.person USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 角色授权
CREATE TABLE gov.role_grant (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  person_id uuid NOT NULL,
  org_id uuid NOT NULL,
  role_code text NOT NULL,
  actions jsonb NOT NULL,
  fields jsonb NOT NULL,
  valid_from timestamptz NOT NULL,
  valid_to timestamptz,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,person_id,org_id,role_code,valid_from),
  CHECK (role_code<>''),
  CHECK (valid_to>valid_from)
);
COMMENT ON TABLE gov.role_grant IS '角色授权';
COMMENT ON COLUMN gov.role_grant.person_id IS '人员 / person_id';
COMMENT ON COLUMN gov.role_grant.org_id IS '组织 / org_id';
COMMENT ON COLUMN gov.role_grant.role_code IS '岗位';
COMMENT ON COLUMN gov.role_grant.actions IS '动作列表';
COMMENT ON COLUMN gov.role_grant.fields IS '字段范围';
COMMENT ON COLUMN gov.role_grant.valid_from IS '生效时刻';
COMMENT ON COLUMN gov.role_grant.valid_to IS '排他截止';
CREATE INDEX ON gov.role_grant (tenant_id,org_id);
ALTER TABLE gov.role_grant ENABLE ROW LEVEL SECURITY;
ALTER TABLE gov.role_grant FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON gov.role_grant USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 审批策略
CREATE TABLE gov.route (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  org_id uuid NOT NULL,
  level bigint NOT NULL,
  min_amt numeric(22,6) NOT NULL,
  max_amt numeric(22,6),
  currency varchar(3) NOT NULL,
  steps jsonb NOT NULL,
  valid_from timestamptz NOT NULL,
  valid_to timestamptz,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,org_id,level,currency,min_amt,valid_from),
  CHECK (level>0),
  CHECK (min_amt>=0),
  CHECK (min_amt<>'NaN'),
  CHECK (max_amt>0),
  CHECK (max_amt<>'NaN'),
  CHECK (currency ~ '^[A-Z]{3}$'),
  CHECK (valid_to>valid_from AND max_amt>min_amt)
);
COMMENT ON TABLE gov.route IS '审批策略';
COMMENT ON COLUMN gov.route.org_id IS '组织 / org_id';
COMMENT ON COLUMN gov.route.level IS '风险等级';
COMMENT ON COLUMN gov.route.min_amt IS '金额下界';
COMMENT ON COLUMN gov.route.max_amt IS '排他上界';
COMMENT ON COLUMN gov.route.currency IS '币种';
COMMENT ON COLUMN gov.route.steps IS '审批顺序';
COMMENT ON COLUMN gov.route.valid_from IS '生效时刻';
COMMENT ON COLUMN gov.route.valid_to IS '排他截止';
ALTER TABLE gov.route ENABLE ROW LEVEL SECURITY;
ALTER TABLE gov.route FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON gov.route USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 审计记录
CREATE TABLE gov.audit (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  actor_id uuid,
  object_key text NOT NULL,
  operation text NOT NULL,
  decision text NOT NULL,
  reason text,
  trace text NOT NULL,
  digest text NOT NULL,
  PRIMARY KEY (tenant_id,id),
  CHECK (object_key<>''),
  CHECK (operation<>''),
  CHECK (decision<>''),
  CHECK (reason<>''),
  CHECK (trace<>''),
  CHECK (digest<>''),
  CHECK (decision IN ('allow','deny') AND (decision='allow' OR reason IS NOT NULL))
);
COMMENT ON TABLE gov.audit IS '审计记录';
COMMENT ON COLUMN gov.audit.actor_id IS '人员 / actor_id';
COMMENT ON COLUMN gov.audit.object_key IS '对象标识';
COMMENT ON COLUMN gov.audit.operation IS '动作';
COMMENT ON COLUMN gov.audit.decision IS '授权结果';
COMMENT ON COLUMN gov.audit.reason IS '原因';
COMMENT ON COLUMN gov.audit.trace IS '关联号';
COMMENT ON COLUMN gov.audit.digest IS '变更摘要';
CREATE INDEX ON gov.audit (tenant_id,trace,created_at);
CREATE INDEX ON gov.audit (tenant_id,actor_id);
ALTER TABLE gov.audit ENABLE ROW LEVEL SECURITY;
ALTER TABLE gov.audit FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON gov.audit USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 连接器
CREATE TABLE gov.connector (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  org_id uuid NOT NULL,
  source_key text NOT NULL,
  scope_key text NOT NULL,
  secret_ref text NOT NULL,
  schedule text NOT NULL,
  cursor_seq bigint NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,org_id,source_key,scope_key),
  CHECK (source_key<>''),
  CHECK (scope_key<>''),
  CHECK (secret_ref<>''),
  CHECK (schedule<>''),
  CHECK (cursor_seq>=0)
);
COMMENT ON TABLE gov.connector IS '连接器';
COMMENT ON COLUMN gov.connector.org_id IS '组织 / org_id';
COMMENT ON COLUMN gov.connector.source_key IS '来源标识';
COMMENT ON COLUMN gov.connector.scope_key IS '数据范围';
COMMENT ON COLUMN gov.connector.secret_ref IS '密钥引用';
COMMENT ON COLUMN gov.connector.schedule IS '同步规则';
COMMENT ON COLUMN gov.connector.cursor_seq IS '连续游标';
ALTER TABLE gov.connector ENABLE ROW LEVEL SECURITY;
ALTER TABLE gov.connector FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON gov.connector USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 接入批次
CREATE TABLE gov.batch (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  connector_id uuid NOT NULL,
  checksum text NOT NULL,
  from_seq bigint NOT NULL,
  to_seq bigint NOT NULL,
  expected bigint NOT NULL,
  actual bigint NOT NULL,
  state text NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,connector_id,from_seq,to_seq,checksum),
  CHECK (checksum<>''),
  CHECK (from_seq>=0),
  CHECK (to_seq>=0),
  CHECK (expected>=0),
  CHECK (actual>=0),
  CHECK (state<>''),
  CHECK (from_seq<=to_seq AND state IN ('loading','blocked','ready') AND (state<>'ready' OR actual=expected))
);
COMMENT ON TABLE gov.batch IS '接入批次';
COMMENT ON COLUMN gov.batch.connector_id IS '连接器 / connector_id';
COMMENT ON COLUMN gov.batch.checksum IS '批次摘要';
COMMENT ON COLUMN gov.batch.from_seq IS '区间首';
COMMENT ON COLUMN gov.batch.to_seq IS '区间尾';
COMMENT ON COLUMN gov.batch.expected IS '预期行数';
COMMENT ON COLUMN gov.batch.actual IS '实际行数';
COMMENT ON COLUMN gov.batch.state IS '接入状态';
CREATE INDEX ON gov.batch (tenant_id,connector_id,state,to_seq);
ALTER TABLE gov.batch ENABLE ROW LEVEL SECURITY;
ALTER TABLE gov.batch FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON gov.batch USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 来源修订
CREATE TABLE gov.raw_event (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  batch_id uuid NOT NULL,
  connector_id uuid NOT NULL,
  external text NOT NULL,
  rev bigint NOT NULL,
  event_key text NOT NULL,
  occurred_at timestamptz NOT NULL,
  object_key text NOT NULL,
  checksum text NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,connector_id,event_key),
  UNIQUE (tenant_id,connector_id,external,rev),
  CHECK (external<>''),
  CHECK (rev>=0),
  CHECK (event_key<>''),
  CHECK (object_key<>''),
  CHECK (checksum<>'')
);
COMMENT ON TABLE gov.raw_event IS '来源修订';
COMMENT ON COLUMN gov.raw_event.batch_id IS '接入批次 / batch_id';
COMMENT ON COLUMN gov.raw_event.connector_id IS '连接器 / connector_id';
COMMENT ON COLUMN gov.raw_event.external IS '来源业务键';
COMMENT ON COLUMN gov.raw_event.rev IS '修订号';
COMMENT ON COLUMN gov.raw_event.event_key IS '原始事件号';
COMMENT ON COLUMN gov.raw_event.occurred_at IS '发生时刻';
COMMENT ON COLUMN gov.raw_event.object_key IS '原文定位';
COMMENT ON COLUMN gov.raw_event.checksum IS '内容摘要';
CREATE INDEX ON gov.raw_event (tenant_id,batch_id,occurred_at);
ALTER TABLE gov.raw_event ENABLE ROW LEVEL SECURITY;
ALTER TABLE gov.raw_event FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON gov.raw_event USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 质量问题
CREATE TABLE gov.problem (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  batch_id uuid NOT NULL,
  business_key text NOT NULL,
  original_ref text NOT NULL,
  owner_id uuid NOT NULL,
  result text,
  PRIMARY KEY (tenant_id,id),
  CHECK (business_key<>''),
  CHECK (original_ref<>''),
  CHECK (result<>'')
);
COMMENT ON TABLE gov.problem IS '质量问题';
COMMENT ON COLUMN gov.problem.batch_id IS '接入批次 / batch_id';
COMMENT ON COLUMN gov.problem.business_key IS '业务键';
COMMENT ON COLUMN gov.problem.original_ref IS '原值定位';
COMMENT ON COLUMN gov.problem.owner_id IS '人员 / owner_id';
COMMENT ON COLUMN gov.problem.result IS '复验结果';
CREATE INDEX ON gov.problem (tenant_id,batch_id,business_key);
CREATE INDEX ON gov.problem (tenant_id,owner_id);
ALTER TABLE gov.problem ENABLE ROW LEVEL SECURITY;
ALTER TABLE gov.problem FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON gov.problem USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 业务快照
CREATE TABLE gov.snapshot (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  org_id uuid NOT NULL,
  cutoff timestamptz NOT NULL,
  definition text NOT NULL,
  manifest text NOT NULL,
  archive text NOT NULL,
  state text NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,org_id,cutoff,definition,manifest),
  CHECK (definition<>''),
  CHECK (manifest<>''),
  CHECK (archive<>''),
  CHECK (state<>''),
  CHECK (state IN ('building','sealed'))
);
COMMENT ON TABLE gov.snapshot IS '业务快照';
COMMENT ON COLUMN gov.snapshot.org_id IS '组织 / org_id';
COMMENT ON COLUMN gov.snapshot.cutoff IS '截点';
COMMENT ON COLUMN gov.snapshot.definition IS '口径版';
COMMENT ON COLUMN gov.snapshot.manifest IS '来源清单摘要';
COMMENT ON COLUMN gov.snapshot.archive IS '明细快照文件键';
COMMENT ON COLUMN gov.snapshot.state IS '发布阶段';
ALTER TABLE gov.snapshot ENABLE ROW LEVEL SECURITY;
ALTER TABLE gov.snapshot FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON gov.snapshot USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 发布指针
CREATE TABLE gov.publication (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  org_id uuid NOT NULL,
  area text NOT NULL,
  snapshot_id uuid NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,org_id,area),
  CHECK (area<>'')
);
COMMENT ON TABLE gov.publication IS '发布指针';
COMMENT ON COLUMN gov.publication.org_id IS '组织 / org_id';
COMMENT ON COLUMN gov.publication.area IS '发布范围';
COMMENT ON COLUMN gov.publication.snapshot_id IS '业务快照 / snapshot_id';
CREATE INDEX ON gov.publication (tenant_id,snapshot_id);
ALTER TABLE gov.publication ENABLE ROW LEVEL SECURITY;
ALTER TABLE gov.publication FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON gov.publication USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 指标观察
CREATE TABLE gov.metric (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  snapshot_id uuid NOT NULL,
  code text NOT NULL,
  definition text NOT NULL,
  period date NOT NULL,
  dimensions text NOT NULL,
  numerator numeric(22,6) NOT NULL,
  denominator numeric(22,6),
  unit text NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,snapshot_id,code,definition,period,dimensions),
  CHECK (code<>''),
  CHECK (definition<>''),
  CHECK (dimensions<>''),
  CHECK (numerator<>'NaN'),
  CHECK (denominator<>'NaN'),
  CHECK (unit<>'')
);
COMMENT ON TABLE gov.metric IS '指标观察';
COMMENT ON COLUMN gov.metric.snapshot_id IS '业务快照 / snapshot_id';
COMMENT ON COLUMN gov.metric.code IS '指标号';
COMMENT ON COLUMN gov.metric.definition IS '口径版本';
COMMENT ON COLUMN gov.metric.period IS '统计期初';
COMMENT ON COLUMN gov.metric.dimensions IS '维度组合键';
COMMENT ON COLUMN gov.metric.numerator IS '分子';
COMMENT ON COLUMN gov.metric.denominator IS '分母';
COMMENT ON COLUMN gov.metric.unit IS '度量单位';
ALTER TABLE gov.metric ENABLE ROW LEVEL SECURITY;
ALTER TABLE gov.metric FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON gov.metric USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 后台任务
CREATE TABLE gov.job (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  org_id uuid NOT NULL,
  actor_id uuid NOT NULL,
  snapshot_id uuid,
  job_key text NOT NULL,
  kind text NOT NULL,
  state text NOT NULL,
  lease_until timestamptz,
  attempts bigint NOT NULL,
  result_key text,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,job_key),
  CHECK (job_key<>''),
  CHECK (kind<>''),
  CHECK (state<>''),
  CHECK (attempts>=0),
  CHECK (result_key<>'')
);
COMMENT ON TABLE gov.job IS '后台任务';
COMMENT ON COLUMN gov.job.org_id IS '组织 / org_id';
COMMENT ON COLUMN gov.job.actor_id IS '人员 / actor_id';
COMMENT ON COLUMN gov.job.snapshot_id IS '业务快照 / snapshot_id';
COMMENT ON COLUMN gov.job.job_key IS '幂等键';
COMMENT ON COLUMN gov.job.kind IS '任务类别';
COMMENT ON COLUMN gov.job.state IS '任务状态';
COMMENT ON COLUMN gov.job.lease_until IS '租约到期';
COMMENT ON COLUMN gov.job.attempts IS '尝试次数';
COMMENT ON COLUMN gov.job.result_key IS '产物定位';
CREATE INDEX ON gov.job (tenant_id,state,lease_until);
CREATE INDEX ON gov.job (tenant_id,org_id);
CREATE INDEX ON gov.job (tenant_id,actor_id);
CREATE INDEX ON gov.job (tenant_id,snapshot_id);
ALTER TABLE gov.job ENABLE ROW LEVEL SECURITY;
ALTER TABLE gov.job FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON gov.job USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 待发消息
CREATE TABLE gov.outbox (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  topic text NOT NULL,
  event_key text NOT NULL,
  payload jsonb NOT NULL,
  attempts bigint NOT NULL,
  available_at timestamptz NOT NULL,
  sent_at timestamptz,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,event_key),
  CHECK (topic<>''),
  CHECK (event_key<>''),
  CHECK (attempts>=0)
);
COMMENT ON TABLE gov.outbox IS '待发消息';
COMMENT ON COLUMN gov.outbox.topic IS '主题';
COMMENT ON COLUMN gov.outbox.event_key IS '发布幂等号';
COMMENT ON COLUMN gov.outbox.payload IS '消息体';
COMMENT ON COLUMN gov.outbox.attempts IS '投递次数';
COMMENT ON COLUMN gov.outbox.available_at IS '可领取时间';
COMMENT ON COLUMN gov.outbox.sent_at IS '确认发送';
CREATE INDEX ON gov.outbox (tenant_id,sent_at,available_at);
ALTER TABLE gov.outbox ENABLE ROW LEVEL SECURITY;
ALTER TABLE gov.outbox FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON gov.outbox USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 消费登记
CREATE TABLE gov.inbox (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  consumer text NOT NULL,
  event_key text NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,consumer,event_key),
  CHECK (consumer<>''),
  CHECK (event_key<>'')
);
COMMENT ON TABLE gov.inbox IS '消费登记';
COMMENT ON COLUMN gov.inbox.consumer IS '消费组';
COMMENT ON COLUMN gov.inbox.event_key IS '上游事件号';
ALTER TABLE gov.inbox ENABLE ROW LEVEL SECURITY;
ALTER TABLE gov.inbox FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON gov.inbox USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 代理授权
CREATE TABLE gov.delegation (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  grant_id uuid NOT NULL,
  delegate_id uuid NOT NULL,
  valid_from timestamptz NOT NULL,
  valid_to timestamptz,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,grant_id,delegate_id,valid_from),
  CHECK (valid_to>valid_from)
);
COMMENT ON TABLE gov.delegation IS '代理授权';
COMMENT ON COLUMN gov.delegation.grant_id IS '角色授权 / grant_id';
COMMENT ON COLUMN gov.delegation.delegate_id IS '人员 / delegate_id';
COMMENT ON COLUMN gov.delegation.valid_from IS '生效时刻';
COMMENT ON COLUMN gov.delegation.valid_to IS '排他截止';
CREATE INDEX ON gov.delegation (tenant_id,delegate_id);
ALTER TABLE gov.delegation ENABLE ROW LEVEL SECURITY;
ALTER TABLE gov.delegation FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON gov.delegation USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);

-- 证据文件
CREATE TABLE gov.file_ref (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  org_id uuid NOT NULL,
  object_key text NOT NULL,
  digest text NOT NULL,
  classification text NOT NULL,
  retain_until date NOT NULL,
  legal_hold boolean NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,object_key),
  CHECK (object_key<>''),
  CHECK (digest<>''),
  CHECK (classification<>'')
);
COMMENT ON TABLE gov.file_ref IS '证据文件';
COMMENT ON COLUMN gov.file_ref.org_id IS '组织 / org_id';
COMMENT ON COLUMN gov.file_ref.object_key IS '对象键';
COMMENT ON COLUMN gov.file_ref.digest IS '内容摘要';
COMMENT ON COLUMN gov.file_ref.classification IS '密级';
COMMENT ON COLUMN gov.file_ref.retain_until IS '最早清理日';
COMMENT ON COLUMN gov.file_ref.legal_hold IS '冻结删除';
CREATE INDEX ON gov.file_ref (tenant_id,retain_until);
CREATE INDEX ON gov.file_ref (tenant_id,org_id);
ALTER TABLE gov.file_ref ENABLE ROW LEVEL SECURITY;
ALTER TABLE gov.file_ref FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON gov.file_ref USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);
ALTER TABLE buy.supplier ADD FOREIGN KEY (tenant_id,org_id) REFERENCES gov.org (tenant_id,id);
ALTER TABLE buy.source ADD FOREIGN KEY (tenant_id,supplier_id) REFERENCES buy.supplier (tenant_id,id);
ALTER TABLE buy.source ADD FOREIGN KEY (tenant_id,material_id) REFERENCES plan.material (tenant_id,id);
ALTER TABLE buy.source ADD FOREIGN KEY (tenant_id,site_id) REFERENCES logi.site (tenant_id,id);
ALTER TABLE buy.cert ADD FOREIGN KEY (tenant_id,source_id) REFERENCES buy.source (tenant_id,id);
ALTER TABLE buy.edge ADD FOREIGN KEY (tenant_id,upstream_id) REFERENCES buy.supplier (tenant_id,id);
ALTER TABLE buy.edge ADD FOREIGN KEY (tenant_id,downstream_id) REFERENCES buy.supplier (tenant_id,id);
ALTER TABLE buy.score ADD FOREIGN KEY (tenant_id,supplier_id) REFERENCES buy.supplier (tenant_id,id);
ALTER TABLE buy.score ADD FOREIGN KEY (tenant_id,snapshot_id) REFERENCES gov.snapshot (tenant_id,id);
ALTER TABLE buy.po ADD FOREIGN KEY (tenant_id,source_id) REFERENCES buy.source (tenant_id,id);
ALTER TABLE buy.po ADD FOREIGN KEY (tenant_id,action_id) REFERENCES decide.action (tenant_id,id);
ALTER TABLE buy.po ADD FOREIGN KEY (tenant_id,replen_id) REFERENCES logi.replen (tenant_id,id);
ALTER TABLE buy.po ADD FOREIGN KEY (tenant_id,org_id) REFERENCES gov.org (tenant_id,id);
ALTER TABLE buy.lotplan ADD FOREIGN KEY (tenant_id,po_id) REFERENCES buy.po (tenant_id,id);
ALTER TABLE buy.promise ADD FOREIGN KEY (tenant_id,lotplan_id) REFERENCES buy.lotplan (tenant_id,id);
ALTER TABLE buy.remedy ADD FOREIGN KEY (tenant_id,supplier_id) REFERENCES buy.supplier (tenant_id,id);
ALTER TABLE buy.remedy ADD FOREIGN KEY (tenant_id,task_id) REFERENCES risk.task (tenant_id,id);
ALTER TABLE plan.bom ADD FOREIGN KEY (tenant_id,parent_id) REFERENCES plan.material (tenant_id,id);
ALTER TABLE plan.bom ADD FOREIGN KEY (tenant_id,component_id) REFERENCES plan.material (tenant_id,id);
ALTER TABLE plan.work_order ADD FOREIGN KEY (tenant_id,material_id) REFERENCES plan.material (tenant_id,id);
ALTER TABLE plan.work_order ADD FOREIGN KEY (tenant_id,site_id) REFERENCES logi.site (tenant_id,id);
ALTER TABLE plan.need ADD FOREIGN KEY (tenant_id,work_id) REFERENCES plan.work_order (tenant_id,id);
ALTER TABLE plan.need ADD FOREIGN KEY (tenant_id,bom_id) REFERENCES plan.bom (tenant_id,id);
ALTER TABLE plan.capacity ADD FOREIGN KEY (tenant_id,site_id) REFERENCES logi.site (tenant_id,id);
ALTER TABLE plan.forecast ADD FOREIGN KEY (tenant_id,material_id) REFERENCES plan.material (tenant_id,id);
ALTER TABLE plan.forecast ADD FOREIGN KEY (tenant_id,site_id) REFERENCES logi.site (tenant_id,id);
ALTER TABLE plan.forecast ADD FOREIGN KEY (tenant_id,snapshot_id) REFERENCES gov.snapshot (tenant_id,id);
ALTER TABLE plan.sales ADD FOREIGN KEY (tenant_id,org_id) REFERENCES gov.org (tenant_id,id);
ALTER TABLE plan.line ADD FOREIGN KEY (tenant_id,sales_id) REFERENCES plan.sales (tenant_id,id);
ALTER TABLE plan.line ADD FOREIGN KEY (tenant_id,material_id) REFERENCES plan.material (tenant_id,id);
ALTER TABLE plan.peg ADD FOREIGN KEY (tenant_id,line_id) REFERENCES plan.line (tenant_id,id);
ALTER TABLE plan.peg ADD FOREIGN KEY (tenant_id,work_id) REFERENCES plan.work_order (tenant_id,id);
ALTER TABLE plan.peg ADD FOREIGN KEY (tenant_id,snapshot_id) REFERENCES gov.snapshot (tenant_id,id);
ALTER TABLE plan.pod ADD FOREIGN KEY (tenant_id,line_id) REFERENCES plan.line (tenant_id,id);
ALTER TABLE plan.member ADD FOREIGN KEY (tenant_id,snapshot_id) REFERENCES gov.snapshot (tenant_id,id);
ALTER TABLE plan.member ADD FOREIGN KEY (tenant_id,batch_id) REFERENCES gov.batch (tenant_id,id);
ALTER TABLE plan.load ADD FOREIGN KEY (tenant_id,capacity_id) REFERENCES plan.capacity (tenant_id,id);
ALTER TABLE plan.load ADD FOREIGN KEY (tenant_id,work_id) REFERENCES plan.work_order (tenant_id,id);
ALTER TABLE plan.pick ADD FOREIGN KEY (tenant_id,stock_id) REFERENCES logi.stock (tenant_id,id);
ALTER TABLE plan.pick ADD FOREIGN KEY (tenant_id,move_id) REFERENCES logi.move (tenant_id,id);
ALTER TABLE plan.supply ADD FOREIGN KEY (tenant_id,promise_id) REFERENCES buy.promise (tenant_id,id);
ALTER TABLE plan.supply ADD FOREIGN KEY (tenant_id,need_id) REFERENCES plan.need (tenant_id,id);
ALTER TABLE plan.supply ADD FOREIGN KEY (tenant_id,snapshot_id) REFERENCES gov.snapshot (tenant_id,id);
ALTER TABLE plan.conversion ADD FOREIGN KEY (tenant_id,material_id) REFERENCES plan.material (tenant_id,id);
ALTER TABLE logi.site ADD FOREIGN KEY (tenant_id,org_id) REFERENCES gov.org (tenant_id,id);
ALTER TABLE logi.stock ADD FOREIGN KEY (tenant_id,site_id) REFERENCES logi.site (tenant_id,id);
ALTER TABLE logi.stock ADD FOREIGN KEY (tenant_id,material_id) REFERENCES plan.material (tenant_id,id);
ALTER TABLE logi.reserve ADD FOREIGN KEY (tenant_id,need_id) REFERENCES plan.need (tenant_id,id);
ALTER TABLE logi.reserve ADD FOREIGN KEY (tenant_id,stock_id) REFERENCES logi.stock (tenant_id,id);
ALTER TABLE logi.replen ADD FOREIGN KEY (tenant_id,material_id) REFERENCES plan.material (tenant_id,id);
ALTER TABLE logi.replen ADD FOREIGN KEY (tenant_id,site_id) REFERENCES logi.site (tenant_id,id);
ALTER TABLE logi.replen ADD FOREIGN KEY (tenant_id,snapshot_id) REFERENCES gov.snapshot (tenant_id,id);
ALTER TABLE logi.move ADD FOREIGN KEY (tenant_id,origin_id) REFERENCES logi.site (tenant_id,id);
ALTER TABLE logi.move ADD FOREIGN KEY (tenant_id,target_id) REFERENCES logi.site (tenant_id,id);
ALTER TABLE logi.move ADD FOREIGN KEY (tenant_id,material_id) REFERENCES plan.material (tenant_id,id);
ALTER TABLE logi.move ADD FOREIGN KEY (tenant_id,action_id) REFERENCES decide.action (tenant_id,id);
ALTER TABLE logi.receipt ADD FOREIGN KEY (tenant_id,move_id) REFERENCES logi.move (tenant_id,id);
ALTER TABLE logi.receipt ADD FOREIGN KEY (tenant_id,lotplan_id) REFERENCES buy.lotplan (tenant_id,id);
ALTER TABLE logi.journal ADD FOREIGN KEY (tenant_id,stock_id) REFERENCES logi.stock (tenant_id,id);
ALTER TABLE logi.journal ADD FOREIGN KEY (tenant_id,receipt_id) REFERENCES logi.receipt (tenant_id,id);
ALTER TABLE logi.journal ADD FOREIGN KEY (tenant_id,reversal_id) REFERENCES logi.journal (tenant_id,id);
ALTER TABLE logi.leg ADD FOREIGN KEY (tenant_id,shipment_id) REFERENCES logi.shipment (tenant_id,id);
ALTER TABLE logi.leg ADD FOREIGN KEY (tenant_id,origin_id) REFERENCES logi.site (tenant_id,id);
ALTER TABLE logi.leg ADD FOREIGN KEY (tenant_id,target_id) REFERENCES logi.site (tenant_id,id);
ALTER TABLE logi.cargo ADD FOREIGN KEY (tenant_id,shipment_id) REFERENCES logi.shipment (tenant_id,id);
ALTER TABLE logi.cargo ADD FOREIGN KEY (tenant_id,line_id) REFERENCES plan.line (tenant_id,id);
ALTER TABLE logi.cargo ADD FOREIGN KEY (tenant_id,lotplan_id) REFERENCES buy.lotplan (tenant_id,id);
ALTER TABLE logi.cargo ADD FOREIGN KEY (tenant_id,move_id) REFERENCES logi.move (tenant_id,id);
ALTER TABLE logi.milestone ADD FOREIGN KEY (tenant_id,leg_id) REFERENCES logi.leg (tenant_id,id);
ALTER TABLE risk.signal ADD FOREIGN KEY (tenant_id,policy_id) REFERENCES risk.policy (tenant_id,id);
ALTER TABLE risk.signal ADD FOREIGN KEY (tenant_id,risk_id) REFERENCES risk.risk (tenant_id,id);
ALTER TABLE risk.risk ADD FOREIGN KEY (tenant_id,org_id) REFERENCES gov.org (tenant_id,id);
ALTER TABLE risk.risk ADD FOREIGN KEY (tenant_id,owner_id) REFERENCES gov.person (tenant_id,id);
ALTER TABLE risk.impact ADD FOREIGN KEY (tenant_id,risk_id) REFERENCES risk.risk (tenant_id,id);
ALTER TABLE risk.impact ADD FOREIGN KEY (tenant_id,line_id) REFERENCES plan.line (tenant_id,id);
ALTER TABLE risk.impact ADD FOREIGN KEY (tenant_id,snapshot_id) REFERENCES gov.snapshot (tenant_id,id);
ALTER TABLE risk.impact ADD FOREIGN KEY (tenant_id,need_id) REFERENCES plan.need (tenant_id,id);
ALTER TABLE risk.impact ADD FOREIGN KEY (tenant_id,supply_id) REFERENCES plan.supply (tenant_id,id);
ALTER TABLE risk.task ADD FOREIGN KEY (tenant_id,risk_id) REFERENCES risk.risk (tenant_id,id);
ALTER TABLE risk.task ADD FOREIGN KEY (tenant_id,owner_id) REFERENCES gov.person (tenant_id,id);
ALTER TABLE risk.notice ADD FOREIGN KEY (tenant_id,task_id) REFERENCES risk.task (tenant_id,id);
ALTER TABLE risk.notice ADD FOREIGN KEY (tenant_id,recipient_id) REFERENCES gov.person (tenant_id,id);
ALTER TABLE risk.timeline ADD FOREIGN KEY (tenant_id,task_id) REFERENCES risk.task (tenant_id,id);
ALTER TABLE risk.timeline ADD FOREIGN KEY (tenant_id,actor_id) REFERENCES gov.person (tenant_id,id);
ALTER TABLE risk.preference ADD FOREIGN KEY (tenant_id,person_id) REFERENCES gov.person (tenant_id,id);
ALTER TABLE risk.preference ADD FOREIGN KEY (tenant_id,org_id) REFERENCES gov.org (tenant_id,id);
ALTER TABLE decide.scene ADD FOREIGN KEY (tenant_id,risk_id) REFERENCES risk.risk (tenant_id,id);
ALTER TABLE decide.scene ADD FOREIGN KEY (tenant_id,snapshot_id) REFERENCES gov.snapshot (tenant_id,id);
ALTER TABLE decide.scene ADD FOREIGN KEY (tenant_id,creator_id) REFERENCES gov.person (tenant_id,id);
ALTER TABLE decide.plan ADD FOREIGN KEY (tenant_id,scene_id) REFERENCES decide.scene (tenant_id,id);
ALTER TABLE decide.approval ADD FOREIGN KEY (tenant_id,plan_id) REFERENCES decide.plan (tenant_id,id);
ALTER TABLE decide.approval ADD FOREIGN KEY (tenant_id,move_id) REFERENCES logi.move (tenant_id,id);
ALTER TABLE decide.approval ADD FOREIGN KEY (tenant_id,replen_id) REFERENCES logi.replen (tenant_id,id);
ALTER TABLE decide.approval ADD FOREIGN KEY (tenant_id,route_id) REFERENCES gov.route (tenant_id,id);
ALTER TABLE decide.approval ADD FOREIGN KEY (tenant_id,applicant_id) REFERENCES gov.person (tenant_id,id);
ALTER TABLE decide.vote ADD FOREIGN KEY (tenant_id,approval_id) REFERENCES decide.approval (tenant_id,id);
ALTER TABLE decide.vote ADD FOREIGN KEY (tenant_id,reviewer_id) REFERENCES gov.person (tenant_id,id);
ALTER TABLE decide.action ADD FOREIGN KEY (tenant_id,approval_id) REFERENCES decide.approval (tenant_id,id);
ALTER TABLE decide.action ADD FOREIGN KEY (tenant_id,reversal_id) REFERENCES decide.action (tenant_id,id);
ALTER TABLE decide.ack ADD FOREIGN KEY (tenant_id,action_id) REFERENCES decide.action (tenant_id,id);
ALTER TABLE fin.baseline ADD FOREIGN KEY (tenant_id,org_id) REFERENCES gov.org (tenant_id,id);
ALTER TABLE fin.baseline ADD FOREIGN KEY (tenant_id,snapshot_id) REFERENCES gov.snapshot (tenant_id,id);
ALTER TABLE fin.benefit ADD FOREIGN KEY (tenant_id,risk_id) REFERENCES risk.risk (tenant_id,id);
ALTER TABLE fin.benefit ADD FOREIGN KEY (tenant_id,plan_id) REFERENCES decide.plan (tenant_id,id);
ALTER TABLE fin.benefit ADD FOREIGN KEY (tenant_id,action_id) REFERENCES decide.action (tenant_id,id);
ALTER TABLE fin.benefit ADD FOREIGN KEY (tenant_id,baseline_id) REFERENCES fin.baseline (tenant_id,id);
ALTER TABLE fin.benefit ADD FOREIGN KEY (tenant_id,author_id) REFERENCES gov.person (tenant_id,id);
ALTER TABLE fin.voucher ADD FOREIGN KEY (tenant_id,org_id) REFERENCES gov.org (tenant_id,id);
ALTER TABLE fin.share ADD FOREIGN KEY (tenant_id,value_id) REFERENCES fin.benefit (tenant_id,id);
ALTER TABLE fin.share ADD FOREIGN KEY (tenant_id,voucher_id) REFERENCES fin.voucher (tenant_id,id);
ALTER TABLE fin.share ADD FOREIGN KEY (tenant_id,reviewer_id) REFERENCES gov.person (tenant_id,id);
ALTER TABLE fin.share ADD FOREIGN KEY (tenant_id,reversal_id) REFERENCES fin.share (tenant_id,id);
ALTER TABLE fin.fx ADD FOREIGN KEY (tenant_id,snapshot_id) REFERENCES gov.snapshot (tenant_id,id);
ALTER TABLE ai.agent ADD FOREIGN KEY (tenant_id,identity_id) REFERENCES gov.person (tenant_id,id);
ALTER TABLE ai.run ADD FOREIGN KEY (tenant_id,agent_id) REFERENCES ai.agent (tenant_id,id);
ALTER TABLE ai.run ADD FOREIGN KEY (tenant_id,actor_id) REFERENCES gov.person (tenant_id,id);
ALTER TABLE ai.run ADD FOREIGN KEY (tenant_id,risk_id) REFERENCES risk.risk (tenant_id,id);
ALTER TABLE ai.run ADD FOREIGN KEY (tenant_id,snapshot_id) REFERENCES gov.snapshot (tenant_id,id);
ALTER TABLE ai.tool_call ADD FOREIGN KEY (tenant_id,run_id) REFERENCES ai.run (tenant_id,id);
ALTER TABLE ai.tool_call ADD FOREIGN KEY (tenant_id,approval_id) REFERENCES decide.approval (tenant_id,id);
ALTER TABLE ai.doc ADD FOREIGN KEY (tenant_id,org_id) REFERENCES gov.org (tenant_id,id);
ALTER TABLE ai.doc ADD FOREIGN KEY (tenant_id,reviewer_id) REFERENCES gov.person (tenant_id,id);
ALTER TABLE ai.cite ADD FOREIGN KEY (tenant_id,run_id) REFERENCES ai.run (tenant_id,id);
ALTER TABLE ai.cite ADD FOREIGN KEY (tenant_id,doc_id) REFERENCES ai.doc (tenant_id,id);
ALTER TABLE ai.chunk ADD FOREIGN KEY (tenant_id,doc_id) REFERENCES ai.doc (tenant_id,id);
ALTER TABLE ai.evaluation ADD FOREIGN KEY (tenant_id,snapshot_id) REFERENCES gov.snapshot (tenant_id,id);
ALTER TABLE gov.org ADD FOREIGN KEY (tenant_id,parent_id) REFERENCES gov.org (tenant_id,id);
ALTER TABLE gov.role_grant ADD FOREIGN KEY (tenant_id,person_id) REFERENCES gov.person (tenant_id,id);
ALTER TABLE gov.role_grant ADD FOREIGN KEY (tenant_id,org_id) REFERENCES gov.org (tenant_id,id);
ALTER TABLE gov.route ADD FOREIGN KEY (tenant_id,org_id) REFERENCES gov.org (tenant_id,id);
ALTER TABLE gov.audit ADD FOREIGN KEY (tenant_id,actor_id) REFERENCES gov.person (tenant_id,id);
ALTER TABLE gov.connector ADD FOREIGN KEY (tenant_id,org_id) REFERENCES gov.org (tenant_id,id);
ALTER TABLE gov.batch ADD FOREIGN KEY (tenant_id,connector_id) REFERENCES gov.connector (tenant_id,id);
ALTER TABLE gov.raw_event ADD FOREIGN KEY (tenant_id,batch_id) REFERENCES gov.batch (tenant_id,id);
ALTER TABLE gov.raw_event ADD FOREIGN KEY (tenant_id,connector_id) REFERENCES gov.connector (tenant_id,id);
ALTER TABLE gov.problem ADD FOREIGN KEY (tenant_id,batch_id) REFERENCES gov.batch (tenant_id,id);
ALTER TABLE gov.problem ADD FOREIGN KEY (tenant_id,owner_id) REFERENCES gov.person (tenant_id,id);
ALTER TABLE gov.snapshot ADD FOREIGN KEY (tenant_id,org_id) REFERENCES gov.org (tenant_id,id);
ALTER TABLE gov.publication ADD FOREIGN KEY (tenant_id,org_id) REFERENCES gov.org (tenant_id,id);
ALTER TABLE gov.publication ADD FOREIGN KEY (tenant_id,snapshot_id) REFERENCES gov.snapshot (tenant_id,id);
ALTER TABLE gov.metric ADD FOREIGN KEY (tenant_id,snapshot_id) REFERENCES gov.snapshot (tenant_id,id);
ALTER TABLE gov.job ADD FOREIGN KEY (tenant_id,org_id) REFERENCES gov.org (tenant_id,id);
ALTER TABLE gov.job ADD FOREIGN KEY (tenant_id,actor_id) REFERENCES gov.person (tenant_id,id);
ALTER TABLE gov.job ADD FOREIGN KEY (tenant_id,snapshot_id) REFERENCES gov.snapshot (tenant_id,id);
ALTER TABLE gov.delegation ADD FOREIGN KEY (tenant_id,grant_id) REFERENCES gov.role_grant (tenant_id,id);
ALTER TABLE gov.delegation ADD FOREIGN KEY (tenant_id,delegate_id) REFERENCES gov.person (tenant_id,id);
ALTER TABLE gov.file_ref ADD FOREIGN KEY (tenant_id,org_id) REFERENCES gov.org (tenant_id,id);
CREATE UNIQUE INDEX active_risk ON risk.risk(tenant_id,org_id,fingerprint) WHERE closed_at IS NULL;
CREATE UNIQUE INDEX one_reversal ON fin.share(tenant_id,reversal_id) WHERE reversal_id IS NOT NULL;
CREATE UNIQUE INDEX journal_reversal ON logi.journal(tenant_id,reversal_id) WHERE reversal_id IS NOT NULL;
ALTER TABLE gov.batch ADD UNIQUE(tenant_id,id,connector_id);
ALTER TABLE gov.raw_event ADD FOREIGN KEY(tenant_id,batch_id,connector_id) REFERENCES gov.batch(tenant_id,id,connector_id);
ALTER TABLE gov.snapshot ADD UNIQUE(tenant_id,id,org_id);
ALTER TABLE gov.publication ADD FOREIGN KEY(tenant_id,snapshot_id,org_id) REFERENCES gov.snapshot(tenant_id,id,org_id);
CREATE FUNCTION gov.reject_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'append only' USING ERRCODE='23514'; END $$;
CREATE FUNCTION gov.bump() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF (NEW.tenant_id,NEW.id,NEW.created_at) IS DISTINCT FROM (OLD.tenant_id,OLD.id,OLD.created_at) THEN RAISE EXCEPTION 'immutable identity'; END IF;
 NEW.row_ver:=OLD.row_ver+1;
 RETURN NEW;
END $$;
CREATE FUNCTION gov.seal() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_TABLE_NAME='snapshot' THEN
  IF TG_OP='INSERT' THEN
   IF NEW.state<>'building' THEN RAISE EXCEPTION 'start building'; END IF;
  ELSIF OLD.state='sealed' THEN RAISE EXCEPTION 'sealed snapshot';
  ELSIF NEW.state='sealed' AND NOT EXISTS(SELECT 1 FROM plan.member WHERE tenant_id=NEW.tenant_id AND snapshot_id=NEW.id) THEN RAISE EXCEPTION 'empty snapshot'; END IF;
 ELSIF TG_TABLE_NAME='publication' THEN
  PERFORM 1 FROM gov.snapshot WHERE tenant_id=NEW.tenant_id AND id=NEW.snapshot_id AND state='sealed' FOR SHARE;
  IF NOT FOUND THEN RAISE EXCEPTION 'unsealed snapshot'; END IF;
 ELSE
  PERFORM 1 FROM gov.snapshot WHERE tenant_id=NEW.tenant_id AND id=NEW.snapshot_id AND state='building' FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'locked manifest'; END IF;
  PERFORM 1 FROM gov.batch WHERE tenant_id=NEW.tenant_id AND id=NEW.batch_id AND state='ready' AND from_seq<=NEW.from_seq AND to_seq>=NEW.to_seq FOR SHARE;
  IF NOT FOUND THEN RAISE EXCEPTION 'invalid source range'; END IF;
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER seal_snapshot BEFORE INSERT OR UPDATE ON gov.snapshot FOR EACH ROW EXECUTE FUNCTION gov.seal();
CREATE TRIGGER check_pub BEFORE INSERT OR UPDATE ON gov.publication FOR EACH ROW EXECUTE FUNCTION gov.seal();
CREATE TRIGGER check_member BEFORE INSERT ON plan.member FOR EACH ROW EXECUTE FUNCTION gov.seal();
CREATE TRIGGER frozen_member BEFORE UPDATE OR DELETE ON plan.member FOR EACH ROW EXECUTE FUNCTION gov.reject_change();
CREATE FUNCTION decide.guard() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE a decide.approval%ROWTYPE;
BEGIN
 SELECT * INTO STRICT a FROM decide.approval WHERE tenant_id=NEW.tenant_id AND id=NEW.approval_id FOR UPDATE;
 IF TG_TABLE_NAME='vote' THEN
  IF a.applicant_id=NEW.reviewer_id OR a.state<>'pending' THEN RAISE EXCEPTION 'invalid reviewer or state'; END IF;
 ELSE
  IF a.state<>'approved' OR a.expires_at<=clock_timestamp() OR NEW.state<>'ready' THEN RAISE EXCEPTION 'no active approval'; END IF;
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER authorize BEFORE INSERT ON decide.action FOR EACH ROW EXECUTE FUNCTION decide.guard();
CREATE TRIGGER check_vote BEFORE INSERT ON decide.vote FOR EACH ROW EXECUTE FUNCTION decide.guard();
CREATE FUNCTION decide.flow() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF TG_TABLE_NAME='approval' THEN
  IF TG_OP='INSERT' THEN
    IF NEW.state<>'pending' THEN RAISE EXCEPTION 'pending required'; END IF;
  ELSE
    IF (to_jsonb(NEW)-'state')<>(to_jsonb(OLD)-'state') OR NOT ((OLD.state='pending' AND NEW.state IN ('approved','rejected','void')) OR (OLD.state='approved' AND NEW.state='void')) THEN RAISE EXCEPTION 'invalid transition'; END IF;
    IF NEW.state='approved' AND (NOT EXISTS(SELECT 1 FROM decide.vote WHERE tenant_id=NEW.tenant_id AND approval_id=NEW.id AND verdict='approve') OR EXISTS(SELECT 1 FROM decide.vote WHERE tenant_id=NEW.tenant_id AND approval_id=NEW.id AND verdict='reject')) THEN RAISE EXCEPTION 'vote required'; END IF;
  END IF;
 ELSE
  IF (to_jsonb(NEW)-'state'-'retry_at')<>(to_jsonb(OLD)-'state'-'retry_at') OR OLD.state IN ('done','failed','void') OR (OLD.state IN ('sent','unknown') AND NEW.state='ready') THEN RAISE EXCEPTION 'immutable action'; END IF;
  IF NEW.state='done' AND NOT EXISTS(SELECT 1 FROM decide.ack WHERE tenant_id=NEW.tenant_id AND action_id=NEW.id AND state='success') THEN RAISE EXCEPTION 'receipt required'; END IF;
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER approval_state BEFORE INSERT OR UPDATE ON decide.approval FOR EACH ROW EXECUTE FUNCTION decide.flow();
CREATE TRIGGER action_state BEFORE UPDATE ON decide.action FOR EACH ROW EXECUTE FUNCTION decide.flow();
CREATE FUNCTION logi.accept() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF NEW.move_id IS NOT NULL THEN
  UPDATE logi.move SET received=received+NEW.qty WHERE tenant_id=NEW.tenant_id AND id=NEW.move_id AND received+NEW.qty<=shipped;
  IF NOT FOUND THEN RAISE EXCEPTION 'receipt exceeds shipment'; END IF;
 END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER accept AFTER INSERT ON logi.receipt FOR EACH ROW EXECUTE FUNCTION logi.accept();
CREATE FUNCTION logi.protect_receipt() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF (to_jsonb(NEW)-'released'-'released_at'-'rejected')<>(to_jsonb(OLD)-'released'-'released_at'-'rejected') THEN RAISE EXCEPTION 'immutable receipt quantity'; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER receipt_body BEFORE UPDATE ON logi.receipt FOR EACH ROW EXECUTE FUNCTION logi.protect_receipt();
CREATE TRIGGER receipt_delete BEFORE DELETE ON logi.receipt FOR EACH ROW EXECUTE FUNCTION gov.reject_change();
CREATE FUNCTION fin.allocate() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE c text; delta numeric:=NEW.amount;
BEGIN
 SELECT currency INTO STRICT c FROM fin.benefit WHERE tenant_id=NEW.tenant_id AND id=NEW.value_id AND kind='direct' AND author_id<>NEW.reviewer_id FOR SHARE;
 IF NEW.reversal_id IS NOT NULL THEN
  PERFORM 1 FROM fin.share WHERE tenant_id=NEW.tenant_id AND id=NEW.reversal_id AND value_id=NEW.value_id AND voucher_id=NEW.voucher_id AND amount=NEW.amount AND reversal_id IS NULL;
  IF NOT FOUND THEN RAISE EXCEPTION 'invalid reversal'; END IF;
  delta:=-delta;
 END IF;
 UPDATE fin.voucher SET used=used+delta WHERE tenant_id=NEW.tenant_id AND id=NEW.voucher_id AND currency=c AND used+delta BETWEEN 0 AND amount;
 IF NOT FOUND THEN RAISE EXCEPTION 'invalid allocation'; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER allocate AFTER INSERT ON fin.share FOR EACH ROW EXECUTE FUNCTION fin.allocate();

CREATE TRIGGER z_version BEFORE UPDATE ON buy.supplier FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON buy.source FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON buy.cert FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON buy.edge FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON buy.score FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON buy.po FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON buy.lotplan FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE OR DELETE ON buy.promise FOR EACH ROW EXECUTE FUNCTION gov.reject_change();
CREATE TRIGGER z_version BEFORE UPDATE ON buy.remedy FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON plan.material FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON plan.bom FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON plan.work_order FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON plan.need FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON plan.capacity FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON plan.forecast FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON plan.sales FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON plan.line FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON plan.peg FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON plan.pod FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON plan.member FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON plan.load FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON plan.pick FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON plan.supply FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON plan.conversion FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON logi.site FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON logi.stock FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON logi.reserve FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON logi.replen FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON logi.move FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON logi.receipt FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE OR DELETE ON logi.journal FOR EACH ROW EXECUTE FUNCTION gov.reject_change();
CREATE TRIGGER z_version BEFORE UPDATE ON logi.shipment FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON logi.leg FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON logi.cargo FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON logi.milestone FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON risk.policy FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON risk.signal FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON risk.risk FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON risk.impact FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON risk.task FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON risk.notice FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE OR DELETE ON risk.timeline FOR EACH ROW EXECUTE FUNCTION gov.reject_change();
CREATE TRIGGER z_version BEFORE UPDATE ON risk.preference FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON decide.scene FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON decide.plan FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON decide.approval FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE OR DELETE ON decide.vote FOR EACH ROW EXECUTE FUNCTION gov.reject_change();
CREATE TRIGGER z_version BEFORE UPDATE ON decide.action FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE OR DELETE ON decide.ack FOR EACH ROW EXECUTE FUNCTION gov.reject_change();
CREATE TRIGGER z_version BEFORE UPDATE ON fin.baseline FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON fin.benefit FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON fin.voucher FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE OR DELETE ON fin.share FOR EACH ROW EXECUTE FUNCTION gov.reject_change();
CREATE TRIGGER z_version BEFORE UPDATE ON fin.fx FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON ai.agent FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON ai.run FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON ai.tool_call FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON ai.doc FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON ai.cite FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON ai.chunk FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON ai.evaluation FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON gov.org FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON gov.person FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON gov.role_grant FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON gov.route FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE OR DELETE ON gov.audit FOR EACH ROW EXECUTE FUNCTION gov.reject_change();
CREATE TRIGGER z_version BEFORE UPDATE ON gov.connector FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON gov.batch FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE OR DELETE ON gov.raw_event FOR EACH ROW EXECUTE FUNCTION gov.reject_change();
CREATE TRIGGER z_version BEFORE UPDATE ON gov.problem FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON gov.snapshot FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON gov.publication FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON gov.metric FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON gov.job FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON gov.outbox FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE OR DELETE ON gov.inbox FOR EACH ROW EXECUTE FUNCTION gov.reject_change();
CREATE TRIGGER z_version BEFORE UPDATE ON gov.delegation FOR EACH ROW EXECUTE FUNCTION gov.bump();
CREATE TRIGGER z_version BEFORE UPDATE ON gov.file_ref FOR EACH ROW EXECUTE FUNCTION gov.bump();

CREATE TABLE gov.request_record (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  org_id uuid NOT NULL,
  principal text NOT NULL,
  operation text NOT NULL,
  request_key text NOT NULL CHECK(length(request_key) BETWEEN 8 AND 128),
  digest text NOT NULL,
  status integer CHECK(status BETWEEN 200 AND 599),
  result_ref jsonb,
  expires_at timestamptz NOT NULL CHECK(expires_at>created_at),
  CHECK((status IS NULL)=(result_ref IS NULL)),
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,org_id,principal,operation,request_key),
  FOREIGN KEY (tenant_id,org_id) REFERENCES gov.org(tenant_id,id)
);
COMMENT ON TABLE gov.request_record IS '写请求幂等记录';
ALTER TABLE gov.request_record ENABLE ROW LEVEL SECURITY;
ALTER TABLE gov.request_record FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON gov.request_record USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);
CREATE TRIGGER z_version BEFORE UPDATE ON gov.request_record FOR EACH ROW EXECUTE FUNCTION gov.bump();

CREATE TABLE risk.subscription (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  person_id uuid NOT NULL,
  org_id uuid NOT NULL,
  channel text NOT NULL,
  level int NOT NULL CHECK(level>0),
  enabled boolean NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,person_id,org_id,channel,level),
  FOREIGN KEY (tenant_id,person_id) REFERENCES gov.person(tenant_id,id),
  FOREIGN KEY (tenant_id,org_id) REFERENCES gov.org(tenant_id,id)
);
COMMENT ON TABLE risk.subscription IS '通知偏好';
ALTER TABLE risk.subscription ENABLE ROW LEVEL SECURITY;
ALTER TABLE risk.subscription FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON risk.subscription USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);
CREATE TRIGGER z_version BEFORE UPDATE ON risk.subscription FOR EACH ROW EXECUTE FUNCTION gov.bump();

CREATE TABLE risk.policy_history (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  policy_id uuid NOT NULL,
  actor_id uuid NOT NULL,
  transition text NOT NULL CHECK(transition IN ('draft','approve','disable','rollback')),
  reason text NOT NULL,
  effective_at timestamptz NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,policy_id,transition,effective_at),
  FOREIGN KEY (tenant_id,policy_id) REFERENCES risk.policy(tenant_id,id),
  FOREIGN KEY (tenant_id,actor_id) REFERENCES gov.person(tenant_id,id)
);
COMMENT ON TABLE risk.policy_history IS '策略审批历史';
ALTER TABLE risk.policy_history ENABLE ROW LEVEL SECURITY;
ALTER TABLE risk.policy_history FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON risk.policy_history USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);
CREATE TRIGGER z_version BEFORE UPDATE OR DELETE ON risk.policy_history FOR EACH ROW EXECUTE FUNCTION gov.reject_change();

CREATE TABLE gov.org_preview (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  org_id uuid NOT NULL,
  parent_id uuid NOT NULL CHECK(parent_id<>org_id),
  actor_id uuid NOT NULL,
  digest text NOT NULL,
  impact jsonb NOT NULL,
  valid_from timestamptz NOT NULL,
  expires_at timestamptz NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,org_id,actor_id,digest),
  FOREIGN KEY (tenant_id,org_id) REFERENCES gov.org(tenant_id,id),
  FOREIGN KEY (tenant_id,parent_id) REFERENCES gov.org(tenant_id,id),
  FOREIGN KEY (tenant_id,actor_id) REFERENCES gov.person(tenant_id,id)
);
COMMENT ON TABLE gov.org_preview IS '组织迁移预览';
ALTER TABLE gov.org_preview ENABLE ROW LEVEL SECURITY;
ALTER TABLE gov.org_preview FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON gov.org_preview USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);
CREATE TRIGGER z_version BEFORE UPDATE ON gov.org_preview FOR EACH ROW EXECUTE FUNCTION gov.bump();

CREATE TABLE plan.material_change (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  material_id uuid NOT NULL,
  author_id uuid NOT NULL,
  reviewer_id uuid CHECK(reviewer_id<>author_id),
  external text NOT NULL,
  uom text NOT NULL,
  factor numeric(22,6) NOT NULL CHECK(factor>0 AND factor<>'NaN'),
  valid_from timestamptz NOT NULL,
  state text NOT NULL CHECK(state IN ('pending','approve','reject')),
  reason text,
  CHECK((state='pending')=(reviewer_id IS NULL)),
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,material_id,valid_from,id),
  FOREIGN KEY (tenant_id,material_id) REFERENCES plan.material(tenant_id,id),
  FOREIGN KEY (tenant_id,author_id) REFERENCES gov.person(tenant_id,id),
  FOREIGN KEY (tenant_id,reviewer_id) REFERENCES gov.person(tenant_id,id)
);
COMMENT ON TABLE plan.material_change IS '物料变更申请';
ALTER TABLE plan.material_change ENABLE ROW LEVEL SECURITY;
ALTER TABLE plan.material_change FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON plan.material_change USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);
CREATE TRIGGER z_version BEFORE UPDATE ON plan.material_change FOR EACH ROW EXECUTE FUNCTION gov.bump();

CREATE TABLE ai.workflow_revision (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  agent_id uuid NOT NULL,
  rev bigint NOT NULL CHECK(rev>0),
  steps jsonb NOT NULL CHECK(jsonb_typeof(steps)='array' AND jsonb_array_length(steps)>0),
  actor_id uuid NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,agent_id,rev),
  FOREIGN KEY (tenant_id,agent_id) REFERENCES ai.agent(tenant_id,id),
  FOREIGN KEY (tenant_id,actor_id) REFERENCES gov.person(tenant_id,id)
);
COMMENT ON TABLE ai.workflow_revision IS '工作流图修订';
ALTER TABLE ai.workflow_revision ENABLE ROW LEVEL SECURITY;
ALTER TABLE ai.workflow_revision FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON ai.workflow_revision USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);
CREATE TRIGGER z_version BEFORE UPDATE OR DELETE ON ai.workflow_revision FOR EACH ROW EXECUTE FUNCTION gov.reject_change();

CREATE TABLE ai.conversation (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  org_id uuid NOT NULL,
  owner_id uuid NOT NULL,
  external_key text NOT NULL,
  expires_at timestamptz NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,org_id,owner_id,external_key),
  FOREIGN KEY (tenant_id,org_id) REFERENCES gov.org(tenant_id,id),
  FOREIGN KEY (tenant_id,owner_id) REFERENCES gov.person(tenant_id,id)
);
COMMENT ON TABLE ai.conversation IS '助手会话';
ALTER TABLE ai.conversation ENABLE ROW LEVEL SECURITY;
ALTER TABLE ai.conversation FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON ai.conversation USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);
CREATE TRIGGER z_version BEFORE UPDATE ON ai.conversation FOR EACH ROW EXECUTE FUNCTION gov.bump();

CREATE TABLE ai.turn (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  thread_id uuid NOT NULL,
  run_id uuid NOT NULL,
  seq bigint NOT NULL CHECK(seq>0),
  question_ref text NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,thread_id,seq),
  FOREIGN KEY (tenant_id,thread_id) REFERENCES ai.conversation(tenant_id,id),
  FOREIGN KEY (tenant_id,run_id) REFERENCES ai.run(tenant_id,id)
);
COMMENT ON TABLE ai.turn IS '脱敏会话轮次';
ALTER TABLE ai.turn ENABLE ROW LEVEL SECURITY;
ALTER TABLE ai.turn FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON ai.turn USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);
CREATE TRIGGER z_version BEFORE UPDATE OR DELETE ON ai.turn FOR EACH ROW EXECUTE FUNCTION gov.reject_change();

CREATE TABLE plan.progress (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  work_id uuid NOT NULL,
  event_id uuid NOT NULL,
  rev bigint NOT NULL CHECK(rev>0),
  completed numeric(22,6) NOT NULL CHECK(completed>=0 AND completed<>'NaN'),
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,work_id,rev),
  FOREIGN KEY (tenant_id,work_id) REFERENCES plan.work_order(tenant_id,id),
  FOREIGN KEY (tenant_id,event_id) REFERENCES gov.raw_event(tenant_id,id)
);
COMMENT ON TABLE plan.progress IS '工单进度修订';
ALTER TABLE plan.progress ENABLE ROW LEVEL SECURITY;
ALTER TABLE plan.progress FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON plan.progress USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);
CREATE TRIGGER z_version BEFORE UPDATE OR DELETE ON plan.progress FOR EACH ROW EXECUTE FUNCTION gov.reject_change();

CREATE TABLE logi.transfer_event (
  tenant_id uuid NOT NULL,
  id uuid NOT NULL DEFAULT gen_random_uuid(),
  created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  row_ver bigint NOT NULL DEFAULT 1 CHECK(row_ver>0),
  move_id uuid NOT NULL,
  action_id uuid NOT NULL,
  external_key text NOT NULL,
  kind text NOT NULL CHECK(kind IN ('dispatch','loss','return','cancel')),
  qty numeric(22,6) NOT NULL CHECK(qty>0 AND qty<>'NaN'),
  occurred_at timestamptz NOT NULL,
  PRIMARY KEY (tenant_id,id),
  UNIQUE (tenant_id,external_key),
  FOREIGN KEY (tenant_id,move_id) REFERENCES logi.move(tenant_id,id),
  FOREIGN KEY (tenant_id,action_id) REFERENCES decide.action(tenant_id,id)
);
COMMENT ON TABLE logi.transfer_event IS '仓储确认流水';
ALTER TABLE logi.transfer_event ENABLE ROW LEVEL SECURITY;
ALTER TABLE logi.transfer_event FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_boundary ON logi.transfer_event USING (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid) WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id',true),'')::uuid);
CREATE TRIGGER z_version BEFORE UPDATE OR DELETE ON logi.transfer_event FOR EACH ROW EXECUTE FUNCTION gov.reject_change();

CREATE INDEX ON gov.request_record (tenant_id,expires_at);
CREATE INDEX ON logi.transfer_event (tenant_id,move_id,occurred_at);
CREATE UNIQUE INDEX material_pending ON plan.material_change(tenant_id,material_id) WHERE state='pending';
CREATE FUNCTION logi.apply_transfer() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 PERFORM 1 FROM decide.action a JOIN decide.approval p ON (p.tenant_id,p.id)=(a.tenant_id,a.approval_id)
 WHERE a.tenant_id=NEW.tenant_id AND a.id=NEW.action_id AND a.state='done'
 AND (p.move_id=NEW.move_id OR (p.plan_id IS NOT NULL AND a.payload->>'move_id'=NEW.move_id::text))
 AND a.payload->>'kind'=NEW.kind AND (a.payload->>'qty')::numeric>=NEW.qty FOR UPDATE OF a;
 IF NOT FOUND THEN RAISE EXCEPTION 'unverified transfer action'; END IF;
 IF (SELECT sum(qty) FROM logi.transfer_event WHERE tenant_id=NEW.tenant_id AND action_id=NEW.action_id)>
 (SELECT (payload->>'qty')::numeric FROM decide.action WHERE tenant_id=NEW.tenant_id AND id=NEW.action_id)
 THEN RAISE EXCEPTION 'over action quantity'; END IF;
 UPDATE logi.move SET shipped=shipped+CASE WHEN NEW.kind='dispatch' THEN NEW.qty ELSE 0 END,
 lost=lost+CASE WHEN NEW.kind='loss' THEN NEW.qty ELSE 0 END,
 returned=returned+CASE WHEN NEW.kind='return' THEN NEW.qty ELSE 0 END,
 cancelled=cancelled+CASE WHEN NEW.kind='cancel' THEN NEW.qty ELSE 0 END
 WHERE tenant_id=NEW.tenant_id AND id=NEW.move_id;
 IF NOT FOUND THEN RAISE EXCEPTION 'move missing'; END IF;
 RETURN NEW;
END $$;
CREATE TRIGGER transfer_balance AFTER INSERT ON logi.transfer_event FOR EACH ROW EXECUTE FUNCTION logi.apply_transfer();
