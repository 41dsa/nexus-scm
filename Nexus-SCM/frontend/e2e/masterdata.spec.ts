import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P56");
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

test("主数据：提交变更、禁止自审、他人审核生效与历史保留", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/56");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("主数据 MASTER-DATA");

  const filter = page.locator("#md-code-filter");
  await filter.fill("MCU-3201");
  await filter.press("Enter");
  const row = page.getByRole("button", { name: "查看物料 MCU-3201" });
  await expect(row).toBeVisible();

  const external = `EXT-E2E-${Date.now()}`;
  await page.getByRole("button", { name: "提交变更" }).click();
  await page.locator("#prop-material").click();
  await page.locator(".ant-select-item-option").filter({ hasText: "MCU-3201" }).click();
  await page.locator("#prop-external").fill(external);
  await page.locator("#prop-uom").fill("BOX");
  await page.locator("#prop-factor").fill("10");
  await page.getByRole("button", { name: /提交申请/ }).click();
  await expect(page.getByText("变更申请已提交，等待他人审核")).toBeVisible();

  // 申请人在详情中尝试自审 → 服务端拒绝并显示原因
  await row.focus();
  await row.press("Enter");
  await page.getByRole("button", { name: "审核通过" }).click();
  await page.locator("#md-review-reason").fill("自己审核");
  await page.getByRole("button", { name: /确认通过/ }).click();
  await expect(page.getByText("申请人不能审核本人提交的主数据变更").first()).toBeVisible();
  await page.keyboard.press("Escape");
  await page.keyboard.press("Escape");

  // 切换到供应链总监审核通过
  await login(page, "供应链总监");
  await page.goto("/p/56");
  const filter2 = page.locator("#md-code-filter");
  await filter2.fill("MCU-3201");
  await filter2.press("Enter");
  await row.focus();
  await row.press("Enter");
  await page.getByRole("button", { name: "审核通过" }).click();
  await page.locator("#md-review-reason").fill("核对无误");
  await page.getByRole("button", { name: /确认通过/ }).click();
  await expect(page.getByText("审核已通过，变更已生效")).toBeVisible();
  await expect(row).toContainText("BOX");
  await expect(row).toContainText(external);
  await expect(row).toContainText("10");
  expect(errors.filter((text) => !text.includes("status of 403"))).toEqual([]);
});

test("主数据页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/56");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("主数据 MASTER-DATA");
  await expect(page.locator(".ant-table-row").first()).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `masterdata-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});
