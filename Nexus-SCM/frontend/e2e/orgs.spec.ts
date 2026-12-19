import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P61");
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

test("组织架构：创建组织、迁移预览与执行、撤销组织", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/61");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("组织架构 ORGANIZATIONS");

  const code = `E2E-${Date.now()}`;
  await page.getByRole("button", { name: "新建组织" }).click();
  await page.locator("#create-legal").fill(`L-${Date.now()}`);
  await page.locator("#create-code").fill(code);
  await page.getByRole("button", { name: /确认创建/ }).click();
  await expect(page.getByText("组织已创建")).toBeVisible();

  // 筛选新建组织
  const filter = page.locator("#org-code-filter");
  await filter.fill(code);
  await filter.press("Enter");
  const row = page.getByRole("button", { name: `查看组织 ${code}` });
  await expect(row).toBeVisible();

  // 清除筛选后打开迁移预览（需要完整组织列表作为目标父级候选）
  await page.getByRole("button", { name: /清除筛选/ }).click();
  await expect(row).toBeVisible();
  await row.focus();
  await row.press("Enter");
  await expect(page.getByRole("dialog", { name: `组织 ${code}` })).toBeVisible();
  await page.getByRole("button", { name: "迁移预览" }).click();
  await page.locator("#move-parent").click();
  await page.getByTitle("SH-WH", { exact: true }).click();
  await page.getByRole("button", { name: "生成迁移预览" }).click();
  await expect(page.getByLabel("迁移预览结果")).toBeVisible();
  await expect(page.getByLabel("迁移预览结果")).toContainText("预览摘要：");
  await page.getByRole("button", { name: "确认迁移" }).click();
  await expect(page.getByText("组织迁移已受理")).toBeVisible();
  await expect(page.getByText(/最近迁移任务/)).toBeVisible();

  // 撤销空组织
  await expect(row).toBeVisible();
  await row.focus();
  await row.press("Enter");
  await page.getByRole("button", { name: "撤销组织" }).click();
  await expect(page.getByText("撤销前请完成成员与任务交接")).toBeVisible();
  await expect(page.getByRole("button", { name: /确认撤销/ })).toBeDisabled();
  await page.locator("#org-close-reason").fill("自动化验收撤销");
  await page.getByRole("button", { name: /确认撤销/ }).click();
  await expect(page.getByText("组织已撤销")).toBeVisible();
  expect(errors).toEqual([]);
});

test("无组织架构权限的账号深链被拒绝", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "采购经理");
  await page.goto("/p/61");
  await expect(page.getByText("无权访问").first()).toBeVisible();
  await expect(page.getByText(/无权执行动作 organizations\.read/)).toBeVisible();
  expect(errors.filter((text) => !text.includes("status of 403"))).toEqual([]);
});

test("组织架构页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/61");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("组织架构 ORGANIZATIONS");
  await expect(page.locator(".ant-table-row").first()).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `orgs-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});
