import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P50");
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

test("效率分析页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/50");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("效率分析 EFFICIENCY");
  await expect(page.getByRole("button", { name: "查看效率对比 异常分析" })).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `efficiency-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("效率分析：可比工时、等待分开、趋势修正、边界零节省与错误提示", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/50");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("效率分析 EFFICIENCY");

  await expect(page.getByLabel("效率分析汇总")).toContainText("1675 小时");
  await expect(page.getByLabel("效率分析汇总")).toContainText("2075 小时");
  await expect(page.getByLabel("效率分析汇总")).toContainText("可比任务完成量");

  const anomalyRow = page.getByRole("button", { name: "查看效率对比 异常分析" });
  await expect(anomalyRow).toBeVisible();
  await expect(anomalyRow).toContainText("90 分钟 → 45 分钟");
  await expect(anomalyRow).toContainText("50 小时");
  await anomalyRow.focus();
  await anomalyRow.press("Enter");
  const drawer = page.getByRole("dialog", { name: /效率对比 异常分析/ });
  await expect(drawer).toBeVisible();
  await expect(drawer).toContainText("[(90 - 45) - 15] × 100 ÷ 60 = 50 小时");
  await expect(drawer).toContainText("12 分钟");
  await expect(drawer).toContainText("8 分钟");
  await expect(drawer).toContainText("仅展示人工产能释放，不折算现金收益");
  await expect(drawer).toContainText("已登记价值事件");
  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();

  // 工时对比：任务量下降一半但单位耗时不变 -> 不产生节省工时
  await page.getByRole("button", { name: "工时对比" }).click();
  const modal = page.getByRole("dialog", { name: "工时对比" });
  await expect(modal).toBeVisible();
  await modal.getByLabel("可比任务组").fill("边界零节省");
  await modal.getByLabel("基准期").fill("2026-09-01");
  await modal.getByLabel("观察期").fill("2026-12-01");
  await modal.getByLabel("共同趋势修正").fill("0");
  await modal.getByRole("button", { name: "确认对比" }).click();
  await expect(modal).toBeHidden();
  const boundaryRow = page.getByRole("button", { name: "查看效率对比 边界零节省" });
  await expect(boundaryRow).toBeVisible();
  await expect(boundaryRow).toContainText("0 小时");
  await boundaryRow.focus();
  await boundaryRow.press("Enter");
  const boundaryDrawer = page.getByRole("dialog", { name: /效率对比 边界零节省/ });
  await expect(boundaryDrawer).toBeVisible();
  await expect(boundaryDrawer).toContainText("单位人工耗时与共同趋势相抵，不产生节省工时");
  await expect(boundaryDrawer).toContainText("[(45 - 45) - 0] × 50 ÷ 60 = 0 小时");
  await expect(boundaryDrawer).toContainText("零或负改善不登记非负工时台账");
  await page.keyboard.press("Escape");
  await expect(boundaryDrawer).toBeHidden();

  // 缺少可比基线：弹窗保留并显示服务端错误
  await page.getByRole("button", { name: "工时对比" }).click();
  const errorModal = page.getByRole("dialog", { name: "工时对比" });
  await errorModal.getByLabel("可比任务组").fill("不存在任务组");
  await errorModal.getByLabel("共同趋势修正").fill("0");
  await errorModal.getByRole("button", { name: "确认对比" }).click();
  await expect(errorModal).toContainText("缺少基准期同任务类型与难度的可比任务组基线");
  await errorModal.getByRole("button", { name: /取\s*消/ }).click();
  await expect(errorModal).toBeHidden();
  expect(errors.filter((text) => !text.includes("status of 422"))).toEqual([]);
});
