import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate } from "react-router";
import { Alert, Button, Descriptions, Input, Modal, Tag, message } from "antd";
import type { ColumnsType } from "antd/es/table";
import { useApi, useSession } from "../auth/SessionContext";
import { orgLabel } from "../app/orgLabels";
import { hasPermission } from "../app/permissions";
import { listQueryKey } from "../app/queryKeys";
import { createIntentKey } from "../api/client";
import type { Problem } from "../api/client";
import type { components } from "../api/contract";
import { PageHeader } from "../shared/PageHeader";
import { FilterBar, FilterField } from "../shared/FilterBar";
import { DataTable } from "../shared/DataTable";
import { DetailDrawer } from "../shared/DetailDrawer";
import { StatusTag } from "../shared/StatusTag";
import { EmptyState, ErrorState, LoadingState } from "../shared/States";

type SupplierRow = components["schemas"]["SuppliersRow"];
type SupplierPage = components["schemas"]["SuppliersRowPage"];

const MATERIAL_LABELS: Record<string, string> = {
  "00000000-0000-0000-0000-000000000031": "MCU-3201",
};
const SITE_LABELS: Record<string, string> = {
  "00000000-0000-0000-0000-000000000040": "苏州仓",
  "00000000-0000-0000-0000-000000000041": "上海仓",
};

interface QueryFailure {
  ok: false;
  status: number;
  problem?: Problem;
}
interface QuerySuccess {
  ok: true;
  page: SupplierPage;
  status: number;
}

function materialLabel(id: string): string {
  return MATERIAL_LABELS[id] ?? id.slice(0, 8);
}
function siteLabel(id: string): string {
  return SITE_LABELS[id] ?? id.slice(0, 8);
}

export function SuppliersPage() {
  const api = useApi();
  const session = useSession();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [messageApi, contextHolder] = message.useMessage();
  const canRegister = hasPermission(session.permissions, "suppliers.register");
  const canExport = hasPermission(session.permissions, "suppliers.export");

  const [draftKeyword, setDraftKeyword] = useState("");
  const [draftMaterial, setDraftMaterial] = useState("");
  const [draftExpires, setDraftExpires] = useState("");
  const [applied, setApplied] = useState<{ keyword: string; materialId: string; expires: string }>({
    keyword: "",
    materialId: "",
    expires: "",
  });
  const [cursors, setCursors] = useState<(string | undefined)[]>([undefined]);
  const [cursorIndex, setCursorIndex] = useState(0);

  const [selected, setSelected] = useState<SupplierRow | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [registerOpen, setRegisterOpen] = useState(false);
  const [exportOpen, setExportOpen] = useState(false);
  const [modalError, setModalError] = useState<{ status: number; problem?: Problem } | null>(null);
  const [intentKey, setIntentKey] = useState("");
  const [legalNo, setLegalNo] = useState("");
  const [name, setName] = useState("");
  const [validFrom, setValidFrom] = useState("");
  const [lastJobId, setLastJobId] = useState<string | null>(null);

  const currentCursor = cursors[cursorIndex];
  const query = useQuery({
    queryKey: listQueryKey({
      resource: "suppliers",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
      filters: applied,
      cursor: currentCursor ?? null,
      snapshot: null,
    }),
    enabled: Boolean(session.orgId && session.status === "authenticated"),
    queryFn: async (): Promise<QuerySuccess | QueryFailure> => {
      const result = await api.get("/suppliers", {
        query: {
          keyword: applied.keyword.trim() || undefined,
          material_id: applied.materialId.trim() || undefined,
          expires_before: applied.expires.trim() || undefined,
          cursor: currentCursor,
          limit: 30,
        },
      });
      if (result.error || !result.data) {
        return { ok: false, status: result.status, problem: result.error };
      }
      return { ok: true, page: result.data, status: result.status };
    },
  });
  const rows = query.data?.ok ? query.data.page.items : [];
  const pageData = query.data?.ok ? query.data.page : null;

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ["list"] });
    void query.refetch();
  };

  const openRegister = () => {
    setModalError(null);
    setIntentKey(createIntentKey());
    setLegalNo("");
    setName("");
    setValidFrom(new Date().toISOString());
    setRegisterOpen(true);
  };

  const openExport = () => {
    setModalError(null);
    setIntentKey(createIntentKey());
    setExportOpen(true);
  };

  const registerMutation = useMutation({
    mutationFn: async () =>
      api.post("/suppliers/register", {
        body: { legal_no: legalNo.trim(), name: name.trim(), valid_from: validFrom.trim() },
        idempotencyKey: intentKey,
      }),
    onSuccess: (result) => {
      if (result.error || !result.data) {
        setModalError({ status: result.status, problem: result.error });
        return;
      }
      void messageApi.success("供应商主体已登记");
      setRegisterOpen(false);
      refresh();
    },
  });

  const exportMutation = useMutation({
    mutationFn: async () =>
      api.post("/suppliers/export", {
        body: {
          snapshot_id: createIntentKey(),
          filters: {
            ...(applied.keyword.trim() ? { keyword: applied.keyword.trim() } : {}),
            ...(applied.materialId.trim() ? { material_id: applied.materialId.trim() } : {}),
          },
        },
        idempotencyKey: intentKey,
      }),
    onSuccess: (result) => {
      if (result.error || !result.data) {
        setModalError({ status: result.status, problem: result.error });
        return;
      }
      const jobId =
        result.data && typeof result.data === "object" && "job_id" in result.data
          ? String(result.data.job_id)
          : null;
      setLastJobId(jobId);
      void messageApi.success("导出任务已受理");
      setExportOpen(false);
    },
  });

  const columns: ColumnsType<SupplierRow> = useMemo(
    () => [
      { title: "统一主体号", dataIndex: "legal_no", key: "legal_no", width: 190 },
      { title: "供应商简称", dataIndex: "name", key: "name", width: 190 },
      {
        title: "状态",
        dataIndex: "state",
        key: "state",
        width: 110,
        render: (value: string) => <StatusTag status={value} />,
      },
      {
        title: "认证有效期",
        dataIndex: "expires",
        key: "expires",
        width: 130,
        render: (value?: string) => value ?? "待核验",
      },
      {
        title: "在供品类",
        dataIndex: "material_ids",
        key: "material_ids",
        width: 180,
        render: (value: string[]) =>
          value.length ? value.slice(0, 3).map((m) => <Tag key={m}>{materialLabel(m)}</Tag>) : "无有效供应关系",
      },
      {
        title: "供货地点",
        dataIndex: "site_ids",
        key: "site_ids",
        width: 160,
        render: (value?: string[]) =>
          value && value.length ? value.map((s) => siteLabel(s)).join("、") : "—",
      },
    ],
    [],
  );

  const busy = registerMutation.isPending || exportMutation.isPending;

  return (
    <>
      {contextHolder}
      <PageHeader
        objectName="供应商列表"
        objectCode="SUPPLIERS"
        title="供应商列表"
        subtitle="按统一主体号唯一识别，同名不同主体不合并；认证过期不进入合格清单；导出名录不包含联系人及价格。"
        dataTime={pageData?.as_of ? new Date(pageData.as_of).toLocaleString("zh-CN") : "待核验"}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        snapshot={pageData?.snapshot_id ?? "实时"}
        actions={
          <>
            <Button onClick={refresh}>刷新</Button>
            {canExport ? (
              <Button onClick={openExport}>导出名录</Button>
            ) : null}
            {canRegister ? (
              <Button type="primary" onClick={openRegister}>
                登记主体
              </Button>
            ) : null}
          </>
        }
      />

      <FilterBar
        onSubmit={() => {
          setApplied({ keyword: draftKeyword, materialId: draftMaterial, expires: draftExpires });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
        onReset={() => {
          setDraftKeyword("");
          setDraftMaterial("");
          setDraftExpires("");
          setApplied({ keyword: "", materialId: "", expires: "" });
          setCursors([undefined]);
          setCursorIndex(0);
        }}
      >
        <FilterField label="主体名称或统一主体号" htmlFor="sup-keyword">
          <Input
            id="sup-keyword"
            name="keyword"
            value={draftKeyword}
            onChange={(event) => setDraftKeyword(event.target.value)}
            placeholder="例如 华东"
            allowClear
          />
        </FilterField>
        <FilterField label="在供物料 ID" htmlFor="sup-material">
          <Input
            id="sup-material"
            name="material_id"
            value={draftMaterial}
            onChange={(event) => setDraftMaterial(event.target.value)}
            placeholder="物料 UUID（可选）"
            allowClear
          />
        </FilterField>
        <FilterField label="认证有效期不早于" htmlFor="sup-expires">
          <Input
            id="sup-expires"
            name="expires_before"
            type="date"
            value={draftExpires}
            onChange={(event) => setDraftExpires(event.target.value)}
          />
        </FilterField>
      </FilterBar>

      {lastJobId ? (
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          title={`最近导出任务：${lastJobId}`}
          action={
            <Button size="small" onClick={() => navigate(`/jobs/${lastJobId}`)}>
              查看任务
            </Button>
          }
        />
      ) : null}

      {query.isLoading ? <LoadingState label="正在加载供应商" /> : null}
      {query.data && !query.data.ok ? (
        <ErrorState
          status={query.data.status}
          problem={query.data.problem}
          onRetry={() => void query.refetch()}
          onLogin={() => window.location.reload()}
        />
      ) : null}
      {query.data && query.data.ok ? (
        <DataTable<SupplierRow>
          ariaLabel="供应商列表"
          columns={columns}
          rows={rows}
          total={rows.length}
          page={1}
          pageSize={30}
          onPageChange={() => undefined}
          loading={query.isFetching}
          onRowActivate={(row) => {
            setModalError(null);
            setSelected(row);
            setDrawerOpen(true);
          }}
          rowAriaLabel={(row) => `查看供应商 ${row.name}`}
          mobileFields={[
            { key: "legal_no", label: "主体号", render: (row) => row.legal_no },
            { key: "name", label: "简称", render: (row) => row.name },
            { key: "state", label: "状态", render: (row) => <StatusTag status={row.state} /> },
            { key: "expires", label: "认证有效期", render: (row) => row.expires ?? "待核验" },
          ]}
          cursorPagination={{
            hasNext: Boolean(pageData?.next_cursor),
            hasPrev: cursorIndex > 0,
            onNext: () => {
              if (!pageData?.next_cursor) return;
              const next = [...cursors];
              next[cursorIndex + 1] = pageData.next_cursor;
              setCursors(next);
              setCursorIndex(cursorIndex + 1);
            },
            onPrev: () => setCursorIndex(Math.max(0, cursorIndex - 1)),
            pageIndex: cursorIndex,
            summary: `第 ${cursorIndex + 1} 页 · 本页 ${rows.length} 条`,
          }}
          emptyContent={
            <EmptyState
              title="当前条件下无记录"
              description="可清除筛选条件后重试。"
              onClear={() => {
                setDraftKeyword("");
                setDraftMaterial("");
                setDraftExpires("");
                setApplied({ keyword: "", materialId: "", expires: "" });
                setCursors([undefined]);
                setCursorIndex(0);
              }}
            />
          }
        />
      ) : null}

      <DetailDrawer
        open={drawerOpen}
        title={selected ? `供应商 ${selected.name}` : "供应商详情"}
        onClose={() => setDrawerOpen(false)}
        ariaLabel="供应商详情"
      >
        {selected ? (
          <div className="ns-detail-stack">
            <Descriptions column={1} bordered size="small">
              <Descriptions.Item label="统一主体号">{selected.legal_no}</Descriptions.Item>
              <Descriptions.Item label="供应商简称">{selected.name}</Descriptions.Item>
              <Descriptions.Item label="状态">
                <StatusTag status={selected.state} />
              </Descriptions.Item>
              <Descriptions.Item label="认证有效期">{selected.expires ?? "待核验"}</Descriptions.Item>
              <Descriptions.Item label="在供品类">
                {selected.material_ids.length
                  ? selected.material_ids.map(materialLabel).join("、")
                  : "无有效供应关系"}
              </Descriptions.Item>
              <Descriptions.Item label="供货地点">
                {selected.site_ids && selected.site_ids.length
                  ? selected.site_ids.map(siteLabel).join("、")
                  : "—"}
              </Descriptions.Item>
              <Descriptions.Item label="版本">{selected.row_ver}</Descriptions.Item>
              <Descriptions.Item label="内容摘要">
                <code className="ns-digest">{selected.digest}</code>
              </Descriptions.Item>
            </Descriptions>
            <Alert
              type="info"
              showIcon
              title="导出说明"
              description="导出名录仅含主体号、简称、状态、认证有效期、在供品类与供货地点；不包含未授权联系人和价格字段。"
            />
          </div>
        ) : null}
      </DetailDrawer>

      <Modal
        open={registerOpen}
        title="登记供应商主体"
        onCancel={() => setRegisterOpen(false)}
        footer={null}
        destroyOnHidden
      >
        <div className="ns-detail-stack">
          <Alert
            type="info"
            showIcon
            title="按统一主体号唯一识别"
            description="合同主体号不同的供应商即使简称相同也分别登记，不自动合并。"
          />
          <FilterField label="统一社会信用代码 / 主体号" htmlFor="sup-legal">
            <Input
              id="sup-legal"
              name="legal_no"
              value={legalNo}
              onChange={(event) => setLegalNo(event.target.value)}
              placeholder="例如 91310000XXXX"
            />
          </FilterField>
          <FilterField label="供应商简称" htmlFor="sup-name">
            <Input
              id="sup-name"
              name="name"
              value={name}
              onChange={(event) => setName(event.target.value)}
              placeholder="供应商简称"
            />
          </FilterField>
          <FilterField label="生效时间（ISO，含时区）" htmlFor="sup-from">
            <Input
              id="sup-from"
              name="valid_from"
              value={validFrom}
              onChange={(event) => setValidFrom(event.target.value)}
            />
          </FilterField>
          {modalError ? <ErrorState status={modalError.status} problem={modalError.problem} /> : null}
          <Button
            type="primary"
            loading={busy}
            disabled={!legalNo.trim() || !name.trim() || !validFrom.trim()}
            onClick={() => registerMutation.mutate()}
          >
            确认登记
          </Button>
        </div>
      </Modal>

      <Modal
        open={exportOpen}
        title="导出供应商名录"
        onCancel={() => setExportOpen(false)}
        footer={null}
        destroyOnHidden
      >
        <div className="ns-detail-stack">
          <Alert
            type="info"
            showIcon
            title="按当前筛选导出"
            description="导出文件受下载权限保护；不包含联系人及价格字段，公式型内容按文本处理。"
          />
          <p className="ns-hint">
            当前筛选：关键字 {applied.keyword || "全部"}；物料 {applied.materialId || "全部"}；认证有效期{" "}
            {applied.expires || "不限"}
          </p>
          {modalError ? <ErrorState status={modalError.status} problem={modalError.problem} /> : null}
          <Button type="primary" loading={busy} onClick={() => exportMutation.mutate()}>
            确认导出
          </Button>
        </div>
      </Modal>
    </>
  );
}
