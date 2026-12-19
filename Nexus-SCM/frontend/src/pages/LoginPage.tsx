import { useState, type ReactNode } from "react";
import { Alert, Button, Card } from "antd";
import { DEV_ACCOUNTS, useSessionController } from "../auth/SessionContext";

export function LoginPage() {
  const { state, loginWithDevAccount } = useSessionController();
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  const handleLogin = async (account: string) => {
    setBusy(account);
    setError(null);
    try {
      await loginWithDevAccount(account);
    } catch (err) {
      setError(err instanceof Error ? err.message : "登录失败");
    } finally {
      setBusy(null);
    }
  };

  const sessionError = typeof state.error === "object" && state.error ? state.error.message : state.error;

  return (
    <main className="ns-login" aria-labelledby="login-title">
      <section className="ns-card ns-login-card">
        <div className="ns-login-brand">
          <strong>NEXUS</strong> SCM
        </div>
        <h1 id="login-title">企业供应链智能监控</h1>
        <p className="ns-hint">使用企业单点登录进入。本地开发环境可使用模拟账号查看权限范围。</p>
        {sessionError ? <Alert type="warning" showIcon title={String(sessionError)} /> : null}
        {error ? <Alert type="error" showIcon title={error} /> : null}
        <div className="ns-login-accounts" role="group" aria-label="本地模拟账号">
          {DEV_ACCOUNTS.map((account) => (
            <Button
              key={account.key}
              size="large"
              block
              loading={busy === account.key}
              disabled={busy !== null && busy !== account.key}
              onClick={() => void handleLogin(account.key)}
              aria-label={`以${account.label}身份登录`}
            >
              <span className="ns-account-name">{account.label}</span>
              <span className="ns-account-hint">{account.hint}</span>
            </Button>
          ))}
        </div>
        <p className="ns-hint">生产环境将跳转至企业身份提供方，不提供模拟账号登录。</p>
      </section>
    </main>
  );
}

export function FullScreenLoading({ children }: { children?: ReactNode }) {
  return (
    <div className="ns-login" role="status" aria-live="polite">
      <Card className="ns-login-card">
        <div className="ns-login-brand">
          <strong>NEXUS</strong> SCM
        </div>
        <p>{children ?? "正在恢复会话…"}</p>
      </Card>
    </div>
  );
}
