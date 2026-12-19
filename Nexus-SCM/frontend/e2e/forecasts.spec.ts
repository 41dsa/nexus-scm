import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P30");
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

test("需求预测页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "计划员");
  await page.goto("/p/30");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("需求预测 FORECASTS");
  await expect(
    page.getByRole("button", { name: "查看预测 actual 2026-12-20 MCU-3201 WH-SUZHOU" }),
  ).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `forecasts-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("需求预测：异常标记、人工修订保留基准与情景、新品无样本提示、增幅情景与 WAPE 回测", async ({
  page,
}) => {
  const errors = collectConsoleErrors(page);
  await login(page, "计划员");
  await page.goto("/p/30");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("需求预测 FORECASTS");

  // 异常订单标记与实际值保留
  const abnormalRow = page.getByRole("button", {
    name: "查看预测 actual 2026-12-16 MCU-3201 WH-SUZHOU",
  });
  await expect(abnormalRow).toContainText("异常订单");
  await expect(abnormalRow).toContainText("500");
  const seededManual = page.getByRole("button", {
    name: "查看预测 manual 2026-12-22 MCU-3201 WH-SUZHOU",
  });
  await expect(seededManual).toContainText("130");
  await expect(seededManual).toContainText("手工上调");

  // 人工修订基准预测：基准量保留，新增/更新人工修订行并保存理由
  await page.locator("#forecast-period").fill("2026-12-23");
  await page.locator('form[role="search"] button[type="submit"]').click();
  const baselineRow = page.getByRole("button", {
    name: "查看预测 baseline 2026-12-23 MCU-3201 WH-SUZHOU",
  });
  await expect(baselineRow).toContainText("109.222222");
  await baselineRow.focus();
  await baselineRow.press("Enter");
  const drawer = page.getByRole("dialog", { name: /预测记录 基准预测 2026-12-23/ });
  await expect(drawer).toBeVisible();
  await drawer.getByRole("button", { name: "人工修订" }).click();
  const adjustModal = page.getByRole("dialog", { name: "人工修订预测" });
  await expect(adjustModal).toBeVisible();
  await adjustModal.getByLabel("修订数量").fill("145");
  const adjustReason = `E2E人工修订-${Date.now()}`;
  await adjustModal.getByLabel("修订理由").fill(adjustReason);
  await adjustModal.getByRole("button", { name: "保存修订" }).click();
  await expect(adjustModal).toBeHidden();
  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();

  const manualRow = page.getByRole("button", {
    name: "查看预测 manual 2026-12-23 MCU-3201 WH-SUZHOU",
  });
  await expect(manualRow).toBeVisible();
  await expect(manualRow).toContainText("145");
  await expect(manualRow).toContainText(adjustReason);
  await expect(baselineRow).toContainText("109.222222");
  await expect(
    page.getByRole("button", { name: "查看预测 scenario 2026-12-23 MCU-3201 WH-SUZHOU" }),
  ).toBeVisible();

  // 回测：按后续实际量计算 WAPE，不使用未来样本
  await page.getByRole("button", { name: /^回\s*测$/ }).click();
  const backtestModal = page.getByRole("dialog", { name: "回测", exact: true });
  await expect(backtestModal).toBeVisible();
  await expect(backtestModal).toContainText("不使用未来样本");
  await backtestModal.getByRole("button", { name: "提交回测" }).click();
  await expect(backtestModal).toBeHidden();
  await expect(page.getByLabel("最近回测结果")).toBeVisible();
  await expect(page.getByLabel("回测汇总表")).toContainText("WAPE 2.87%");
  await expect(page.getByLabel("回测汇总表")).toContainText("13 / 453");

  // 新品无样本：提示类比或人工录入，不输出虚假精度
  await page.getByRole("button", { name: "需求预测", exact: true }).click();
  const predictModal = page.getByRole("dialog", { name: "需求预测", exact: true });
  await expect(predictModal).toBeVisible();
  await page.locator("#predict-material").click();
  await page.getByTitle("NEW-MAT-01 · 新品", { exact: true }).last().click();
  await predictModal.getByRole("button", { name: "生成预测" }).click();
  await expect(predictModal).toContainText("新品无历史样本");
  await expect(predictModal).toContainText("类比");
  await expect(predictModal).toContainText("人工录入");
  await expect(predictModal).toContainText("不输出虚假精度");

  // 已有样本物料修改增幅：同时保留基准量与情景量
  await page.locator("#predict-material").click();
  await page.getByTitle("MCU-3201 · chip", { exact: true }).last().click();
  await predictModal.getByLabel("需求增幅").fill("25");
  await predictModal.getByRole("button", { name: "生成预测" }).click();
  await expect(predictModal).toBeHidden();

  await page.locator("#forecast-period").fill("2026-12-27");
  await page.locator('form[role="search"] button[type="submit"]').click();
  const newBaseline = page.getByRole("button", {
    name: "查看预测 baseline 2026-12-27 MCU-3201 WH-SUZHOU",
  });
  await expect(newBaseline).toContainText("109.222222");
  const newScenario = page.getByRole("button", {
    name: "查看预测 scenario 2026-12-27 MCU-3201 WH-SUZHOU",
  });
  await expect(newScenario).toContainText("136.527778");

  await page.locator("#forecast-period").fill("2026-12-22");
  await page.locator('form[role="search"] button[type="submit"]').click();
  await expect(
    page.getByRole("button", { name: "查看预测 baseline 2026-12-22 MCU-3201 WH-SUZHOU" }),
  ).toContainText("109.222222");
  await expect(
    page.getByRole("button", { name: "查看预测 manual 2026-12-22 MCU-3201 WH-SUZHOU" }),
  ).toContainText("130");

  expect(errors.filter((text) => !text.includes("status of 422"))).toEqual([]);
});
