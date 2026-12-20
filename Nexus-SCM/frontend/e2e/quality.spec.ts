import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P57");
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

test("数据质量页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/57");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("数据质量 QUALITY");
  await expect(page.getByRole("button", { name: "查看质量问题 P57-BAD-01" })).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({
      path: path.join(screenshotDir, `data-quality-${width}.png`),
      fullPage: true,
    });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("数据质量：未修复复验不消除告警、修正重放、复验通过恢复与批次扫描", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/57");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("数据质量 QUALITY");

  const row01 = page.getByRole("button", { name: "查看质量问题 P57-BAD-01" });
  await expect(row01).toBeVisible();
  await expect(row01).toContainText("待处理");

  // 不修复直接复验：未通过复验不能消除告警
  await row01.focus();
  await row01.press("Enter");
  const drawer = page.getByRole("dialog", { name: /质量问题 P57-BAD-01/ });
  await expect(drawer).toBeVisible();
  await expect(drawer).toContainText("BAD-CHECKSUM-LEGACY");
  await drawer.getByRole("button", { name: /^复\s*验$/ }).click();
  const verifyModal = page.getByRole("dialog", { name: "复验" });
  await expect(verifyModal).toBeVisible();
  await page.locator("#quality-verify-file").click();
  await page
    .locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option")
    .filter({ hasText: "quality_fix" })
    .first()
    .click();
  await verifyModal.getByRole("button", { name: "提交复验" }).click();
  await expect(verifyModal).toContainText("复验未通过");
  await expect(verifyModal).toContainText("校验和格式无效");
  await verifyModal.getByRole("button", { name: /^取\s*消$/ }).click();
  await expect(verifyModal).toBeHidden();
  await expect(drawer).toContainText("待处理");
  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();
  await expect(row01).toContainText("待处理");

  // 修正重放：保存原值与修正值，进入待复验
  await row01.focus();
  await row01.press("Enter");
  await drawer.getByRole("button", { name: "修正重放" }).click();
  const fixModal = page.getByRole("dialog", { name: "修正重放" });
  await expect(fixModal).toBeVisible();
  await page.locator("#quality-fix-file").click();
  await page
    .locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option")
    .filter({ hasText: "quality_fix" })
    .first()
    .click();
  await page.locator("#quality-fix-reason").fill("演示修正校验和并重放");
  await fixModal.getByRole("button", { name: "提交修正" }).click();
  await expect(fixModal).toBeHidden();
  await expect(drawer).toContainText("待复验");
  await expect(drawer).toContainText("sha256:eeeeeeee");
  await expect(drawer).toContainText("BAD-CHECKSUM-LEGACY");
  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();
  await expect(row01).toContainText("待复验");

  // 修正后复验通过：保留证据并恢复可计算状态
  await row01.focus();
  await row01.press("Enter");
  await drawer.getByRole("button", { name: /^复\s*验$/ }).click();
  await expect(verifyModal).toBeVisible();
  await page.locator("#quality-verify-file").click();
  await page
    .locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option")
    .filter({ hasText: "quality_fix" })
    .first()
    .click();
  await verifyModal.getByRole("button", { name: "提交复验" }).click();
  await expect(verifyModal).toBeHidden();
  await expect(drawer).toContainText("复验通过");
  await expect(drawer).toContainText("复验通过：校验规则全部通过");
  await page.keyboard.press("Escape");
  await expect(row01).toContainText("复验通过");

  // 扫描批次：保留原始问题行并发现未隔离的坏数据行
  await page.getByRole("button", { name: "扫描批次" }).click();
  const scanModal = page.getByRole("dialog", { name: "扫描批次" });
  await expect(scanModal).toBeVisible();
  await page.locator("#quality-scan-batch").click();
  await page
    .locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option")
    .filter({ hasText: "demo-p57-batch" })
    .first()
    .click();
  await scanModal.getByRole("button", { name: "开始扫描" }).click();
  await expect(scanModal).toBeHidden();
  const row02 = page.getByRole("button", { name: "查看质量问题 P57-BAD-02" });
  await expect(row02).toBeVisible();
  await expect(row02).toContainText("待处理");
  await expect(page.getByText("复验通过率", { exact: false }).first()).toBeVisible();
  expect(errors).toEqual([]);
});
