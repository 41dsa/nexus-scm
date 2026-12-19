import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P11");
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

test("事件中心页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "采购经理");
  await page.goto("/p/11");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("事件中心 RISKS");
  await expect(page.getByRole("button", { name: "查看风险事件 demo-risk-fingerprint" })).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `risks-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("事件中心：组合筛选、批量指派跳过已关闭条目、逐条原因与导出", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "采购经理");
  await page.goto("/p/11");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("事件中心 RISKS");

  // 负责人 + 状态组合筛选
  await page.locator("#risk-owner").click();
  await page.getByTitle("demo-buyer", { exact: true }).click();
  await page.locator("#risk-state").click();
  await page.getByTitle("待处理", { exact: true }).click();
  await page.locator('form[role="search"] button[type="submit"]').click();
  await expect(page.getByRole("button", { name: "查看风险事件 demo-risk-fingerprint" })).toBeVisible();
  await expect(page.getByRole("button", { name: "查看风险事件 demo-false-positive-closed" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "查看风险事件 demo-stock-shortage" })).toHaveCount(0);
  await page.getByRole("button", { name: "清除筛选" }).click();
  await expect(page.getByRole("button", { name: "查看风险事件 demo-false-positive-closed" })).toBeVisible();

  // 选中一条待处理 + 一条已关闭事件进行批量指派
  await page.getByLabel("选择事件 demo-risk-fingerprint").check();
  await page.getByLabel("选择事件 demo-false-positive-closed").check();
  await expect(page.getByLabel("批量选择提示")).toContainText("已选择 2 条事件");
  await page.getByRole("button", { name: /批量指派/ }).click();
  const assignModal = page.getByRole("dialog", { name: "批量指派", exact: true });
  await expect(assignModal).toBeVisible();
  await page.locator("#risk-assign-owner").click();
  await page.getByTitle("demo-planner", { exact: true }).last().click();
  await assignModal.getByLabel("指派原因").fill("E2E 批量指派：按职责分派");
  await assignModal.getByRole("button", { name: "确认指派" }).click();
  await expect(assignModal).toBeHidden();

  const resultModal = page.getByRole("dialog", { name: "批量指派结果", exact: true });
  await expect(resultModal).toBeVisible();
  await expect(resultModal).toContainText("部分成功");
  await expect(resultModal).toContainText("成功 1 条，跳过/拒绝 1 条");
  await expect(resultModal.getByLabel("批量指派跳过原因表")).toContainText("事件已关闭，跳过指派");
  await resultModal.getByRole("button", { name: /关\s*闭/ }).last().click();
  await expect(resultModal).toBeHidden();

  const openRow = page.getByRole("button", { name: "查看风险事件 demo-risk-fingerprint" });
  await expect(openRow).toContainText("处理中");
  await expect(openRow).toContainText("demo-planner");
  await expect(
    page.getByRole("button", { name: "查看风险事件 demo-false-positive-closed" }),
  ).toContainText("已关闭");

  // 导出查询结果：提交导出任务并显示任务入口
  await page.getByRole("button", { name: "导出查询结果" }).click();
  await expect(page.getByText(/导出任务已提交：/)).toBeVisible();
  await expect(page.getByRole("button", { name: "查看导出任务" })).toBeVisible();
  expect(errors).toEqual([]);
});
