import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P21");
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

test("多级供应链：共享上游标记、二级展开、未知上游提示与补录依据弹窗", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "采购经理");
  await page.goto("/p/21");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("多级供应链 TIERS");
  await expect(page.getByText("共享上游").first()).toBeVisible();

  // 选择下游供应商并展开二级
  await page.locator("#tier-supplier-filter").click();
  await page.locator(".ant-select-item-option").filter({ hasText: "模拟电子元件供应商" }).click();
  await page.getByRole("button", { name: /查\s*询/ }).click();
  await expect(page.getByText("二级芯片供应商").first()).toBeVisible();
  await expect(page.getByText("三级材料供应商").first()).toBeVisible();
  await expect(page.getByText("未知上游（资料不足）")).toBeVisible();

  // 打开未知上游行查看资料不足提示
  const unknownRow = page.locator(".ant-table-row").filter({ hasText: "未知上游（资料不足）" }).first();
  await unknownRow.focus();
  await unknownRow.press("Enter");
  await expect(page.getByText(/不得推断为无依赖/)).toBeVisible();
  await page.keyboard.press("Escape");

  // 打开共享上游关系并测试补录依据弹窗
  const sharedRow = page.locator(".ant-table-row").filter({ hasText: "共享上游" }).first();
  await sharedRow.focus();
  await sharedRow.press("Enter");
  await expect(page.getByText("是（潜在集中风险）")).toBeVisible();
  await page.getByRole("button", { name: "补录依据" }).click();
  await expect(page.getByText("补录后标为待核实")).toBeVisible();
  await expect(page.getByRole("button", { name: /提交依据/ })).toBeDisabled();
  await page.locator("#tier-evidence-id").fill("00000000-0000-0000-0000-000000000099");
  await expect(page.getByRole("button", { name: /提交依据/ })).toBeEnabled();
  await page.keyboard.press("Escape");
  await expect(page.getByText("补录后标为待核实")).toHaveCount(0);
  expect(errors).toEqual([]);
});

test("多级供应链页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "采购经理");
  await page.goto("/p/21");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("多级供应链 TIERS");
  await expect(page.locator(".ant-table-row").first()).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `tiers-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});
