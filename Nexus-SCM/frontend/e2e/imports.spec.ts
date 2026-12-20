import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P55");
mkdirSync(screenshotDir, { recursive: true });
const rejectedBatchId = "00000000-0000-0000-0000-0000000000d7";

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

test("数据接入页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/55");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("数据接入 IMPORTS");
  await expect(
    page.getByRole("button", { name: `查看导入批次 ${rejectedBatchId}`, exact: true }),
  ).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `imports-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("数据接入：拒绝批次零写入、模板映射、预检差异与提交复核", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/55");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("数据接入 IMPORTS");

  // 已拒绝演示批次：逐行显示重复/未知单位拒绝，整批不得过账
  const rejectedRow = page.getByRole("button", {
    name: `查看导入批次 ${rejectedBatchId}`,
    exact: true,
  });
  await rejectedRow.focus();
  await rejectedRow.press("Enter");
  const rejectedDrawer = page.getByRole("dialog", { name: /导入批次 / });
  await expect(rejectedDrawer).toContainText("整批拒绝");
  await expect(rejectedDrawer.getByLabel("字段映射表")).toContainText("物料编码");
  await expect(rejectedDrawer.getByLabel("字段映射表")).toContainText("material_code");
  await expect(rejectedDrawer.getByLabel("导入差异表")).toContainText("文件内重复业务键");
  await expect(rejectedDrawer.getByLabel("导入差异表")).toContainText("未知单位");
  await expect(rejectedDrawer.getByLabel("导入差异表")).toContainText("拒绝");
  await expect(rejectedDrawer.getByLabel("隔离问题表")).toContainText("重复");
  await expect(rejectedDrawer.getByLabel("隔离问题表")).toContainText("未知单位");
  await expect(rejectedDrawer.getByRole("button", { name: "确认提交导入" })).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(rejectedDrawer).toBeHidden();

  // 预检合法文件：展示字段映射与新增/更新差异，再提交复核目标修订号
  await page.getByRole("button", { name: "预检导入" }).click();
  const previewModal = page.getByRole("dialog", { name: "预检导入" });
  await expect(previewModal).toBeVisible();
  await expect(previewModal).toContainText("相同文件摘要返回原批次");
  await page.locator("#import-file").click();
  await page
    .locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option")
    .filter({ hasText: "stock_adjust_import_ready" })
    .first()
    .click();
  await previewModal.getByRole("button", { name: "开始预检" }).click();
  await expect(previewModal).toBeHidden();

  const previewDrawer = page.getByRole("dialog", { name: /导入批次 / });
  await expect(previewDrawer).toBeVisible();
  await expect(previewDrawer).toContainText("预检完成");
  await expect(previewDrawer.getByLabel("字段映射表")).toContainText("物料编码");
  await expect(previewDrawer.getByLabel("字段映射表")).toContainText("material_code");
  await expect(previewDrawer.getByLabel("字段映射表")).toContainText("修订号");
  await expect(previewDrawer).toContainText("未映射来源列：备注");
  const diffTable = previewDrawer.getByLabel("导入差异表");
  await expect(diffTable).toContainText("WH-SUZHOU|MCU-3201|01|B120");
  await expect(diffTable).toContainText("WH-SUZHOU|MCU-3201|P55-A|P55-L1");
  await expect(diffTable).toContainText("更新");
  await expect(diffTable).toContainText("新增");
  await expect(previewDrawer).toContainText("新增 1 · 更新 1 · 冲突 0 · 拒绝 0");
  await previewDrawer.getByRole("button", { name: "确认提交导入" }).click();
  await expect(previewDrawer).toContainText("已提交并对账：期望 2 行 / 已写 2 行");
  await expect(previewDrawer).toContainText("对账一致");
  await page.keyboard.press("Escape");
  await expect(previewDrawer).toBeHidden();
  expect(errors).toEqual([]);
});
