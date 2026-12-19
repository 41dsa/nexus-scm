import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P51");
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

test("成本收益页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "财务经理");
  await page.goto("/p/51");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("成本收益 SAVINGS");
  await expect(page.getByRole("button", { name: "查看分摊记录 SHARE-DEMO-001" })).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `savings-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("成本收益：凭证分摊上限、独立复核、负差额、冲销与基线冻结", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "财务经理");
  await page.goto("/p/51");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("成本收益 SAVINGS");

  // 已确认分摊：凭证余额、净差额与独立复核人
  const seededRow = page.getByRole("button", { name: "查看分摊记录 SHARE-DEMO-001" });
  await expect(seededRow).toBeVisible();
  await expect(seededRow).toContainText("450 CNY");
  await seededRow.focus();
  await seededRow.press("Enter");
  const seededDrawer = page.getByRole("dialog", { name: /分摊记录 SHARE-DEMO-001/ });
  await expect(seededDrawer).toBeVisible();
  await expect(seededDrawer).toContainText("已确认");
  await expect(seededDrawer).toContainText("300 CNY");
  await expect(seededDrawer).toContainText("物流费用优化确认直接节省");
  await expect(seededDrawer).toContainText("独立复核");
  await page.keyboard.press("Escape");
  await expect(seededDrawer).toBeHidden();

  // 复核分摊：对负差额直接节省事件登记 50 CNY 到未用凭证，净额保留 -30
  await page.getByRole("button", { name: "复核分摊" }).click();
  const allocModal = page.getByRole("dialog", { name: "复核分摊" });
  await expect(allocModal).toBeVisible();
  await expect(allocModal).toContainText("复核人不能是收益登记人");
  await page.locator("#alloc-voucher").click();
  await page.getByTitle(/VCH-2026-003#1 freight/).click();
  await page.locator("#alloc-value").click();
  await page.getByTitle(/负差额：实际支出高于基准/).click();
  await allocModal.getByLabel("分摊金额").fill("50");
  await allocModal.getByRole("button", { name: "确认分摊" }).click();
  await expect(allocModal).toBeHidden();

  const newestShare = page.getByRole("button", { name: /^查看分摊记录 SHARE-/ }).first();
  await expect(newestShare).toBeVisible();
  await newestShare.focus();
  await newestShare.press("Enter");
  const shareDrawer = page.getByRole("dialog", { name: /分摊记录 SHARE-/ });
  await expect(shareDrawer).toBeVisible();
  await expect(shareDrawer).toContainText("负差额：保留实际负数");
  await expect(shareDrawer).toContainText("-30 CNY");
  await expect(shareDrawer).toContainText("已确认");

  // 全额冲销：原分摊保留、冲销单关联、凭证余额恢复
  await shareDrawer.getByRole("button", { name: "全额冲销" }).click();
  const reverseModal = page.getByRole("dialog", { name: "全额冲销分摊" });
  await expect(reverseModal).toBeVisible();
  await expect(reverseModal).toContainText("恢复凭证余额");
  await reverseModal.getByLabel("冲销原因").fill("E2E 冲销更正：重新登记新凭证");
  await reverseModal.getByRole("button", { name: "确认冲销" }).click();
  await expect(reverseModal).toBeHidden();
  await expect(shareDrawer).toContainText("已冲销：原分摊保留，凭证余额已恢复");
  await page.keyboard.press("Escape");
  await expect(shareDrawer).toBeHidden();

  // 超额分摊：超过凭证可分摊净额时拒绝并显示错误，余额不变
  await page.getByRole("button", { name: "复核分摊" }).click();
  const overModal = page.getByRole("dialog", { name: "复核分摊" });
  await page.locator("#alloc-voucher").click();
  await page.getByTitle(/VCH-2026-003#1 freight/).click();
  await page.locator("#alloc-value").click();
  await page.getByTitle(/物流费用优化确认直接节省/).first().click();
  await overModal.getByLabel("分摊金额").fill("2000");
  await overModal.getByRole("button", { name: "确认分摊" }).click();
  await expect(overModal).toContainText("分摊超过凭证可分摊净额");
  await overModal.getByRole("button", { name: /取\s*消/ }).click();
  await expect(overModal).toBeHidden();

  // 费用基线冻结：业务量、费率、币种、会计期与快照
  const cohortName = `E2E费用基线-${Date.now()}`;
  await page.getByRole("button", { name: "费用基线" }).click();
  const baselineModal = page.getByRole("dialog", { name: "费用基线" });
  await expect(baselineModal).toBeVisible();
  await baselineModal.getByLabel("基线可比组").fill(cohortName);
  await baselineModal.getByLabel("基线会计期").fill("2026-12-01");
  await baselineModal.getByLabel("基线业务量").fill("50");
  await baselineModal.getByLabel("基线费率").fill("30");
  await baselineModal.getByRole("button", { name: "冻结基线" }).click();
  await expect(baselineModal).toBeHidden();
  const baseTable = page.getByRole("table", { name: "费用基线表" });
  await expect(baseTable).toContainText(cohortName);
  await expect(baseTable).toContainText("50 / 30 CNY");

  expect(errors.filter((text) => !text.includes("status of 422"))).toEqual([]);
});
