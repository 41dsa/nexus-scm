import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P08");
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

test("指标分析：OTIF 口径、偏差、跨期对比与分母明细", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/8");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("指标分析 INDICATORS");
  await expect(page.getByRole("region", { name: "月度 OTIF 趋势" })).toBeVisible();

  // 切换到有数据的 2026-11 业务期
  await page.locator("#indicator-period").fill("2026-11");
  await page.getByRole("button", { name: /查\s*询/ }).click();
  const row = page.getByRole("button", { name: /查看指标 OTIF/ });
  await expect(row).toBeVisible();
  await expect(row).toContainText("50.00%");
  await expect(row).toContainText("-46.00 个百分点");
  await expect(page.getByLabel("指标分析汇总")).toContainText("50.00%");
  await expect(page.getByLabel("指标分析汇总")).toContainText("96.00%");
  await expect(page.getByLabel("指标分析汇总")).toContainText("-46.00 个百分点");
  await expect(page.getByLabel("指标分析汇总")).toContainText("2 / 4 单");

  // 趋势图包含 2026-07 至 2026-11，且文本标注数值
  const trend = page.getByRole("region", { name: "月度 OTIF 趋势" });
  await expect(trend).toContainText("2026-07");
  await expect(trend).toContainText("100.00%");
  await expect(trend).toContainText("2026-11");
  await expect(trend).toContainText("50.00%");

  // 打开分母明细，验证到期未签收订单在明细中
  await row.focus();
  await row.press("Enter");
  const dialog = page.getByRole("dialog", { name: "指标详情 OTIF 按期足量交付率" });
  await expect(dialog).toBeVisible();
  await expect(dialog).toContainText("计算口径与依据");
  await expect(dialog).toContainText("签收来源");
  await expect(dialog).toContainText("排除条件与边界");
  await expect(dialog).toContainText("取消或改期不得直接移出分母");
  await expect(dialog).toContainText("分母明细（含到期未签收订单）");
  await expect(dialog).toContainText("SO-DEMO-2026-11-03");
  await expect(dialog).toContainText("部分签收");
  await expect(dialog).toContainText("SO-DEMO-2026-11-04");
  await expect(dialog).toContainText("未签收");
  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();

  // 选择对比基期 2026-10，查看跨期可比与百分点差
  await page.locator("#indicator-compare").click();
  await page.getByTitle("2026-10（66.67%）", { exact: true }).click();
  await expect(page.getByRole("listitem", { name: /2026-11 OTIF 50\.00%/ })).toBeVisible();
  await row.focus();
  await row.press("Enter");
  const compareDialog = page.getByRole("dialog", { name: "指标详情 OTIF 按期足量交付率" });
  await expect(compareDialog).toBeVisible();
  await expect(compareDialog).toContainText("跨期对比");
  await expect(compareDialog).toContainText("同口径可比");
  await expect(compareDialog).toContainText("2026-10-01");
  await expect(compareDialog).toContainText("-16.67 个百分点");
  await page.keyboard.press("Escape");
  await expect(compareDialog).toBeHidden();

  // 无到期订单的业务期显示不适用，不得报满分
  await page.locator("#indicator-period").fill("2025-01");
  await page.getByRole("button", { name: /查\s*询/ }).click();
  await expect(page.getByText("OTIF 不适用", { exact: true })).toBeVisible();
  await expect(page.getByLabel("指标分析汇总")).toContainText("不适用");
  await expect(page.getByLabel("指标分析汇总")).not.toContainText("100.00%");
  await expect(page.getByRole("button", { name: /查看指标 OTIF/ })).toContainText("不适用");
  expect(errors).toEqual([]);
});

test("指标分析页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/8");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("指标分析 INDICATORS");
  await page.locator("#indicator-period").fill("2026-11");
  await page.getByRole("button", { name: /查\s*询/ }).click();
  await expect(page.getByRole("button", { name: /查看指标 OTIF/ })).toBeVisible();
  await expect(page.getByRole("region", { name: "月度 OTIF 趋势" })).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `indicators-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});
