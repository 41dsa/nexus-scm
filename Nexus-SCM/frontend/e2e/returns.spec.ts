import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P53");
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

test("ROI分析页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "财务经理");
  await page.goto("/p/53");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("ROI分析 RETURNS");
  await expect(page.getByRole("button", { name: "查看项目回报 ROI示例项目" })).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `returns-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("ROI分析：确认直接节省 ROI 114.4%、回收期、估算独立与情景试算隔离", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "财务经理");
  await page.goto("/p/53");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("ROI分析 RETURNS");

  const exampleRow = page.getByRole("button", { name: "查看项目回报 ROI示例项目" });
  await expect(exampleRow).toContainText("180 CNY");
  await expect(exampleRow).toContainText("386 CNY");
  await expect(exampleRow).toContainText("114.4%");
  await expect(exampleRow).toContainText("2 个月");
  const zeroRow = page.getByRole("button", { name: "查看项目回报 零投入试点" });
  await expect(zeroRow).toContainText("不适用");
  const negativeRow = page.getByRole("button", { name: "查看项目回报 负现金流项目" });
  await expect(negativeRow).toContainText("-100%");
  await expect(negativeRow).toContainText("不适用");

  await exampleRow.focus();
  await exampleRow.press("Enter");
  const drawer = page.getByRole("dialog", { name: /项目回报 ROI示例项目/ });
  await expect(drawer).toBeVisible();
  await expect(drawer).toContainText("180 CNY（150 / 30）");
  await expect(drawer).toContainText("386 CNY");
  await expect(drawer).toContainText("114.4%");
  await expect(drawer).toContainText("2 个月");
  await expect(drawer).toContainText("128 CNY");
  await expect(drawer).toContainText("估算避免损失（独立，不进入 ROI）");
  await expect(drawer.getByLabel("逐月净现金流表")).toContainText("2026-10-01");
  await expect(drawer.getByLabel("逐月净现金流表")).toContainText("-100");
  await expect(drawer.getByLabel("逐月净现金流表")).toContainText("110");
  await expect(drawer).toContainText("实际台账与假设试算隔离");
  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();

  // 情景试算：兑现率 0.8 + 情景投入 200/10，不改变实际台账数值与 ROI
  await page.locator("#returns-realization").fill("0.8");
  await page.locator("#returns-scenario-one").fill("200");
  await page.locator("#returns-scenario-rec").fill("10");
  await page.locator('form[role="search"] button[type="submit"]').click();
  await expect(exampleRow).toContainText("180 CNY");
  await expect(exampleRow).toContainText("386 CNY");
  await expect(exampleRow).toContainText("114.4%");
  await expect(exampleRow).toContainText("210");
  await expect(exampleRow).toContainText("308.8");
  await expect(exampleRow).toContainText("47%");
  await expect(zeroRow).toContainText("不适用");
  await exampleRow.focus();
  await exampleRow.press("Enter");
  const scenarioDrawer = page.getByRole("dialog", { name: /项目回报 ROI示例项目/ });
  await expect(scenarioDrawer.getByLabel("情景试算对比表")).toContainText("210（200 / 10）");
  await expect(scenarioDrawer.getByLabel("情景试算对比表")).toContainText("308.8（兑现率 0.8）");
  await expect(scenarioDrawer.getByLabel("情景试算对比表")).toContainText("47%");
  await expect(scenarioDrawer).toContainText("不改变真实收益台账");
  await expect(scenarioDrawer).toContainText("114.4%");
  expect(errors).toEqual([]);
});
