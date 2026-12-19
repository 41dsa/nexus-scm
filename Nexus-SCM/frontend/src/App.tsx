import { ConfigProvider } from "antd";
import zhCN from "antd/locale/zh_CN";
import { QueryClientProvider } from "@tanstack/react-query";
import { createBrowserRouter, RouterProvider } from "react-router";
import { nexusTheme } from "./design/theme";
import { createQueryClient } from "./app/queryClient";

const queryClient = createQueryClient();

function BootPage() {
  return (
    <main className="ns-body" aria-labelledby="boot-title">
      <section className="ns-card">
        <h1 id="boot-title">Nexus SCM 企业供应链智能监控</h1>
        <p>系统基础工程已就绪，业务模块将按开发计划接入。</p>
      </section>
    </main>
  );
}

const router = createBrowserRouter([
  {
    path: "/",
    element: <BootPage />,
  },
]);

export function App() {
  return (
    <ConfigProvider theme={nexusTheme} locale={zhCN}>
      <QueryClientProvider client={queryClient}>
        <RouterProvider router={router} />
      </QueryClientProvider>
    </ConfigProvider>
  );
}

export default App;
