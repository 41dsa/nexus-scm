import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P02");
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

test("管理驾驶舱三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "供应链总监");
  await page.goto("/p/2");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("管理驾驶舱 DASHBOARD");
  await expect(page.getByRole("button", { name: /查看严重风险事件/ })).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({
      path: path.join(screenshotDir, `dashboard-${width}.png`),
      fullPage: true,
    });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("管理驾驶舱：快照一致、严重风险下钻去重、敞口并集与 7/30 天趋势切换", async ({
  page,
}) => {
  const errors = collectConsoleErrors(page);
  await login(page, "供应链总监");
  await page.goto("/p/2");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("管理驾驶舱 DASHBOARD");

  await expect(page.getByText("统一快照与业务日：", { exact: false }).first()).toBeVisible();
  await expect(page.getByText("历史流量与当前存量", { exact: false }).first()).toBeVisible();

  // 严重风险卡片下钻：明细事件去重行数等于卡片数
  const severeButton = page.getByRole("button", { name: /查看严重风险事件 \d+/ });
  const severeName = (await severeButton.getAttribute("aria-label")) ?? "";
  const severeCount = Number(severeName.match(/(\d+)/)?.[1] ?? "-1");
  expect(severeCount).toBeGreaterThan(0);
  await severeButton.click();
  const drawer = page.getByRole("dialog", { name: "严重风险事件明细" });
  await expect(drawer).toBeVisible();
  await expect(drawer).toContainText(`严重风险卡片计数 ${severeCount} 与下钻事件去重数 ${severeCount} 一致`);
  await expect(drawer.getByLabel("严重风险事件表").locator("tbody tr.ant-table-row")).toHaveCount(severeCount);
  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();

  // 集团敞口：同一订单行由多风险引用仅计一次
  const exposureTable = page.getByLabel("集团敞口订单行表");
  await expect(exposureTable).toContainText("SO-DEMO-2026-12-03");
  await expect(exposureTable).toContainText("1000");
  await expect(exposureTable).toContainText("2 个风险");

  // 7 天与 30 天趋势切换：重新分桶且期末存量一致
  const trendHeading = page.getByRole("heading", { name: /风险趋势（/ });
  const sevenText = await trendHeading.textContent();
  const sevenActive = sevenText?.match(/期末活跃\s*(\d+)/)?.[1];
  expect(sevenActive).toBeDefined();
  const trendTable = page.getByLabel("趋势分桶表");
  await expect(trendTable).toContainText("2026-12-20");
  await expect(trendTable).not.toContainText("2026-11-21");
  await page.locator("#dashboard-period").click();
  await page.getByTitle("近 30 天", { exact: true }).last().click();
  await page.locator('form[role="search"] button[type="submit"]').click();
  await expect(trendHeading).toContainText("近 30 天");
  const thirtyActive = (await trendHeading.textContent())?.match(/期末活跃\s*(\d+)/)?.[1];
  expect(thirtyActive).toBe(sevenActive);
  await expect(trendTable).toContainText("2026-11-21");
  await expect(trendTable).toContainText("2026-12-20");

  // 重算看板：同一业务日发布同一快照号
  await page.getByRole("button", { name: "重算看板" }).click();
  await expect(page.getByText("看板已按同一快照重算", { exact: false }).first()).toBeVisible();
  await expect(page.getByText("统一快照与业务日：2026-12-20", { exact: false }).first()).toBeVisible();
  expect(errors).toEqual([]);
});
