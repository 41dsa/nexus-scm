import { useParams } from "react-router";
import { Alert, Card } from "antd";
import { PAGES } from "../app/navigation";
import { PageHeader } from "../shared/PageHeader";
import { NotFoundState } from "../shared/States";
import { useSession } from "../auth/SessionContext";
import { orgLabel } from "../app/orgLabels";

/**
 * 页面骨架占位：共享框架已接入，具体业务由对应 P 任务实现真实接口与交互。
 */
export function PagePlaceholder() {
  const { index } = useParams();
  const session = useSession();
  const page = PAGES.find((item) => item.index === Number(index));
  if (!page) {
    return <NotFoundState description="未找到对应的页面编号。" />;
  }
  return (
    <>
      <PageHeader
        title={page.title}
        subtitle={`${page.module} · 页面编号 ${page.id}`}
        scope={session.orgId ? orgLabel(session.orgId) : "当前授权组织"}
        dataTime="待核验"
        snapshot="未发布"
      />
      <Card className="ns-card">
        <Alert
          type="info"
          showIcon
          title={`${page.title} 已接入共享框架`}
          description={`该页面的数据访问、接口与业务交互将在任务 ${page.id} 中按 OpenAPI 契约与设计资料实现。当前可验证导航、权限显隐、主题与响应式布局。`}
        />
      </Card>
    </>
  );
}
