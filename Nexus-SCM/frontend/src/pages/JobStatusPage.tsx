import { useMutation, useQuery } from "@tanstack/react-query";
import { useParams } from "react-router";
import { Button, Card, Descriptions } from "antd";
import { useApi, useSession } from "../auth/SessionContext";
import { detailQueryKey } from "../app/queryKeys";
import { PageHeader } from "../shared/PageHeader";
import { StatusTag } from "../shared/StatusTag";
import { ErrorState, LoadingState } from "../shared/States";

interface JobResponse {
  job_id: string;
  state: string;
  progress: number;
  trace: string;
  result_ids: string[];
  failures: { id: string; problem: { code: string; message: string; trace: string; retryable: boolean } }[];
  file_id?: string;
  error?: { code: string; message: string; trace: string; retryable: boolean };
}

export function JobStatusPage() {
  const { jobId } = useParams();
  const api = useApi();
  const session = useSession();

  const downloadMutation = useMutation({
    mutationFn: async (fileId: string) => {
      const result = await api.get("/files/{file_id}/download", { path: { file_id: fileId } });
      if (result.error || !result.data) {
        throw new Error(result.error?.message ?? "无法获取下载地址");
      }
      return result.data;
    },
    onSuccess: (data) => {
      window.open(data.download_url, "_blank", "noopener");
    },
  });

  const query = useQuery({
    queryKey: detailQueryKey({
      resource: "jobs",
      id: jobId ?? "",
      orgId: session.orgId,
      permissionRevision: session.permissionRevision,
    }),
    enabled: Boolean(jobId && session.orgId),
    queryFn: async () => {
      const result = await api.get("/jobs/{job_id}", { path: { job_id: jobId! } });
      if (result.error || !result.data) {
        return { ok: false as const, status: result.status, problem: result.error };
      }
      return { ok: true as const, data: result.data as unknown as JobResponse };
    },
  });

  return (
    <>
      <PageHeader
        title="任务状态"
        objectName="后台任务"
        objectCode={jobId ?? "未知"}
        scope={session.orgId ?? "当前授权组织"}
        subtitle="断线或超时后按原任务编号恢复进度，不重复提交。"
      />
      {query.isLoading ? <LoadingState label="正在查询任务" /> : null}
      {query.data && !query.data.ok ? (
        <ErrorState
          status={query.data.status}
          problem={query.data.problem}
          onRetry={() => void query.refetch()}
          onLogin={() => window.location.reload()}
        />
      ) : null}
      {query.data && query.data.ok ? (
        <Card className="ns-card">
          <Descriptions column={1} bordered size="small">
            <Descriptions.Item label="任务编号">{query.data.data.job_id}</Descriptions.Item>
            <Descriptions.Item label="状态">
              <StatusTag status={query.data.data.state} />
            </Descriptions.Item>
            <Descriptions.Item label="进度">{query.data.data.progress}%</Descriptions.Item>
            <Descriptions.Item label="结果资源">
              {query.data.data.result_ids.length ? query.data.data.result_ids.join("、") : "暂无"}
            </Descriptions.Item>
            <Descriptions.Item label="失败项">
              {query.data.data.failures.length ? (
                <ul>
                  {query.data.data.failures.map((item) => (
                    <li key={item.id}>
                      {item.id}：{item.problem.message}（{item.problem.code}）
                    </li>
                  ))}
                </ul>
              ) : (
                "无"
              )}
            </Descriptions.Item>
            <Descriptions.Item label="关联号">
              <code>{query.data.data.trace}</code>
            </Descriptions.Item>
            {query.data.data.file_id ? (
              <Descriptions.Item label="结果文件">
                <Button
                  loading={downloadMutation.isPending}
                  onClick={() => {
                    const fid = query.data?.ok ? query.data.data.file_id : undefined;
                    if (fid) downloadMutation.mutate(fid);
                  }}
                >
                  下载文件 {query.data.data.file_id}
                </Button>
              </Descriptions.Item>
            ) : null}
          </Descriptions>
        </Card>
      ) : null}
    </>
  );
}
