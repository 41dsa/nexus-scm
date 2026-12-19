import { useCallback, useEffect, useRef, type ReactNode } from "react";
import { Drawer } from "antd";

export interface DetailDrawerProps {
  open: boolean;
  title: ReactNode;
  onClose: () => void;
  children: ReactNode;
  footer?: ReactNode;
  extra?: ReactNode;
  width?: number;
  ariaLabel?: string;
  onAfterClose?: () => void;
}

/**
 * 详情抽屉：Escape 关闭、焦点陷阱、关闭后焦点回到触发入口。
 */
export function DetailDrawer({
  open,
  title,
  onClose,
  children,
  footer,
  extra,
  width = 480,
  ariaLabel,
  onAfterClose,
}: DetailDrawerProps) {
  const triggerRef = useRef<HTMLElement | null>(null);

  useEffect(() => {
    if (open) {
      const active = document.activeElement;
      if (active instanceof HTMLElement && !active.closest(".ant-drawer")) {
        triggerRef.current = active;
      }
    }
  }, [open]);

  const handleAfterOpenChange = useCallback(
    (visible: boolean) => {
      if (!visible) {
        onAfterClose?.();
        const trigger = triggerRef.current;
        triggerRef.current = null;
        window.setTimeout(() => {
          trigger?.focus();
        }, 0);
      }
    },
    [onAfterClose],
  );

  return (
    <Drawer
      open={open}
      title={title}
      onClose={onClose}
      size={width}
      extra={extra}
      footer={footer}
      destroyOnHidden
      afterOpenChange={handleAfterOpenChange}
      aria-label={ariaLabel ?? (typeof title === "string" ? title : "详情")}
      rootClassName="ns-drawer"
    >
      <div className="ns-drawer-body">{children}</div>
    </Drawer>
  );
}
