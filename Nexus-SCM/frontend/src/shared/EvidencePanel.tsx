import type { ReactNode } from "react";
import { Alert, Card, Empty, Tag } from "antd";
import { DateTimeText } from "./Metric";

export interface EvidenceItem {
  id: string;
  orderNo: string;
  occurredAt: string;
  source: string;
  caliber: string;
  revision: number;
  summary?: string;
  invalid?: boolean;
}

export interface AssistantSections {
  facts: string[];
  assumptions: string[];
  conflicts: string[];
  suggestions: string[];
  citations: string[];
}

export function EvidencePanel({
  evidence,
  assistant,
}: {
  evidence: EvidenceItem[];
  assistant?: AssistantSections;
}) {
  const hasCitations = (assistant?.citations.length ?? 0) > 0;
  return (
    <div className="ns-evidence">
      <section className="ns-card" aria-label="证据清单">
        <div className="ns-section-head">
          <h2>证据</h2>
          <span className="ns-hint">按原单、时间、来源、口径与修订号列示</span>
        </div>
        {evidence.length === 0 ? (
          <Empty description="暂无证据，结论需待核验" image={Empty.PRESENTED_IMAGE_SIMPLE} />
        ) : (
          <ul className="ns-evidence-list">
            {evidence.map((item) => (
              <li key={item.id} className="ns-evidence-item">
                <div className="ns-evidence-head">
                  <strong>{item.orderNo}</strong>
                  <Tag>修订 {item.revision}</Tag>
                  {item.invalid ? <Tag color="warning">已失效</Tag> : null}
                </div>
                <div className="ns-evidence-meta">
                  <span>来源：{item.source}</span>
                  <span>口径：{item.caliber}</span>
                  <span>
                    发生时间：<DateTimeText value={item.occurredAt} />
                  </span>
                </div>
                {item.summary ? <p>{item.summary}</p> : null}
              </li>
            ))}
          </ul>
        )}
      </section>

      {assistant ? (
        <section className="ns-card ns-assistant" aria-label="助手分析">
          <div className="ns-section-head">
            <h2>助手分析</h2>
            {!hasCitations ? <Tag color="warning">缺少引用</Tag> : <Tag color="success">已引用证据</Tag>}
          </div>
          {!hasCitations ? (
            <Alert
              type="warning"
              showIcon
              title="缺少引用，已禁用确定性结论"
              description="没有可核验的来源引用时，只能给出待核验说明，不能给出确定性结论。"
            />
          ) : null}
          <dl className="ns-assistant-sections">
            <div>
              <dt>事实</dt>
              <dd>{assistant.facts.length ? assistant.facts.join("；") : "待核验"}</dd>
            </div>
            <div>
              <dt>假设</dt>
              <dd>{assistant.assumptions.length ? assistant.assumptions.join("；") : "无"}</dd>
            </div>
            <div>
              <dt>冲突</dt>
              <dd>{assistant.conflicts.length ? assistant.conflicts.join("；") : "无"}</dd>
            </div>
            <div>
              <dt>建议</dt>
              <dd>{assistant.suggestions.length ? assistant.suggestions.join("；") : "无"}</dd>
            </div>
          </dl>
          {assistant.citations.length ? (
            <div className="ns-citations">
              <span>引用：</span>
              {assistant.citations.map((cite) => (
                <code key={cite}>{cite}</code>
              ))}
            </div>
          ) : null}
        </section>
      ) : null}
    </div>
  );
}

export function EvidenceCardTitle({ title, children }: { title: string; children: ReactNode }) {
  return (
    <Card title={title} size="small" className="ns-card">
      {children}
    </Card>
  );
}
