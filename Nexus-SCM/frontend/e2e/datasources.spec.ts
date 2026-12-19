import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P54");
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

test("数据源：拒绝明文凭据、登记连接器、验证连接与停用", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/54");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("数据源 CONNECTORS");

  const scope = `e2e-ok-${Date.now()}`;
  await page.getByRole("button", { name: "登记连接器" }).click();
  await page.locator("#conn-scope").fill(scope);
  await page.locator("#conn-secret").fill("sk-live-plaintext");
  await page.getByRole("button", { name: "保存连接器" }).click();
  await expect(page.getByText(/只接受企业密钥服务引用/)).toBeVisible();

  await page.locator("#conn-secret").fill("vault://scm/e2e-key");
  await page.getByRole("button", { name: "保存连接器" }).click();
  await expect(page.getByText("连接器已登记")).toBeVisible();

  const row = page.getByRole("button", { name: `查看连接器 ERP ${scope}` });
  await expect(row).toBeVisible();
  await row.focus();
  await row.press("Enter");
  await expect(page.getByRole("dialog", { name: `连接器 ERP/${scope}` })).toBeVisible();
  await expect(page.getByText(/已隐藏（仅保存密钥服务引用，不回显原文）/)).toBeVisible();

  // 测试连接成功
  await page.getByRole("button", { name: "测试连接" }).click();
  await page.locator("#conn-test-reason").fill("自动化验收连通性验证");
  await page.getByRole("button", { name: "开始验证" }).click();
  await expect(page.locator(".ns-body .ant-alert-title").filter({ hasText: "连接验证通过" })).toBeVisible();
  await expect(page.getByText(new RegExp(`可访问对象：.*；授权范围：ERP/${scope}`))).toBeVisible();
  await expect(page.getByText(/最近验证任务/)).toBeVisible();

  // 停用连接器
  await row.focus();
  await row.press("Enter");
  await page.getByRole("button", { name: /^停\s*用$/ }).click();
  await expect(page.getByText("停用后禁止启动新同步")).toBeVisible();
  await expect(page.getByRole("button", { name: /确认停用/ })).toBeDisabled();
  await page.locator("#conn-switch-reason").fill("自动化验收停用");
  await page.getByRole("button", { name: /确认停用/ }).click();
  await expect(page.getByText("连接器已停用，保留历史快照")).toBeVisible();
  // 明文凭据提交预期返回 422，浏览器会记录一条资源加载失败。
  expect(errors.filter((text) => !text.includes("status of 422"))).toEqual([]);
});

test("数据源页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/54");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("数据源 CONNECTORS");
  await expect(page.locator(".ant-table-row").first()).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `datasources-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});
