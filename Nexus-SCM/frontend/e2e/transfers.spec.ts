import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P32");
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

async function pick(page: Page, selector: string, text: string): Promise<void> {
  await page.locator(selector).click();
  await page
    .locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option")
    .filter({ hasText: text })
    .first()
    .click();
  await page.waitForTimeout(250);
}

test("库存调拨页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/32");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("库存调拨 TRANSFERS");
  await expect(page.getByRole("button", { name: "查看调拨 MV-P32-DEMO-01" })).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({
      path: path.join(screenshotDir, `transfers-${width}.png`),
      fullPage: true,
    });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("库存调拨：守恒明细、同仓拒绝与跨仓建议草稿生成", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/32");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("库存调拨 TRANSFERS");

  const row = page.getByRole("button", { name: "查看调拨 MV-P32-DEMO-01" });
  await expect(row).toBeVisible();
  await expect(row).toContainText("300");
  await row.focus();
  await row.press("Enter");
  const drawer = page.getByRole("dialog", { name: /调拨 MV-P32-DEMO-01/ });
  await expect(drawer).toBeVisible();
  await expect(drawer).toContainText("出库量 = 目标实收 + 未签收在途 + 已确认损耗 + 直接退回来源");
  await expect(drawer).toContainText("700 / 700 / 400 / 250");
  await expect(drawer).toContainText("300 / 0 / 0 / 0");
  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();

  await page.getByRole("button", { name: "发起调拨建议" }).click();
  const modal = page.getByRole("dialog", { name: "发起调拨建议" });
  await expect(modal).toBeVisible();
  await pick(page, "#transfer-propose-origin", "WH-SUZHOU");
  await pick(page, "#transfer-propose-target", "WH-SUZHOU");
  await pick(page, "#transfer-propose-material", "MCU-3201");
  await page.locator("#transfer-propose-qty").fill("10");
  await modal.getByRole("button", { name: "提交建议" }).click();
  await expect(modal).toContainText("同仓调拨申请无效");

  await pick(page, "#transfer-propose-target", "SITE-HZ");
  await modal.getByRole("button", { name: "提交建议" }).click();
  await expect(modal).toBeHidden();
  await expect(page.getByText("调拨建议已校验并生成草稿与待审批实例", { exact: false }).first()).toBeVisible();
  await expect(page.getByRole("button", { name: /查看调拨 MV-/ })).toHaveCount(2);
  expect(errors.filter((entry) => !entry.includes("status of 422"))).toEqual([]);
});
