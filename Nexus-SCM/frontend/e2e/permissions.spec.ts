import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P60");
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

test("角色权限：预览新增/撤销范围、授权、撤权立即生效", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/60");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("角色权限 PERMISSIONS");

  const roleCode = `e2e_role_${Date.now()}`;
  await page.getByRole("button", { name: /^授\s*权$/ }).click();
  await page.locator("#grant-person").fill("00000000-0000-0000-0000-000000000021");
  await page.locator("#grant-role").fill(roleCode);
  await page.locator("#grant-actions").fill("orders.approve, approvals.submit, approvals.vote");
  await page.locator("#grant-fields").fill("quantity, secret_note");

  // 预览：列出新增/撤销动作与字段，并提示兼岗风险
  await page.getByRole("button", { name: "预览权限调整" }).click();
  await expect(page.getByLabel("权限预览结果")).toBeVisible();
  await expect(page.getByLabel("权限预览结果")).toContainText("新增动作：");
  await expect(page.getByLabel("权限预览结果")).toContainText("approvals.vote");
  await expect(page.getByLabel("权限预览结果")).toContainText("撤销字段：");
  await expect(page.getByText(/系统仍按自然人阻止审批本人请求/)).toBeVisible();

  // 确认授权
  await page.getByRole("button", { name: /确认授权/ }).click();
  await expect(page.getByText(/最近授权记录/)).toBeVisible();
  await expect(page.getByText("授权已生效")).toBeVisible();

  // 按岗位编码筛选并键盘打开详情
  const filter = page.locator("#perm-role-filter");
  await filter.fill(roleCode);
  await filter.press("Enter");
  const row = page.getByRole("button", { name: `查看授权 ${roleCode}` });
  await expect(row).toBeVisible();
  await row.focus();
  await row.press("Enter");
  await expect(page.getByRole("dialog", { name: `授权 ${roleCode}` })).toBeVisible();
  await expect(page.getByText(roleCode).last()).toBeVisible();

  // 撤销授权
  await page.getByRole("button", { name: "撤销授权" }).click();
  await expect(page.getByText("撤权后立即生效")).toBeVisible();
  await expect(page.getByRole("button", { name: /确认撤销/ })).toBeDisabled();
  await page.locator("#revoke-reason").fill("自动化验收撤权");
  await page.getByRole("button", { name: /确认撤销/ }).click();
  await expect(page.getByText("授权已撤销")).toBeVisible();
  await expect(page.getByText("已撤销").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("无角色权限查看权限的账号深链被拒绝", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "采购经理");
  await page.goto("/p/60");
  await expect(page.getByText("无权访问").first()).toBeVisible();
  await expect(page.getByText(/无权执行动作 permissions\.read/)).toBeVisible();
  expect(errors.filter((text) => !text.includes("status of 403"))).toEqual([]);
});

test("角色权限页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/60");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("角色权限 PERMISSIONS");
  await expect(page.locator(".ant-table-row").first()).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `permissions-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});
