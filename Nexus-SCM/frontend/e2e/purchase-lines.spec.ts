import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P22");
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

test("采购订单页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/22");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("采购订单 PURCHASE-LINES");
  await expect(page.getByRole("button", { name: "查看采购行 PO-P36-DEMO-01 #1" })).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({
      path: path.join(screenshotDir, `purchase-lines-${width}.png`),
      fullPage: true,
    });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("采购订单：未交量、催交任务复用、回复证据与已撤销行边界", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/22");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("采购订单 PURCHASE-LINES");

  const row = page.getByRole("button", { name: "查看采购行 PO-P36-DEMO-01 #1" });
  await expect(row).toBeVisible();
  await expect(row).toContainText("部分到货");
  await row.focus();
  await row.press("Enter");
  const drawer = page.getByRole("dialog", { name: /采购行 PO-P36-DEMO-01 #1/ });
  await expect(drawer).toBeVisible();
  await expect(drawer).toContainText("数量（采购/已收/取消/未交）");
  await expect(drawer).toContainText("100 /");

  // 催交（首次创建）与重复点击复用任务
  await drawer.getByRole("button", { name: /^催\s*交$/ }).click();
  const expModal = page.getByRole("dialog", { name: "催交" });
  await expect(expModal).toBeVisible();
  await page.locator("#po-expedite-message").fill("请确认交期并回复");
  await expModal.getByRole("button", { name: "提交催交" }).click();
  await expect(expModal).toBeHidden();
  const taskTable = drawer.getByLabel("催交任务表");
  await expect(taskTable.locator("tbody tr.ant-table-row")).toHaveCount(1);
  await expect(taskTable).toContainText("催交任务");
  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();

  await row.focus();
  await row.press("Enter");
  await expect(drawer).toBeVisible();
  await drawer.getByRole("button", { name: /^催\s*交$/ }).click();
  await expect(expModal).toBeVisible();
  await expModal.getByRole("button", { name: "提交催交" }).click();
  await expect(expModal).toBeHidden();
  await expect(taskTable.locator("tbody tr.ant-table-row")).toHaveCount(1);

  // 登记供应商回复：保存证据并发起交期核验
  await drawer.getByRole("button", { name: "登记回复" }).click();
  const replyModal = page.getByRole("dialog", { name: "登记回复" });
  await expect(replyModal).toBeVisible();
  await page.locator("#po-reply-rev").fill(String(Date.now()).slice(-5));
  await page.locator("#po-reply-qty").fill("20");
  await page.locator("#po-reply-due").fill("2026-12-22T10:00:00+00:00");
  await page.locator("#po-reply-evidence").click();
  await page.keyboard.type("quality_fix");
  await page
    .locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option")
    .filter({ hasText: "quality_fix" })
    .first()
    .click();
  await replyModal.getByRole("button", { name: "提交回复" }).click();
  await expect(replyModal).toBeHidden();
  const replyTable = drawer.getByLabel("承诺回复历史表");
  await expect(replyTable).toContainText("待交期核验");
  await expect(replyTable).toContainText("v");
  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();

  // 已撤销行：不提供催交，历史回复保留入口
  const cancelledRow = page.getByRole("button", { name: "查看采购行 PO-P22-CANCELLED-01 #1" });
  await expect(cancelledRow).toBeVisible();
  await expect(cancelledRow).toContainText("已撤销");
  await cancelledRow.focus();
  await cancelledRow.press("Enter");
  const cancelledDrawer = page.getByRole("dialog", { name: /采购行 PO-P22-CANCELLED-01 #1/ });
  await expect(cancelledDrawer).toBeVisible();
  await expect(cancelledDrawer).toContainText("已撤销：不再发催交，历史回复保留");
  await expect(cancelledDrawer.getByRole("button", { name: /^催\s*交$/ })).toHaveCount(0);
  expect(errors).toEqual([]);
});
