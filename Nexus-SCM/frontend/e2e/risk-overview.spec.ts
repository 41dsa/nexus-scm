import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P10");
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

test("风险总览页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "供应链总监");
  await page.goto("/p/10");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("风险总览 RISK-TRENDS");
  await expect(page.getByRole("button", { name: "查看趋势 2026-12-20" })).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({
      path: path.join(screenshotDir, `risk-overview-${width}.png`),
      fullPage: true,
    });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("风险总览：分级互斥合计、同日关闭重开单列与趋势点事件集下钻", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "供应链总监");
  await page.goto("/p/10");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("风险总览 RISK-TRENDS");

  await expect(
    page.getByText("各等级互斥且活跃之和等于期末活跃", { exact: true }),
  ).toBeVisible();
  await expect(
    page.locator(".ant-alert-description").filter({ hasText: "前期产生且未关闭的风险进入存量但不算本期新增" }).first(),
  ).toBeVisible();
  const levelTable = page.getByLabel("风险分级明细表");
  await expect(levelTable).toContainText("2026-12-20");
  await expect(levelTable).toContainText("低危");
  await expect(levelTable).toContainText("严重");

  // 选择时窗并下钻“同日关闭再重开”的重开事件集
  await page.locator("#risk-trend-from").fill("2026-12-01");
  await page.locator("#risk-trend-to").fill("2026-12-20");
  await page.locator('form[role="search"] button[type="submit"]').click();
  const lastRow = page.getByRole("button", { name: "查看趋势 2026-12-20" });
  await expect(lastRow).toBeVisible();
  await page.getByRole("button", { name: "查看 2026-12-20 重开 事件集" }).click();
  const drillDrawer = page.getByRole("dialog", { name: /事件集 2026-12-20 重开/ });
  await expect(drillDrawer).toBeVisible();
  await expect(drillDrawer).toContainText("同一时窗同一指标事件集：重开 · 2026-12-20");
  await expect(drillDrawer).toContainText("2026-12-01T00:00:00+00:00");
  await expect(drillDrawer).toContainText("2026-12-20T12:00:00+00:00");
  const eventTable = drillDrawer.getByLabel("下钻事件表");
  await expect(eventTable).toContainText("P10-同日关闭重开演示");
  await expect(eventTable).toContainText("重开");
  await page.keyboard.press("Escape");
  await expect(drillDrawer).toBeHidden();

  // 点击趋势点（期末活跃）打开同一时窗同一指标事件集
  await page.getByRole("button", { name: "查看 2026-12-20 期末活跃 趋势点" }).click();
  const activeDrawer = page.getByRole("dialog", { name: /事件集 2026-12-20 期末活跃/ });
  await expect(activeDrawer).toBeVisible();
  await expect(activeDrawer.getByLabel("下钻事件表")).toContainText("P10-同日关闭重开演示");
  await page.keyboard.press("Escape");
  await expect(activeDrawer).toBeHidden();

  // 切换风险分级：只返回该等级行，点位/趋势/列表同一条件
  await page.locator("#risk-trend-level").click();
  await page.getByTitle("高危", { exact: true }).last().click();
  await page.locator('form[role="search"] button[type="submit"]').click();
  await expect(levelTable).toContainText("高危");
  await expect(levelTable).not.toContainText("低危");
  await expect(levelTable).not.toContainText("严重");
  expect(errors).toEqual([]);
});
