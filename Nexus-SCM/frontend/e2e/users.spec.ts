import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P59");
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

test("管理员查看用户列表：筛选、行键盘打开抽屉、停用影响提示", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/59");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("人员名册 USERS");
  await expect(page.getByRole("button", { name: "查看用户 demo-admin" })).toBeVisible();

  // 筛选身份标识
  const filter = page.getByLabel("身份标识");
  await filter.fill("demo-buyer");
  await filter.press("Enter");
  await expect(page.getByRole("button", { name: "查看用户 demo-buyer" })).toBeVisible();
  await expect(page.getByRole("button", { name: "查看用户 demo-admin" })).toHaveCount(0);

  // 键盘打开详情抽屉
  const row = page.getByRole("button", { name: "查看用户 demo-buyer" });
  await row.focus();
  await row.press("Enter");
  await expect(page.getByRole("dialog", { name: "用户 demo-buyer" })).toBeVisible();
  await expect(page.getByText("内容摘要")).toBeVisible();

  // 停用危险操作展示影响范围
  await page.getByRole("button", { name: /停\s*用/ }).click();
  await expect(page.getByText("停用后影响")).toBeVisible();
  await expect(page.getByText(/旧文件下载链接将被拒绝/)).toBeVisible();
  await expect(page.getByRole("button", { name: /确认停用/ })).toBeDisabled();
  await page.getByLabel("停用原因").fill("测试原因");
  await expect(page.getByRole("button", { name: /确认停用/ })).toBeEnabled();
  await page.keyboard.press("Escape");
  await expect(page.getByText("停用后影响")).toHaveCount(0);
  expect(errors).toEqual([]);
});

test("无用户管理权限的账号看不到菜单且深链被接口拒绝", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "采购经理");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("个人工作台 WORKSPACE");
  await expect(page.getByRole("navigation", { name: "主导航" }).getByText("系统管理")).toHaveCount(0);

  await page.goto("/p/59");
  await expect(page.getByText("无权访问").first()).toBeVisible();
  await expect(page.getByText(/无权执行动作 users.read/)).toBeVisible();
  // 越权请求会返回 403，浏览器会记录一条资源加载失败；这属于预期拒绝，不是前端运行错误。
  expect(errors.filter((text) => !text.includes("status of 403"))).toEqual([]);
});

test("用户管理页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/59");
  await expect(page.getByRole("button", { name: "查看用户 demo-admin" })).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `users-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});
