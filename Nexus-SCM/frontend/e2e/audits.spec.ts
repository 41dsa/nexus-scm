import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P63");
mkdirSync(screenshotDir, { recursive: true });

async function login(page: Page, accountLabel: string): Promise<void> {
  await page.goto("/");
  await page.evaluate(() => window.localStorage.clear());
  await page.reload();
  await page.getByRole("button", { name: `以${accountLabel}身份登录` }).click();
}

function collectConsoleErrors(page: Page): string[] {
  const errors: string[] = [];
  page.on("console", (msg) => {
    if (msg.type() === "error") errors.push(msg.text());
  });
  page.on("pageerror", (err) => errors.push(err.message));
  return errors;
}

test("审计日志：导出生成新审计事件、关联号查询与详情抽屉", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/63");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("审计日志 AUDIT");

  // 导出审计并填写原因
  await page.getByRole("button", { name: /导出审计/ }).click();
  await expect(page.getByText("导出按当前筛选条件执行")).toBeVisible();
  await expect(page.getByRole("button", { name: /确认导出/ })).toBeDisabled();
  await page.getByLabel("导出原因").fill("自动化验收导出");
  await page.getByRole("button", { name: /确认导出/ }).click();

  // 导出任务入口可见
  await expect(page.getByText(/最近导出任务/)).toBeVisible();
  const viewJob = page.getByRole("button", { name: "查看任务" });
  await expect(viewJob).toBeVisible();

  // 列表刷新出现导出审计事件
  await expect(page.getByRole("button", { name: /查看审计记录 audits\.export/ }).first()).toBeVisible();

  // 按关联号筛选
  const row = page.getByRole("button", { name: /查看审计记录 audits\.export/ }).first();
  await row.focus();
  await row.press("Enter");
  await expect(page.getByText("内容摘要")).toBeVisible();
  await expect(page.locator(".ant-drawer").getByText("自动化验收导出")).toBeVisible();
  await page.getByRole("button", { name: "按关联号查看全链路" }).click();
  await expect(page.getByRole("button", { name: /查看审计记录 audits\.export/ }).first()).toBeVisible();
  await expect(page.locator(".ant-drawer-open")).toHaveCount(0);

  // 进入导出任务页查看结果
  await page.getByRole("button", { name: "查看任务" }).click();
  await expect(page.getByRole("heading", { level: 1 })).toContainText("后台任务");
  await expect(page.getByText("已完成").first()).toBeVisible();
  await expect(page.getByRole("button", { name: /下载文件/ })).toBeVisible();
  expect(errors).toEqual([]);
});

test("无审计权限的账号深链被拒绝", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "采购经理");
  await page.goto("/p/63");
  await expect(page.getByText("无权访问").first()).toBeVisible();
  await expect(page.getByText(/无权执行动作 audits\.read/)).toBeVisible();
  expect(errors.filter((text) => !text.includes("status of 403"))).toEqual([]);
});

test("审计日志页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/63");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("审计日志 AUDIT");
  await expect(page.locator(".ant-table-row").first()).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `audits-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});
