import { lazy, Suspense, type ReactNode } from "react";
import { ConfigProvider } from "antd";
import zhCN from "antd/locale/zh_CN";
import { QueryClientProvider } from "@tanstack/react-query";
import { createBrowserRouter, Navigate, Outlet, RouterProvider, useRouteError } from "react-router";
import { nexusTheme } from "./design/theme";
import { createQueryClient } from "./app/queryClient";
import { SessionProvider, useSessionController } from "./auth/SessionContext";
import { AppShell } from "./components/AppShell";
import { ErrorBoundary } from "./shared/ErrorBoundary";
import { ErrorState } from "./shared/States";
import { LoginPage, FullScreenLoading } from "./pages/LoginPage";
import { LoadingState, NotFoundState } from "./shared/States";

const PagePlaceholder = lazy(() =>
  import("./pages/PagePlaceholder").then((module) => ({ default: module.PagePlaceholder })),
);
const FrameworkDemoPage = lazy(() =>
  import("./pages/FrameworkDemoPage").then((module) => ({ default: module.FrameworkDemoPage })),
);
const JobStatusPage = lazy(() =>
  import("./pages/JobStatusPage").then((module) => ({ default: module.JobStatusPage })),
);
const UserManagementPage = lazy(() =>
  import("./pages/UserManagementPage").then((module) => ({ default: module.UserManagementPage })),
);
const AuditLogPage = lazy(() =>
  import("./pages/AuditLogPage").then((module) => ({ default: module.AuditLogPage })),
);
const RolePermissionsPage = lazy(() =>
  import("./pages/RolePermissionsPage").then((module) => ({ default: module.RolePermissionsPage })),
);
const OrganizationsPage = lazy(() =>
  import("./pages/OrganizationsPage").then((module) => ({ default: module.OrganizationsPage })),
);
const TasksPage = lazy(() =>
  import("./pages/TasksPage").then((module) => ({ default: module.TasksPage })),
);
const NotificationsPage = lazy(() =>
  import("./pages/NotificationsPage").then((module) => ({ default: module.NotificationsPage })),
);
const DataSourcesPage = lazy(() =>
  import("./pages/DataSourcesPage").then((module) => ({ default: module.DataSourcesPage })),
);
const WorkspacePage = lazy(() =>
  import("./pages/WorkspacePage").then((module) => ({ default: module.WorkspacePage })),
);
const MasterDataPage = lazy(() =>
  import("./pages/MasterDataPage").then((module) => ({ default: module.MasterDataPage })),
);
const InventoryPage = lazy(() =>
  import("./pages/InventoryPage").then((module) => ({ default: module.InventoryPage })),
);
const SuppliersPage = lazy(() =>
  import("./pages/SuppliersPage").then((module) => ({ default: module.SuppliersPage })),
);
const TiersPage = lazy(() =>
  import("./pages/TiersPage").then((module) => ({ default: module.TiersPage })),
);
const InventoryHealthPage = lazy(() =>
  import("./pages/InventoryHealthPage").then((module) => ({ default: module.InventoryHealthPage })),
);
const ShipmentsPage = lazy(() =>
  import("./pages/ShipmentsPage").then((module) => ({ default: module.ShipmentsPage })),
);
const IndicatorsPage = lazy(() =>
  import("./pages/IndicatorsPage").then((module) => ({ default: module.IndicatorsPage })),
);
const PoliciesPage = lazy(() =>
  import("./pages/PoliciesPage").then((module) => ({ default: module.PoliciesPage })),
);
const OrdersPage = lazy(() =>
  import("./pages/OrdersPage").then((module) => ({ default: module.OrdersPage })),
);
const AgentsPage = lazy(() =>
  import("./pages/AgentsPage").then((module) => ({ default: module.AgentsPage })),
);
const KnowledgePage = lazy(() =>
  import("./pages/KnowledgePage").then((module) => ({ default: module.KnowledgePage })),
);
const EfficiencyPage = lazy(() =>
  import("./pages/EfficiencyPage").then((module) => ({ default: module.EfficiencyPage })),
);
const SavingsPage = lazy(() =>
  import("./pages/SavingsPage").then((module) => ({ default: module.SavingsPage })),
);
const RisksPage = lazy(() =>
  import("./pages/RisksPage").then((module) => ({ default: module.RisksPage })),
);
const OrderHistoryPage = lazy(() =>
  import("./pages/OrderHistoryPage").then((module) => ({ default: module.OrderHistoryPage })),
);
const ForecastsPage = lazy(() =>
  import("./pages/ForecastsPage").then((module) => ({ default: module.ForecastsPage })),
);
const TrackingPage = lazy(() =>
  import("./pages/TrackingPage").then((module) => ({ default: module.TrackingPage })),
);
const JourneysPage = lazy(() =>
  import("./pages/JourneysPage").then((module) => ({ default: module.JourneysPage })),
);
const AssistantPage = lazy(() =>
  import("./pages/AssistantPage").then((module) => ({ default: module.AssistantPage })),
);
const RunsPage = lazy(() =>
  import("./pages/RunsPage").then((module) => ({ default: module.RunsPage })),
);
const ReturnsPage = lazy(() =>
  import("./pages/ReturnsPage").then((module) => ({ default: module.ReturnsPage })),
);
const ImportsPage = lazy(() =>
  import("./pages/ImportsPage").then((module) => ({ default: module.ImportsPage })),
);
const GlobalMapPage = lazy(() =>
  import("./pages/GlobalMapPage").then((module) => ({ default: module.GlobalMapPage })),
);
const RiskOverviewPage = lazy(() =>
  import("./pages/RiskOverviewPage").then((module) => ({ default: module.RiskOverviewPage })),
);
const DelaysPage = lazy(() =>
  import("./pages/DelaysPage").then((module) => ({ default: module.DelaysPage })),
);
const AgentConfigPage = lazy(() =>
  import("./pages/AgentConfigPage").then((module) => ({ default: module.AgentConfigPage })),
);
const QualityPage = lazy(() =>
  import("./pages/QualityPage").then((module) => ({ default: module.QualityPage })),
);
const ApprovalRoutesPage = lazy(() =>
  import("./pages/ApprovalRoutesPage").then((module) => ({ default: module.ApprovalRoutesPage })),
);
const DashboardPage = lazy(() =>
  import("./pages/DashboardPage").then((module) => ({ default: module.DashboardPage })),
);
const NodeDetailsPage = lazy(() =>
  import("./pages/NodeDetailsPage").then((module) => ({ default: module.NodeDetailsPage })),
);
const IntelligencePage = lazy(() =>
  import("./pages/IntelligencePage").then((module) => ({ default: module.IntelligencePage })),
);
const PurchaseLinesPage = lazy(() =>
  import("./pages/PurchaseLinesPage").then((module) => ({ default: module.PurchaseLinesPage })),
);
const TransfersPage = lazy(() =>
  import("./pages/TransfersPage").then((module) => ({ default: module.TransfersPage })),
);

const queryClient = createQueryClient();

function LazyRoute({ children }: { children: ReactNode }) {
  return <Suspense fallback={<LoadingState rows={3} label="正在加载页面" />}>{children}</Suspense>;
}

function ShellLayout() {
  return (
    <ErrorBoundary>
      <AppShell>
        <Outlet />
      </AppShell>
    </ErrorBoundary>
  );
}

function RouteError() {
  const error = useRouteError();
  return (
    <div className="ns-body">
      <NotFoundState description={error instanceof Error ? error.message : "页面不存在或无法打开。"} />
    </div>
  );
}

const router = createBrowserRouter([
  {
    path: "/",
    element: <ShellLayout />,
    errorElement: <RouteError />,
    children: [
      { index: true, element: <Navigate to="/p/1" replace /> },
      { path: "p/59", element: <LazyRoute><UserManagementPage /></LazyRoute> },
      { path: "p/63", element: <LazyRoute><AuditLogPage /></LazyRoute> },
      { path: "p/60", element: <LazyRoute><RolePermissionsPage /></LazyRoute> },
      { path: "p/61", element: <LazyRoute><OrganizationsPage /></LazyRoute> },
      { path: "p/3", element: <LazyRoute><TasksPage /></LazyRoute> },
      { path: "p/4", element: <LazyRoute><NotificationsPage /></LazyRoute> },
      { path: "p/54", element: <LazyRoute><DataSourcesPage /></LazyRoute> },
      { path: "p/1", element: <LazyRoute><WorkspacePage /></LazyRoute> },
      { path: "p/56", element: <LazyRoute><MasterDataPage /></LazyRoute> },
      { path: "p/28", element: <LazyRoute><InventoryPage /></LazyRoute> },
      { path: "p/17", element: <LazyRoute><SuppliersPage /></LazyRoute> },
      { path: "p/21", element: <LazyRoute><TiersPage /></LazyRoute> },
      { path: "p/29", element: <LazyRoute><InventoryHealthPage /></LazyRoute> },
      { path: "p/34", element: <LazyRoute><ShipmentsPage /></LazyRoute> },
      { path: "p/8", element: <LazyRoute><IndicatorsPage /></LazyRoute> },
      { path: "p/14", element: <LazyRoute><PoliciesPage /></LazyRoute> },
      { path: "p/24", element: <LazyRoute><OrdersPage /></LazyRoute> },
      { path: "p/44", element: <LazyRoute><AgentsPage /></LazyRoute> },
      { path: "p/47", element: <LazyRoute><KnowledgePage /></LazyRoute> },
      { path: "p/50", element: <LazyRoute><EfficiencyPage /></LazyRoute> },
      { path: "p/51", element: <LazyRoute><SavingsPage /></LazyRoute> },
      { path: "p/11", element: <LazyRoute><RisksPage /></LazyRoute> },
      { path: "p/27", element: <LazyRoute><OrderHistoryPage /></LazyRoute> },
      { path: "p/30", element: <LazyRoute><ForecastsPage /></LazyRoute> },
      { path: "p/33", element: <LazyRoute><TrackingPage /></LazyRoute> },
      { path: "p/35", element: <LazyRoute><JourneysPage /></LazyRoute> },
      { path: "p/43", element: <LazyRoute><AssistantPage /></LazyRoute> },
      { path: "p/48", element: <LazyRoute><RunsPage /></LazyRoute> },
      { path: "p/53", element: <LazyRoute><ReturnsPage /></LazyRoute> },
      { path: "p/55", element: <LazyRoute><ImportsPage /></LazyRoute> },
      { path: "p/5", element: <LazyRoute><GlobalMapPage /></LazyRoute> },
      { path: "p/10", element: <LazyRoute><RiskOverviewPage /></LazyRoute> },
      { path: "p/36", element: <LazyRoute><DelaysPage /></LazyRoute> },
      { path: "p/45", element: <LazyRoute><AgentConfigPage /></LazyRoute> },
      { path: "p/57", element: <LazyRoute><QualityPage /></LazyRoute> },
      { path: "p/62", element: <LazyRoute><ApprovalRoutesPage /></LazyRoute> },
      { path: "p/2", element: <LazyRoute><DashboardPage /></LazyRoute> },
      { path: "p/9", element: <LazyRoute><NodeDetailsPage /></LazyRoute> },
      { path: "p/13", element: <LazyRoute><IntelligencePage /></LazyRoute> },
      { path: "p/22", element: <LazyRoute><PurchaseLinesPage /></LazyRoute> },
      { path: "p/32", element: <LazyRoute><TransfersPage /></LazyRoute> },
      { path: "p/:index", element: <LazyRoute><PagePlaceholder /></LazyRoute> },
      { path: "jobs/:jobId", element: <LazyRoute><JobStatusPage /></LazyRoute> },
      { path: "framework-check", element: <LazyRoute><FrameworkDemoPage /></LazyRoute> },
      { path: "*", element: <NotFoundState /> },
    ],
  },
]);

function AppGate() {
  const { state } = useSessionController();
  if (state.status === "anonymous") {
    return <LoginPage />;
  }
  if (state.status === "loading") {
    return <FullScreenLoading>{state.token ? "正在获取身份与授权范围…" : "正在恢复会话…"}</FullScreenLoading>;
  }
  if (state.status === "error") {
    return (
      <div className="ns-login">
        <div className="ns-login-card ns-card">
          <ErrorState
            status={null}
            problem={{
              code: "UNAVAILABLE",
              message:
                typeof state.error === "string"
                  ? state.error
                  : state.error?.message ?? "无法连接服务",
              trace: "tr-session",
              retryable: true,
            }}
            onRetry={() => window.location.reload()}
            onLogin={() => window.location.reload()}
          />
        </div>
      </div>
    );
  }
  return <RouterProvider router={router} />;
}

export function App() {
  return (
    <ConfigProvider theme={nexusTheme} locale={zhCN}>
      <QueryClientProvider client={queryClient}>
        <SessionProvider>
          <AppGate />
        </SessionProvider>
      </QueryClientProvider>
    </ConfigProvider>
  );
}

export default App;
