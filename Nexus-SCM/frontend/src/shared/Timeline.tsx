import { DateTimeText } from "./Metric";

export interface TimelineEvent {
  id: string;
  occurredAt: string;
  receivedAt: string;
  title: string;
  description?: string;
  actor?: string;
  status?: "done" | "current" | "warn";
}

/**
 * 按发生时间排序，并同时显示接收时间；乱序到达的消息保留各自时间。
 */
export function Timeline({ events, ariaLabel = "事件时间线" }: { events: TimelineEvent[]; ariaLabel?: string }) {
  const ordered = [...events].sort(
    (a, b) => new Date(a.occurredAt).getTime() - new Date(b.occurredAt).getTime(),
  );
  return (
    <ol className="ns-timeline" aria-label={ariaLabel}>
      {ordered.map((event) => (
        <li key={event.id} className={`ns-timeline-item ns-timeline-${event.status ?? "done"}`}>
          <div className="ns-timeline-dot" aria-hidden="true" />
          <div className="ns-timeline-content">
            <div className="ns-timeline-head">
              <strong>{event.title}</strong>
              {event.actor ? <span className="ns-hint">{event.actor}</span> : null}
            </div>
            {event.description ? <p>{event.description}</p> : null}
            <div className="ns-timeline-times">
              <span>
                发生时间：<DateTimeText value={event.occurredAt} />
              </span>
              <span>
                接收时间：<DateTimeText value={event.receivedAt} />
              </span>
            </div>
          </div>
        </li>
      ))}
    </ol>
  );
}
