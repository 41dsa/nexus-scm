import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P29");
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

test("库存健康：覆盖天数、安全与物理缺口分列、分类筛选与详情依据", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/29");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("库存健康 INVENTORY-HEALTH");
  const row = page.getByRole("button", { name: "查看库存健康 MCU-3201 苏州仓" });
  await expect(row).toBeVisible();
  await expect(row).toContainText("紧缺");
  await expect(row).toContainText("3.75 天");
  await expect(row).toContainText("650");

  await row.focus();
  await row.press("Enter");
  await expect(page.getByRole("dialog", { name: "库存健康 MCU-3201" })).toBeVisible();
  await expect(page.getByText("安全差额与物理缺口分开列示", { exact: false })).toBeVisible();
  await expect(page.getByText("判断依据")).toBeVisible();
  await page.keyboard.press("Escape");

  await page.locator("#health-filter").click();
  await page.getByTitle("紧缺", { exact: true }).click();
  await page.getByRole("button", { name: /查\s*询/ }).click();
  await expect(row).toBeVisible();

  await page.locator("#health-filter").click();
  await page.getByTitle("健康", { exact: true }).click();
  await page.getByRole("button", { name: /查\s*询/ }).click();
  await expect(page.getByText("当前条件下无记录")).toBeVisible();
  expect(errors).toEqual([]);
});

test("库存健康页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/29");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("库存健康 INVENTORY-HEALTH");
  await expect(page.locator(".ant-table-row").first()).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `inventory-health-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});
