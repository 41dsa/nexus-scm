import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P05");
mkdirSync(screenshotDir, { recursive: true });

async function login(page: Page, accountLabel: string): Promise<void> {
  await page.goto("/");
  await page.evaluate(() => window.localStorage.clear());
  await page.reload();
  await page.getByRole("button", { name: `以${accountLabel}身份登录` }).click();
  await expect(page.getByRole("navigation", { name: "主导航" })).toBeVisible();
}

function collectConsoleErrors(page: Page): string[] {
  const errors: string[] = [];
  page.on("console", (msg) => {
    if (msg.type() === "error") errors.push(msg.text());
  });
  page.on("pageerror", (err) => errors.push(err.message));
  return errors;
}

test("全球地图页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/5");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("全球地图 MAP");
  await expect(page.getByRole("button", { name: "查看节点 WH-SUZHOU" })).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `global-map-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("全球地图：风险与地域同条件筛选、聚合点独立计数、线路运单集合与节点导入", async ({
  page,
}) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/5");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("全球地图 MAP");

  // 坐标缺失节点进入未定位列表，仍计入授权范围汇总
  const unlocatedTable = page.getByLabel("未定位节点表");
  await expect(unlocatedTable).toContainText("SH-01");
  await expect(unlocatedTable).toContainText("坐标缺失");
  await expect(unlocatedTable).toContainText("仍计入授权范围汇总");
  await expect(page.getByRole("button", { name: "查看节点 SITE-NB" })).toBeVisible();

  // 风险等级过滤：点位、线路与列表使用同一条件
  await page.locator("#map-level").click();
  await page.getByTitle("严重", { exact: true }).last().click();
  await page.locator('form[role="search"] button[type="submit"]').click();
  await expect(page.getByRole("button", { name: "查看节点 SITE-NB" })).toBeVisible();
  await expect(page.getByRole("button", { name: "查看节点 WH-SUZHOU" })).toHaveCount(0);
  await page.getByRole("button", { name: "清除筛选" }).click();
  await expect(page.getByRole("button", { name: "查看节点 WH-SUZHOU" })).toBeVisible();

  // 地域过滤：节点/线路按地域，未定位节点仍保留并计入汇总
  await page.locator("#map-region").click();
  await page.getByTitle("海外", { exact: true }).last().click();
  await page.locator('form[role="search"] button[type="submit"]').click();
  await expect(page.getByRole("button", { name: "查看节点 SITE-LON" })).toBeVisible();
  await expect(page.getByRole("button", { name: "查看节点 WH-SUZHOU" })).toHaveCount(0);
  await expect(unlocatedTable).toContainText("SH-01");
  await page.getByRole("button", { name: "清除筛选" }).click();
  await expect(page.getByRole("button", { name: "查看节点 WH-SUZHOU" })).toBeVisible();

  // 低缩放聚合点：展开列出各节点身份与独立计数
  await page.locator("#map-zoom").click();
  await page.getByTitle("0 · 聚合视图", { exact: true }).last().click();
  await page.locator('form[role="search"] button[type="submit"]').click();
  const clusterTable = page.getByLabel("聚合点表");
  await expect(clusterTable).toContainText("WH-SUZHOU");
  await expect(clusterTable).toContainText("SITE-HZ");
  await expect(clusterTable).toContainText("等级 3");
  await expect(clusterTable).toContainText("线路 5");
  await expect(clusterTable).toContainText("运单 5");
  await expect(clusterTable).toContainText("风险 1");
  await page.getByRole("button", { name: "清除筛选" }).click();
  await expect(page.getByRole("button", { name: "查看节点 WH-SUZHOU" })).toBeVisible();

  // 选中线路：展示起讫点与运单集合、定位过期末次位置及采集时间
  const routeRow = page.getByRole("button", { name: "查看线路 WH-SUZHOU→SITE-NJ" });
  await routeRow.focus();
  await routeRow.press("Enter");
  const routeDrawer = page.getByRole("dialog", { name: /线路 WH-SUZHOU→SITE-NJ/ });
  await expect(routeDrawer).toBeVisible();
  await expect(routeDrawer).toContainText("起点");
  await expect(routeDrawer).toContainText("WH-SUZHOU");
  await expect(routeDrawer).toContainText("终点");
  await expect(routeDrawer).toContainText("SITE-NJ");
  await expect(routeDrawer).toContainText("存在定位过期运单");
  const waybillTable = routeDrawer.getByLabel("运单集合表");
  await expect(waybillTable).toContainText("SHP-P33-01");
  await expect(waybillTable).toContainText("SHP-P33-02");
  await expect(waybillTable).toContainText("顺丰模拟");
  await expect(waybillTable).toContainText("中通模拟");
  await expect(waybillTable).toContainText("定位过期");
  await expect(waybillTable).toContainText("SITE-HZ");
  await page.keyboard.press("Escape");
  await expect(routeDrawer).toBeHidden();

  // 导入节点清单：带坐标仓库与一个无坐标仓库
  await page.getByRole("button", { name: "导入节点" }).click();
  const importModal = page.getByRole("dialog", { name: "导入节点" });
  await expect(importModal).toBeVisible();
  await expect(importModal).toContainText("坐标成对");
  await page.locator("#map-import-file").click();
  await page
    .locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option")
    .filter({ hasText: "node_import" })
    .first()
    .click();
  await importModal.getByRole("button", { name: "开始导入" }).click();
  await expect(importModal).toBeHidden();
  await expect(page.getByRole("button", { name: "查看节点 NODE-P05-01" })).toBeVisible();
  await expect(unlocatedTable).toContainText("NODE-P05-NOCOORD");
  expect(errors).toEqual([]);
});
