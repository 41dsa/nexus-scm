import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P01");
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

test("个人工作台：任务排序列表、收藏视图与重新进入恢复", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "采购经理");
  await page.goto("/p/1");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("个人工作台 WORKSPACE");
  const row = page.getByRole("button", { name: /^查看工作台任务/ }).first();
  await expect(row).toBeVisible();

  // 按风险等级筛选并收藏视图
  await page.locator("#workspace-level-filter").click();
  await page.getByTitle("L2", { exact: true }).click();
  await page.getByRole("button", { name: /查\s*询/ }).click();
  await expect(row).toBeVisible();
  await page.getByRole("button", { name: "收藏当前视图" }).click();
  await expect(page.getByText("保存本人筛选条件")).toBeVisible();
  await expect(page.getByRole("button", { name: "保存视图" })).toBeDisabled();
  await page.locator("#workspace-view-name").fill("E2E个人视图");
  await page.getByRole("button", { name: "保存视图" }).click();
  await expect(page.getByText("视图已收藏")).toBeVisible();

  // 重新进入（无筛选参数）恢复收藏视图
  await page.goto("/p/1");
  await expect(page.getByText("已恢复收藏视图：E2E个人视图")).toBeVisible();
  await expect(row).toBeVisible();

  // 打开详情抽屉并跳转待办中心
  await row.focus();
  await row.press("Enter");
  await expect(page.getByText("内容摘要")).toBeVisible();
  await page.getByRole("button", { name: "前往待办中心" }).click();
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("待办任务 TASKS");
  expect(errors).toEqual([]);
});

test("个人工作台三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "采购经理");
  await page.goto("/p/1");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("个人工作台 WORKSPACE");
  await expect(page.locator(".ant-table-row").first()).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `workspace-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});
