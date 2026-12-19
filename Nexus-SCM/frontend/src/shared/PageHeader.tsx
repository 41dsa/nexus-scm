import type { ReactNode } from "react";

export interface PageHeaderProps {
  /** 业务对象名称，例如“调拨单” */
  objectName?: string;
  /** 业务编号，例如“M-700” */
  objectCode?: string;
  title: string;
  subtitle?: string;
  dataTime?: string;
  scope?: string;
  snapshot?: string;
  actions?: ReactNode;
}

export function PageHeader({
  objectName,
  objectCode,
  title,
  subtitle,
  dataTime,
  scope,
  snapshot,
  actions,
}: PageHeaderProps) {
  const heading = objectName && objectCode ? `${objectName} ${objectCode}` : title;
  return (
    <header className="ns-page-header">
      <div className="ns-page-header-main">
        {objectName && objectCode ? <div className="ns-eyebrow">{objectName} · {objectCode}</div> : null}
        <h1>{heading}</h1>
        {subtitle ? <p className="ns-page-subtitle">{subtitle}</p> : null}
        <dl className="ns-page-meta" aria-label="页面口径">
          <div>
            <dt>数据时点</dt>
            <dd>{dataTime ?? "待核验"}</dd>
          </div>
          <div>
            <dt>范围</dt>
            <dd>{scope ?? "当前授权组织"}</dd>
          </div>
          <div>
            <dt>快照</dt>
            <dd>{snapshot ?? "未发布"}</dd>
          </div>
        </dl>
      </div>
      {actions ? <div className="ns-page-actions">{actions}</div> : null}
    </header>
  );
}
