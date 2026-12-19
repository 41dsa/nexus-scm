import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P03");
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

test("待办中心：任务列表、筛选、详情抽屉、转派与办结弹窗校验", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "采购经理");
  await page.goto("/p/3");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("待办任务 TASKS");

  // 按状态与负责人筛选
  await page.locator("#task-state-filter").click();
  await page.getByTitle("待认领").click();
  await page.locator("#task-owner-filter").fill("00000000-0000-0000-0000-000000000021");
  await page.getByRole("button", { name: /查\s*询/ }).click();
  const row = page.getByRole("button", { name: /^查看任务/ }).first();
  await expect(row).toBeVisible();

  // 键盘打开详情
  await row.focus();
  await row.press("Enter");
  await expect(page.getByText("办结凭证")).toBeVisible();

  // 转派弹窗：缺字段时按钮禁用，填写后可提交（仅打开后 Esc 关闭）
  await page.getByRole("button", { name: /转\s*派/ }).click();
  await expect(page.getByText("转派后接收人获得任务，原截止时间保持不变")).toBeVisible();
  await expect(page.getByRole("button", { name: /确认转派/ })).toBeDisabled();
  await page.locator("#task-transfer-owner").fill("00000000-0000-0000-0000-000000000022");
  await page.locator("#task-transfer-reason").fill("自动化验收转派");
  await expect(page.getByRole("button", { name: /确认转派/ })).toBeEnabled();
  await page.keyboard.press("Escape");
  await expect(page.getByText("转派后接收人获得任务，原截止时间保持不变")).toHaveCount(0);

  // 办结弹窗：提示必须附扫描凭证
  await page.getByRole("button", { name: /办\s*结/ }).click();
  await expect(page.getByText("办结必须附已通过扫描的凭证")).toBeVisible();
  await expect(page.getByRole("button", { name: /提交办结/ })).toBeDisabled();
  await page.locator("#task-conclusion").fill("自动化验收结论");
  await page.locator("#task-proof-id").fill("00000000-0000-0000-0000-000000000099");
  await expect(page.getByRole("button", { name: /提交办结/ })).toBeEnabled();
  await page.keyboard.press("Escape");
  await expect(page.getByText("办结必须附已通过扫描的凭证")).toHaveCount(0);
  expect(errors).toEqual([]);
});

test("待办中心三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "采购经理");
  await page.goto("/p/3");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("待办任务 TASKS");
  await expect(page.locator(".ant-table-row").first()).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `tasks-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});
