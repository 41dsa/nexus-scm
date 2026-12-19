import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P27");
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

test("订单详情页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "计划员");
  await page.goto("/p/27");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("订单详情 ORDER-HISTORY");
  await expect(page.getByRole("button", { name: "查看订单行 SO-DEMO-ORD-04#1" })).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({
      path: path.join(screenshotDir, `order-history-${width}.png`),
      fullPage: true,
    });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("订单详情：部分签收 65/100 余 35 不齐套、生产依赖与里程碑、逾期取消保留承诺", async ({
  page,
}) => {
  const errors = collectConsoleErrors(page);
  await login(page, "计划员");
  await page.goto("/p/27");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("订单详情 ORDER-HISTORY");

  // 按订单号筛选
  await page.locator("#order-history-order").click();
  await page.keyboard.type("SO-DEMO-ORD-04");
  await page
    .locator(".ant-select-item-option")
    .filter({ hasText: "SO-DEMO-ORD-04" })
    .first()
    .click();
  await page.locator('form[role="search"] button[type="submit"]').click();
  const partialRow = page.getByRole("button", { name: "查看订单行 SO-DEMO-ORD-04#1" });
  await expect(partialRow).toBeVisible();
  await expect(partialRow).toContainText("部分签收");
  await expect(partialRow).toContainText("未齐套（余量计风险）");
  await expect(partialRow).toContainText("2 个");

  // 打开部分签收行：余量计入履约风险且不标记齐套，展示工单/物料/需求时间与分批签收
  await partialRow.focus();
  await partialRow.press("Enter");
  const partialDrawer = page.getByRole("dialog", { name: /订单行 SO-DEMO-ORD-04#1/ });
  await expect(partialDrawer).toBeVisible();
  await expect(partialDrawer).toContainText("部分签收仅减少未交量：余量仍计入履约风险，不标记齐套");
  await expect(partialDrawer).toContainText("未签收余量 35");
  await expect(partialDrawer).toContainText("部分签收");
  await expect(partialDrawer.getByLabel("订单里程碑表")).toContainText("部分签收");
  await expect(partialDrawer.getByLabel("订单里程碑表")).toContainText("不标记齐套");
  await expect(partialDrawer.getByLabel("生产依赖表")).toContainText("WO-DEMO-01");
  await expect(partialDrawer.getByLabel("生产依赖表")).toContainText("MCU-3201");
  await expect(partialDrawer.getByLabel("生产依赖表")).toContainText("SH-01");
  await expect(partialDrawer.getByLabel("分批签收表")).toContainText("POD-P27-SO04-1");
  await expect(partialDrawer.getByLabel("分批签收表")).toContainText("POD-P27-SO04-2");
  await expect(partialDrawer.getByLabel("分批签收表")).toContainText("65");
  await page.keyboard.press("Escape");
  await expect(partialDrawer).toBeHidden();

  // 逾期后取消行：原承诺交期与原数量保留
  const cancelledRow = page.getByRole("button", { name: "查看订单行 SO-DEMO-ORD-04#2" });
  await expect(cancelledRow).toContainText("已取消");
  await cancelledRow.focus();
  await cancelledRow.press("Enter");
  const cancelledDrawer = page.getByRole("dialog", { name: /订单行 SO-DEMO-ORD-04#2/ });
  await expect(cancelledDrawer).toBeVisible();
  await expect(cancelledDrawer).toContainText("取消保留原承诺与履约考核依据");
  await expect(cancelledDrawer).toContainText("已取消 50");
  await expect(cancelledDrawer).toContainText("原承诺交期");
  await expect(cancelledDrawer.getByLabel("订单里程碑表")).toContainText("取消（保留原承诺）");
  await expect(cancelledDrawer).toContainText("2026-12-15");
  expect(errors).toEqual([]);
});
