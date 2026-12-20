import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P35");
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

test("运输详情页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "计划员");
  await page.goto("/p/35");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("运输详情 JOURNEYS");
  await expect(page.getByRole("button", { name: "查看运单旅程 SHP-P33-03 第1段" })).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `journeys-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("运输详情：时间线排序、ETA 修订来源、签收冻结与对账、联系承运人核验任务", async ({
  page,
}) => {
  const errors = collectConsoleErrors(page);
  await login(page, "计划员");
  await page.goto("/p/35");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("运输详情 JOURNEYS");

  // ETA 修订历史：原计划、前次预测、当前预测与来源
  const etaRow = page.getByRole("button", { name: "查看运单旅程 SHP-P33-04 第1段" });
  await expect(etaRow).toContainText("中远模拟");
  await etaRow.focus();
  await etaRow.press("Enter");
  const etaDrawer = page.getByRole("dialog", { name: /运单旅程 SHP-P33-04 第1段/ });
  await expect(etaDrawer).toBeVisible();
  await expect(etaDrawer).toContainText("ETA 已修订 2 次：保留原计划、前次预测与更新来源");
  await expect(etaDrawer.getByLabel("ETA 修订历史表")).toContainText("TMS-EST-001");
  await expect(etaDrawer.getByLabel("ETA 修订历史表")).toContainText("TMS-EST-002");
  await expect(etaDrawer.getByLabel("运输时间线表")).toContainText("WH-SUZHOU");
  await expect(etaDrawer.getByLabel("运输时间线表")).toContainText("SITE-HZ");
  await page.keyboard.press("Escape");
  await expect(etaDrawer).toBeHidden();

  // 已签收：预测冻结、到货对账任务与通知
  const signedRow = page.getByRole("button", { name: "查看运单旅程 SHP-P33-03 第1段" });
  await expect(signedRow).toContainText("已签收");
  await signedRow.focus();
  await signedRow.press("Enter");
  const signedDrawer = page.getByRole("dialog", { name: /运单旅程 SHP-P33-03 第1段/ });
  await expect(signedDrawer).toBeVisible();
  await expect(signedDrawer).toContainText("实际签收后已停止预测刷新并触发到货对账");
  await expect(signedDrawer.getByLabel("核验与对账任务表")).toContainText("到货对账");
  await expect(signedDrawer.getByLabel("核验与对账任务表")).toContainText("运单 SHP-P33-03 第1段");
  await expect(signedDrawer.getByLabel("通知记录表")).toContainText("arrival_reconciliation");
  await page.keyboard.press("Escape");
  await expect(signedDrawer).toBeHidden();

  // 联系承运人：创建带运单号的核验任务与通知记录
  await etaRow.focus();
  await etaRow.press("Enter");
  await expect(etaDrawer).toBeVisible();
  await etaDrawer.getByRole("button", { name: "联系承运人" }).click();
  const contactModal = page.getByRole("dialog", { name: "联系承运人" });
  await expect(contactModal).toBeVisible();
  await expect(contactModal).toContainText("不自动向外部承运人发送真实业务指令");
  const contactMessage = `E2E联系承运人核验-${Date.now()}`;
  await contactModal.getByLabel("核验内容").fill(contactMessage);
  await contactModal.getByRole("button", { name: "创建核验任务" }).click();
  await expect(contactModal).toBeHidden();
  await expect(etaDrawer.getByLabel("核验与对账任务表")).toContainText(contactMessage);
  await expect(etaDrawer.getByLabel("核验与对账任务表")).toContainText("运单 SHP-P33-04 第1段");
  await expect(etaDrawer.getByLabel("通知记录表")).toContainText("carrier_contact");
  await expect(etaDrawer.getByLabel("通知记录表")).toContainText("phone");
  await page.keyboard.press("Escape");
  await expect(etaDrawer).toBeHidden();

  // 按运单过滤
  await page.locator("#journey-shipment").click();
  await page.getByTitle("SHP-P33-03 · 跨越模拟", { exact: true }).last().click();
  await page.locator('form[role="search"] button[type="submit"]').click();
  await expect(page.getByRole("button", { name: "查看运单旅程 SHP-P33-03 第1段" })).toBeVisible();
  await expect(page.getByRole("button", { name: "查看运单旅程 SHP-P33-04 第1段" })).toHaveCount(0);
  expect(errors).toEqual([]);
});
