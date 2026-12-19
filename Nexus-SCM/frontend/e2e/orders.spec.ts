import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P24");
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

test("订单履约：订单头去重、风险敞口、部分取消、报告币种与缺汇率保留原币", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/24");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("订单履约 ORDERS");

  // 客户订单组：2 个订单头 3 行，不按行累加订单笔数
  await page.locator("#order-customer").fill("华东重点客户");
  await page.getByRole("button", { name: /查\s*询/ }).click();
  await expect(page.getByLabel("订单履约汇总")).toContainText("6320 CNY");
  await expect(page.getByLabel("订单履约汇总")).toContainText("2");
  await expect(page.getByLabel("订单履约汇总")).toContainText("3");
  const groupTable = page.getByRole("table", { name: "客户订单组汇总表" });
  await expect(groupTable).toContainText("华东重点客户");
  await expect(groupTable).toContainText("2000 CNY · 600 USD");
  await expect(page.getByLabel("原币敞口按币种列示")).toContainText("USD 600");
  await expect(page.getByLabel("原币敞口按币种列示")).toContainText("CNY 2000");

  // 行详情：多路径同一风险不重复计量，敞口按未交封顶，部分取消不进入风险敞口
  const line1 = page.getByRole("button", { name: "查看订单行 SO-DEMO-ORD-01 第1行" });
  await expect(line1).toBeVisible();
  await line1.focus();
  await line1.press("Enter");
  const drawer = page.getByRole("dialog", { name: /订单行 SO-DEMO-ORD-01 第1行/ });
  await expect(drawer).toBeVisible();
  await expect(drawer).toContainText("SO-DEMO-ORD-01");
  await expect(drawer).toContainText("100 / 50 / 30 / 20");
  await expect(drawer).toContainText("风险数量 / 等级");
  await expect(drawer).toContainText("30 · 高危");
  await expect(drawer).toContainText("600 USD");
  await expect(drawer).toContainText("4320 CNY");
  await expect(drawer).toContainText("风险敞口计算说明");
  await expect(drawer).toContainText("不按 1:1");
  await expect(drawer.getByLabel("风险影响明细表")).toContainText("PATH-A");
  await expect(drawer.getByLabel("风险影响明细表")).toContainText("PATH-B");
  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();

  // 切换报告币种 USD：CNY 行按 USD 汇率折算，合计 880 USD
  await page.locator("#order-report-currency").click();
  await page.getByTitle("USD", { exact: true }).click();
  await page.getByRole("button", { name: /查\s*询/ }).click();
  await expect(page.getByLabel("订单履约汇总")).toContainText("880 USD");
  await expect(page.getByRole("button", { name: "查看订单行 SO-DEMO-ORD-01 第2行" })).toContainText(
    "280 USD",
  );

  // 指定历史汇率日 2026-12-19：使用当日 7.1，而不是 12-20 的 7.2
  await page.locator("#order-report-currency").click();
  await page.getByTitle("CNY", { exact: true }).click();
  await page.locator("#order-rate-day").fill("2026-12-19");
  await page.getByRole("button", { name: /查\s*询/ }).click();
  await expect(page.getByLabel("订单履约汇总")).toContainText("6260 CNY");

  // 缺汇率客户：EUR 无当日授权汇率，保留原币、无法合计、不按 1:1
  await page.locator("#order-rate-day").fill("");
  await page.locator("#order-customer").fill("华南渠道客户");
  await page.getByRole("button", { name: /查\s*询/ }).click();
  await expect(page.getByText("无法给出报告币种合计", { exact: false })).toBeVisible();
  await expect(page.getByLabel("订单履约汇总")).toContainText("无法合计");
  await expect(page.getByLabel("订单履约汇总")).not.toContainText("500 CNY");
  const eurRow = page.getByRole("button", { name: "查看订单行 SO-DEMO-ORD-02 第1行" });
  await expect(eurRow).toBeVisible();
  await expect(eurRow).toContainText("缺当日汇率");
  await expect(eurRow).toContainText("500 EUR");
  await expect(eurRow).toContainText("无法折算，保留原币");
  await eurRow.focus();
  await eurRow.press("Enter");
  const eurDrawer = page.getByRole("dialog", { name: /订单行 SO-DEMO-ORD-02 第1行/ });
  await expect(eurDrawer).toBeVisible();
  await expect(eurDrawer).toContainText("缺少当日授权汇率，保留原币");
  await expect(eurDrawer).toContainText("不按 1:1 折算");
  await expect(eurDrawer).toContainText("无法折算（保留原币，不按 1:1 处理）");
  await page.keyboard.press("Escape");
  expect(errors).toEqual([]);
});

test("订单履约页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/24");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("订单履约 ORDERS");
  await page.locator("#order-customer").fill("华东重点客户");
  await page.getByRole("button", { name: /查\s*询/ }).click();
  await expect(page.getByRole("button", { name: "查看订单行 SO-DEMO-ORD-01 第1行" })).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `orders-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});
