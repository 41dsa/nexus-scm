import type { FormEvent, ReactNode } from "react";
import { Button } from "antd";

export interface FilterBarProps {
  children: ReactNode;
  onSubmit?: () => void;
  onReset?: () => void;
  submitLabel?: string;
  resetLabel?: string;
  extra?: ReactNode;
  ariaLabel?: string;
}

export function FilterBar({
  children,
  onSubmit,
  onReset,
  submitLabel = "查询",
  resetLabel = "清除筛选",
  extra,
  ariaLabel = "筛选条件",
}: FilterBarProps) {
  const handleSubmit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    onSubmit?.();
  };
  return (
    <form className="ns-card ns-filter-bar" role="search" aria-label={ariaLabel} onSubmit={handleSubmit}>
      <div className="ns-filter-fields">{children}</div>
      <div className="ns-filter-actions">
        {extra}
        {onReset ? (
          <Button htmlType="button" onClick={onReset}>
            {resetLabel}
          </Button>
        ) : null}
        <Button type="primary" htmlType="submit">
          {submitLabel}
        </Button>
      </div>
    </form>
  );
}

export function FilterField({
  label,
  htmlFor,
  children,
}: {
  label: string;
  htmlFor: string;
  children: ReactNode;
}) {
  return (
    <div className="ns-filter-field">
      <label htmlFor={htmlFor}>{label}</label>
      {children}
    </div>
  );
}
