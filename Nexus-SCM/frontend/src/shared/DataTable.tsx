import type { ReactNode } from "react";
import { Table, type TableProps } from "antd";
import { useMediaQuery } from "../hooks/useMediaQuery";

export interface DataTableProps<T extends { id: string }> {
  columns: TableProps<T>["columns"];
  rows: T[];
  total: number;
  page: number;
  pageSize: number;
  onPageChange: (page: number, pageSize: number) => void;
  loading?: boolean;
  onRowActivate?: (row: T) => void;
  rowAriaLabel?: (row: T) => string;
  emptyContent?: ReactNode;
  /** 窄屏卡片摘要字段；未提供时展示前若干非操作列。 */
  mobileFields?: { key: string; label: string; render: (row: T) => ReactNode }[];
  ariaLabel?: string;
  toolbar?: ReactNode;
  /** 游标分页模式：服务端未返回总数时使用上一页/下一页。 */
  cursorPagination?: {
    hasNext: boolean;
    hasPrev: boolean;
    onNext: () => void;
    onPrev: () => void;
    pageIndex: number;
    summary?: string;
  };
}

const DEFAULT_PAGE_SIZE = 30;
const MAX_PAGE_SIZE = 100;

/**
 * 服务端分页列表。
 * - 分页默认 30 行、上限 100 行，只滚动表格内部
 * - 稳定 id 作为行键
 * - ≤600px 切换为带标签的行卡片
 * - 行支持键盘 Enter 打开详情
 */
export function DataTable<T extends { id: string }>({
  columns,
  rows,
  total,
  page,
  pageSize,
  onPageChange,
  loading = false,
  onRowActivate,
  rowAriaLabel,
  emptyContent,
  mobileFields,
  ariaLabel = "数据列表",
  toolbar,
  cursorPagination,
}: DataTableProps<T>) {
  const narrow = useMediaQuery("(max-width: 600px)");
  const safePageSize = Math.min(pageSize || DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE);

  if (narrow) {
    return (
      <div className="ns-table-wrap" role="region" aria-label={ariaLabel}>
        {toolbar ? <div className="ns-table-toolbar">{toolbar}</div> : null}
        {rows.length === 0 ? (
          <div className="ns-card">{emptyContent ?? "当前条件下无记录"}</div>
        ) : (
          <div className="ns-mobile-cards" role="list" aria-busy={loading}>
            {rows.map((row) => {
              const fields = mobileFields ?? deriveMobileFields(columns);
              return (
                <article key={row.id} className="ns-card ns-mobile-card" role="listitem">
                  <button
                    type="button"
                    className="ns-mobile-card-trigger"
                    aria-label={rowAriaLabel ? rowAriaLabel(row) : `查看 ${row.id}`}
                    onClick={() => onRowActivate?.(row)}
                    disabled={!onRowActivate}
                  >
                    {fields.map((field) => (
                      <span key={field.key} className="ns-mobile-field">
                        <span className="ns-mobile-label">{field.label}</span>
                        <span className="ns-mobile-value">{field.render(row)}</span>
                      </span>
                    ))}
                  </button>
                </article>
              );
            })}
          </div>
        )}
        {cursorPagination ? (
          <CursorFooter {...cursorPagination} />
        ) : (
          <PaginationFooter
            total={total}
            page={page}
            pageSize={safePageSize}
            onPageChange={onPageChange}
          />
        )}
      </div>
    );
  }

  return (
    <div className="ns-table-wrap" role="region" aria-label={ariaLabel}>
      {toolbar ? <div className="ns-table-toolbar">{toolbar}</div> : null}
      <div className="ns-card ns-table-card">
        <div className="ns-table-scroll">
          <Table<T>
            columns={columns}
            dataSource={rows}
            rowKey="id"
            loading={loading}
            pagination={
              cursorPagination
                ? false
                : {
                    current: page,
                    pageSize: safePageSize,
                    total,
                    showSizeChanger: true,
                    pageSizeOptions: [30, 50, 100],
                    showTotal: (count) => `共 ${count} 条`,
                    onChange: onPageChange,
                  }
            }
            locale={{ emptyText: emptyContent ?? "当前条件下无记录" }}
            scroll={{ x: "max-content" }}
            onRow={(row) => ({
              tabIndex: 0,
              role: "button",
              "aria-label": rowAriaLabel ? rowAriaLabel(row) : `查看 ${row.id}`,
              onClick: () => onRowActivate?.(row),
              onKeyDown: (event) => {
                if (event.key === "Enter" || event.key === " ") {
                  if (event.target === event.currentTarget) {
                    event.preventDefault();
                    onRowActivate?.(row);
                  }
                }
              },
              style: { cursor: onRowActivate ? "pointer" : "default" },
            })}
          />
        </div>
        {cursorPagination ? (
          <div className="ns-table-cursor-footer">
            <CursorFooter {...cursorPagination} />
          </div>
        ) : null}
      </div>
    </div>
  );
}

function CursorFooter({
  hasNext,
  hasPrev,
  onNext,
  onPrev,
  pageIndex,
  summary,
}: {
  hasNext: boolean;
  hasPrev: boolean;
  onNext: () => void;
  onPrev: () => void;
  pageIndex: number;
  summary?: string;
}) {
  return (
    <div className="ns-mobile-pager">
      <span>{summary ?? `第 ${pageIndex + 1} 页`}</span>
      <div>
        <button type="button" disabled={!hasPrev} onClick={onPrev}>
          上一页
        </button>
        <button type="button" disabled={!hasNext} onClick={onNext}>
          下一页
        </button>
      </div>
    </div>
  );
}

function readPath(row: unknown, dataIndex: unknown): unknown {
  if (Array.isArray(dataIndex)) {
    return dataIndex.reduce<unknown>(
      (acc, part) => (acc as Record<string, unknown> | undefined)?.[String(part)],
      row,
    );
  }
  return (row as Record<string, unknown>)[String(dataIndex)];
}

function deriveMobileFields<T>(
  columns: TableProps<T>["columns"],
): { key: string; label: string; render: (row: T) => ReactNode }[] {
  if (!columns) return [];
  const result: { key: string; label: string; render: (row: T) => ReactNode }[] = [];
  for (const col of columns) {
    if (!col || !("dataIndex" in col) || col.dataIndex === undefined) continue;
    const key = Array.isArray(col.dataIndex) ? col.dataIndex.join(".") : String(col.dataIndex);
    const label = typeof col.title === "string" ? col.title : key;
    const dataIndex = col.dataIndex;
    result.push({
      key,
      label,
      render: (row: T) => {
        const value = readPath(row, dataIndex);
        if (typeof col.render === "function") {
          return col.render(value, row, 0) as ReactNode;
        }
        return String(value ?? "");
      },
    });
  }
  return result.slice(0, 5);
}

function PaginationFooter({
  total,
  page,
  pageSize,
  onPageChange,
}: {
  total: number;
  page: number;
  pageSize: number;
  onPageChange: (page: number, pageSize: number) => void;
}) {
  const pages = Math.max(1, Math.ceil(total / pageSize));
  return (
    <div className="ns-mobile-pager">
      <span>
        第 {page} / {pages} 页 · 共 {total} 条
      </span>
      <div>
        <button
          type="button"
          disabled={page <= 1}
          onClick={() => onPageChange(page - 1, pageSize)}
        >
          上一页
        </button>
        <button
          type="button"
          disabled={page >= pages}
          onClick={() => onPageChange(page + 1, pageSize)}
        >
          下一页
        </button>
      </div>
    </div>
  );
}
