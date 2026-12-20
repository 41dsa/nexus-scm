import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P13");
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

test("外部情报页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/13");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("外部情报 INTELLIGENCE");
  await expect(page.getByRole("button", { name: "查看情报 同名演示供应商" })).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({
      path: path.join(screenshotDir, `intelligence-${width}.png`),
      fullPage: true,
    });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("外部情报：同名候选人工消歧核实、反查事件、登记与排除", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/13");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("外部情报 INTELLIGENCE");

  const row = page.getByRole("button", { name: "查看情报 同名演示供应商" });
  await expect(row).toBeVisible();
  await row.focus();
  await row.press("Enter");
  const drawer = page.getByRole("dialog", { name: /情报 同名演示供应商/ });
  await expect(drawer).toBeVisible();
  await expect(drawer).toContainText("存在同名/多候选主体，不得自动归属");
  const matchTable = drawer.getByLabel("匹配主体表");
  await expect(matchTable.locator("tbody tr.ant-table-row")).toHaveCount(2);
  await expect(matchTable).toContainText("同名演示供应商");
  const relationTable = drawer.getByLabel("有效供货关系表");
  await expect(relationTable).toContainText("WH-SUZHOU");

  // 人工选择唯一主体核实转事件
  await drawer.getByRole("button", { name: "核实转事件" }).click();
  const confirmModal = page.getByRole("dialog", { name: "核实转事件" });
  await expect(confirmModal).toBeVisible();
  await page.locator("#intel-confirm-subject").click();
  await page
    .locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option")
    .first()
    .click();
  await page.waitForTimeout(350);
  await page.locator("#intel-confirm-evidence").click();
  await page
    .locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option")
    .filter({ hasText: "quality_fix" })
    .first()
    .click();
  await confirmModal.getByRole("button", { name: "确认核实" }).click();
  await expect(confirmModal).toBeHidden();
  await expect(drawer).toContainText("已核实并转为风险事件");
  await expect(drawer).toContainText("风险事件");
  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();
  await expect(row).toContainText("已核实转事件");

  // 登记新情报：受灾地点命中节点并列出有效供货关系
  await page.getByRole("button", { name: "登记情报" }).click();
  const ingestModal = page.getByRole("dialog", { name: "登记情报" });
  await expect(ingestModal).toBeVisible();
  await page.locator("#intel-ingest-origin").fill("demo-news");
  await page.locator("#intel-ingest-key").fill(`e2e-intel-${Date.now()}`);
  const newSubject = `WH-SUZHOU 港口暴雨-${Date.now()}`;
  await page.locator("#intel-ingest-subject").fill(newSubject);
  await page.locator("#intel-ingest-observed").fill("2026-12-19T10:00:00+00:00");
  await page.locator("#intel-ingest-evidence").click();
  await page
    .locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option")
    .filter({ hasText: "quality_fix" })
    .first()
    .click();
  await ingestModal.getByRole("button", { name: "提交登记" }).click();
  await expect(ingestModal).toBeHidden();
  const newRow = page.getByRole("button", { name: `查看情报 ${newSubject}` });
  await expect(newRow).toBeVisible();
  await expect(newRow).toContainText("待核实");
  await newRow.focus();
  await newRow.press("Enter");
  const newDrawer = page.getByRole("dialog", { name: new RegExp(`情报 ${newSubject}`) });
  await expect(newDrawer).toBeVisible();
  await expect(newDrawer.getByLabel("匹配主体表")).toContainText("WH-SUZHOU");
  await expect(newDrawer.getByLabel("有效供货关系表")).toContainText("同名演示供应商");

  // 排除：保留依据且不冻结供应商
  await newDrawer.getByRole("button", { name: /^排\s*除$/ }).click();
  const dismissModal = page.getByRole("dialog", { name: "排除情报" });
  await expect(dismissModal).toBeVisible();
  await page.locator("#intel-dismiss-reason").fill("演练排除，不冻结采购");
  await dismissModal.getByRole("button", { name: "确认排除" }).click();
  await expect(dismissModal).toBeHidden();
  await expect(newDrawer).toContainText("已排除：保留否决依据，未冻结采购");
  await page.keyboard.press("Escape");
  await expect(newRow).toContainText("已排除");
  expect(errors).toEqual([]);
});
