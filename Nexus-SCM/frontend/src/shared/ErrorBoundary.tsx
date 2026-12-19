import { Component, type ErrorInfo, type ReactNode } from "react";
import { Button, Result } from "antd";

interface Props {
  children: ReactNode;
  fallback?: ReactNode;
}

interface State {
  hasError: boolean;
  message: string;
}

export class ErrorBoundary extends Component<Props, State> {
  override state: State = { hasError: false, message: "" };

  static getDerivedStateFromError(error: unknown): State {
    return {
      hasError: true,
      message: error instanceof Error ? error.message : "页面渲染出现异常",
    };
  }

  override componentDidCatch(error: Error, info: ErrorInfo): void {
    // 仅输出脱敏后的错误摘要，不打印业务数据。
    console.error("[Nexus SCM] 页面异常", error.name, info.componentStack?.slice(0, 200));
  }

  override render() {
    if (this.state.hasError) {
      if (this.props.fallback) return this.props.fallback;
      return (
        <Result
          status="error"
          title="页面暂时无法显示"
          subTitle={this.state.message}
          extra={
            <Button type="primary" onClick={() => this.setState({ hasError: false, message: "" })}>
              重试
            </Button>
          }
        />
      );
    }
    return this.props.children;
  }
}
