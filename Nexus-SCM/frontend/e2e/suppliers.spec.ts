import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P17");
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

test("供应商列表：同名不同主体不合并、筛选、详情与导出名录", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/17");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("供应商列表 SUPPLIERS");
  await expect(page.getByRole("button", { name: "查看供应商 模拟电子元件供应商" })).toBeVisible();

  const stamp = Date.now();
  const sharedName = `同名简称-${stamp}`;
  for (let i = 1; i <= 2; i += 1) {
    await page.getByRole("button", { name: "登记主体" }).click();
    await expect(page.getByRole("dialog", { name: "登记供应商主体" })).toBeVisible();
    await page.locator("#sup-legal").fill(`L-E2E-${stamp}-${i}`);
    await page.locator("#sup-name").fill(sharedName);
    await page.getByRole("button", { name: /确认登记/ }).click();
    await expect(page.getByText("供应商主体已登记")).toBeVisible();
  }

  const keyword = page.locator("#sup-keyword");
  await keyword.fill(sharedName);
  await keyword.press("Enter");
  const rows = page.getByRole("button", { name: `查看供应商 ${sharedName}` });
  await expect(rows).toHaveCount(2);

  await rows.first().focus();
  await rows.first().press("Enter");
  await expect(page.getByRole("dialog", { name: `供应商 ${sharedName}` })).toBeVisible();
  await expect(page.getByRole("dialog", { name: `供应商 ${sharedName}` })).toContainText("不包含未授权联系人和价格字段");
  await page.keyboard.press("Escape");

  await page.getByRole("button", { name: "导出名录" }).click();
  await expect(page.getByText("按当前筛选导出")).toBeVisible();
  await page.getByRole("button", { name: /确认导出/ }).click();
  await expect(page.getByText(/最近导出任务/)).toBeVisible();
  await expect(page.getByText("导出任务已受理")).toBeVisible();
  expect(errors).toEqual([]);
});

test("供应商列表页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/17");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("供应商列表 SUPPLIERS");
  await expect(page.locator(".ant-table-row").first()).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `suppliers-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});
