import { useMemo, useState, type ReactNode } from "react";
import { Badge, Button, Drawer, Menu, Select } from "antd";
import { useLocation, useNavigate } from "react-router";
import { useMediaQuery } from "../hooks/useMediaQuery";
import { useSessionController } from "../auth/SessionContext";
import { MODULES, PAGES, PAGES_BY_ID } from "../app/navigation";
import { visiblePageIds } from "../app/permissions";
import { orgLabel } from "../app/orgLabels";
import { LoadingState } from "../shared/States";

export interface AppShellProps {
  children: ReactNode;
  dataTime?: string;
  todoCount?: number;
  /** 自检页可覆盖当前页面元数据 */
  activePageId?: string;
}

function buildMenuItems(visibleIds: Set<string>) {
  return MODULES.flatMap((module) => {
    const children = module.pageIds
      .filter((id) => visibleIds.has(id))
      .map((id) => {
        const page = PAGES_BY_ID[id]!;
        return { key: page.id, label: `${page.title}` };
      });
    if (children.length === 0) return [];
    return [
      {
        key: `module-${module.name}`,
        label: module.name,
        children,
      },
    ];
  });
}

export function AppShell({ children, dataTime, todoCount = 0, activePageId }: AppShellProps) {
  const { state, switchOrg, logout } = useSessionController();
  const navigate = useNavigate();
  const location = useLocation();
  const mobile = useMediaQuery("(max-width: 960px)");
  const [navOpen, setNavOpen] = useState(false);
  const [switching, setSwitching] = useState(false);

  const activePage = useMemo(() => {
    if (activePageId) return PAGES_BY_ID[activePageId];
    const match = location.pathname.match(/^\/p\/(\d+)/);
    if (match) return PAGES.find((page) => page.index === Number(match[1]));
    return undefined;
  }, [activePageId, location.pathname]);

  const visibleIds = useMemo(
    () => visiblePageIds(state.permissions, PAGES),
    [state.permissions],
  );
  const menuItems = useMemo(() => buildMenuItems(visibleIds), [visibleIds]);
  const activeModule = activePage?.module;
  const [openKeys, setOpenKeys] = useState<string[]>(activeModule ? [`module-${activeModule}`] : []);
  const currentOpenKeys =
    activeModule && !openKeys.includes(`module-${activeModule}`)
      ? [...openKeys, `module-${activeModule}`]
      : openKeys;

  const handleNavigate = (key: string) => {
    const page = PAGES_BY_ID[key];
    if (page) {
      navigate(page.path);
      setNavOpen(false);
    }
  };

  const handleOrgChange = async (orgId: string) => {
    setSwitching(true);
    try {
      await switchOrg(orgId);
    } finally {
      setSwitching(false);
    }
  };

  const navContent = (
    <nav className="ns-nav-inner" aria-label="主导航">
      <button type="button" className="ns-brand" onClick={() => navigate("/")} aria-label="返回首页">
        <strong>NEXUS</strong> SCM
      </button>
      {menuItems.length === 0 ? (
        <p className="ns-nav-empty">当前组织暂无可用模块</p>
      ) : (
        <Menu
          theme="dark"
          mode="inline"
          items={menuItems}
          selectedKeys={activePage ? [activePage.id] : []}
          openKeys={currentOpenKeys}
          onOpenChange={(keys) => setOpenKeys(keys)}
          onClick={({ key }) => handleNavigate(key)}
          className="ns-menu"
        />
      )}
    </nav>
  );

  return (
    <div className="ns-app">
      <a className="ns-skip-link" href="#main-content">
        跳到主要内容
      </a>
      <aside className="ns-nav" aria-label="侧栏导航">
        {navContent}
      </aside>
      <div className="ns-shell">
        <header className="ns-top">
          <div className="ns-top-left">
            {mobile ? (
              <Button
                className="ns-menu-toggle"
                aria-label="打开导航菜单"
                onClick={() => setNavOpen(true)}
              >
                菜单
              </Button>
            ) : null}
            <span className="ns-breadcrumb">
              {activePage ? `${activePage.module} / ${activePage.title}` : location.pathname === "/framework-check" ? "工程自检 / 共享组件" : "Nexus SCM"}
            </span>
          </div>
          <div className="ns-top-right">
            <label className="ns-org-select">
              <span className="ns-sr-only">切换组织</span>
              <Select
                aria-label="切换组织"
                value={state.orgId ?? undefined}
                options={state.orgIds.map((id) => ({ value: id, label: orgLabel(id) }))}
                onChange={(value) => void handleOrgChange(value)}
                style={{ minWidth: 142 }}
                popupMatchSelectWidth={false}
              />
            </label>
            <span className="ns-data-time">数据时点：{dataTime ?? "待核验"}</span>
            <Badge count={todoCount} color="#B42336" showZero>
              <Button onClick={() => navigate("/p/3")} aria-label={`待办 ${todoCount}`}>
                待办
              </Button>
            </Badge>
            <Button onClick={logout} aria-label="退出登录">
              退出
            </Button>
          </div>
        </header>
        {switching || state.status === "loading" ? (
          <div className="ns-loading-overlay" role="status" aria-live="polite">
            <LoadingState rows={3} label="正在切换组织并重新鉴权" />
          </div>
        ) : null}
        <main id="main-content" className="ns-body" tabIndex={-1}>
          {children}
        </main>
      </div>
      <Drawer
        open={navOpen}
        onClose={() => setNavOpen(false)}
        placement="left"
        size={280}
        title="Nexus SCM 导航"
        rootClassName="ns-mobile-nav"
        styles={{ body: { padding: 0, background: "#101E30" } }}
      >
        {navContent}
      </Drawer>
    </div>
  );
}
