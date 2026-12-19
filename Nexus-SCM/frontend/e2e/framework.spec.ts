import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/F05");
mkdirSync(screenshotDir, { recursive: true });

async function loginAsDirector(page: Page): Promise<void> {
  await page.goto("/");
  await page.evaluate(() => window.localStorage.clear());
  await page.reload();
  await page.getByRole("button", { name: "以供应链总监身份登录" }).click();
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("个人工作台 WORKSPACE");
}

function collectConsoleErrors(page: Page): string[] {
  const errors: string[] = [];
  page.on("console", (msg) => {
    if (msg.type() === "error") errors.push(msg.text());
  });
  page.on("pageerror", (err) => errors.push(err.message));
  return errors;
}

test("登录后进入 AppShell：导航、组织、数据时点与待办可见", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await loginAsDirector(page);
  await expect(page.getByRole("navigation", { name: "主导航" })).toBeVisible();
  await expect(page.getByText("NEXUS")).toBeVisible();
  await expect(page.getByLabel("切换组织")).toBeVisible();
  await expect(page.getByText("数据时点：待核验")).toBeVisible();
  await expect(page.getByRole("button", { name: "待办 0" })).toBeVisible();
  await page.screenshot({ path: path.join(screenshotDir, "shell-1280.png"), fullPage: true });
  expect(errors).toEqual([]);
});

test("共享组件自检页：筛选、列表、抽屉与自批禁用", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await loginAsDirector(page);
  await page.goto("/framework-check");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("调拨样例 F05-DEMO");

  // 指标：未知量与真实零分开展示
  await expect(page.getByLabel("未知金额（无金额权）")).toContainText("待核验");
  await expect(page.getByLabel("真实零值")).toContainText("0 件");

  // 筛选（Enter 提交）与清除
  const filter = page.getByLabel("物料或单号");
  await filter.fill("MCU");
  await filter.press("Enter");
  await expect(page.getByRole("button", { name: "查看调拨单 M-700" })).toBeVisible();
  await expect(page.getByRole("button", { name: "查看调拨单 M-702" })).toHaveCount(0);
  await page.getByRole("button", { name: "清除筛选" }).click();
  await expect(page.getByRole("button", { name: "查看调拨单 M-702" })).toBeVisible();

  // 键盘：聚焦行 → Enter 打开抽屉 → 自批禁用 → Escape 关闭 → 焦点回到行
  const row = page.getByRole("button", { name: "查看调拨单 M-700" });
  await row.focus();
  await row.press("Enter");
  await expect(page.getByText("申请人不得自批", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: /批\s*准/ })).toBeDisabled();
  await expect(page.getByRole("button", { name: /驳\s*回/ })).toBeDisabled();
  await expect(page.getByText("调拨单 M-700")).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByText("申请人不得自批", { exact: true })).toHaveCount(0);
  await expect(row).toBeFocused();

  // 按钮触发 → Escape 关闭 → 焦点回到触发按钮
  const trigger = page.getByRole("button", { name: "查看样例详情" });
  await trigger.focus();
  await trigger.press("Enter");
  await expect(page.getByText("申请人不得自批", { exact: true })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByText("申请人不得自批", { exact: true })).toHaveCount(0);
  await expect(trigger).toBeFocused();

  expect(errors).toEqual([]);
});

test("切换组织后权限与菜单按新组织重算", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await loginAsDirector(page);
  const nav = page.getByRole("navigation", { name: "主导航" });
  await expect(nav.getByText("系统管理")).toBeVisible();

  await page.getByLabel("切换组织").click();
  await page.getByTitle("华北工厂").click();
  await expect(page.getByText("数据时点：待核验")).toBeVisible();
  const navAfter = page.getByRole("navigation", { name: "主导航" });
  // 华北工厂只授予基础查看权限，系统管理模块不应再出现。
  await expect(navAfter.getByText("智能工作台")).toBeVisible();
  await expect(navAfter.getByText("系统管理")).toHaveCount(0);

  await page.getByLabel("切换组织").click();
  await page.getByTitle("华东工厂").click();
  await expect(page.getByRole("navigation", { name: "主导航" }).getByText("系统管理")).toBeVisible();
  expect(errors).toEqual([]);
});

test("三种宽度无页面级横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await loginAsDirector(page);
  await page.goto("/framework-check");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("调拨样例 F05-DEMO");

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width} 存在页面级横向溢出`).toBeLessThanOrEqual(
      overflow.innerWidth,
    );
    await page.screenshot({
      path: path.join(screenshotDir, `framework-${width}.png`),
      fullPage: true,
    });
  }

  // 390 宽：侧栏进入抽屉，行卡片化，操作可用
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.getByRole("button", { name: "打开导航菜单" })).toBeVisible();
  await expect(page.locator(".ns-mobile-card")).toHaveCount(6);
  const toggle = page.getByRole("button", { name: "打开导航菜单" });
  await toggle.press("Enter");
  await expect(page.getByRole("dialog", { name: "Nexus SCM 导航" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog", { name: "Nexus SCM 导航" })).toHaveCount(0);
  expect(errors).toEqual([]);
});
