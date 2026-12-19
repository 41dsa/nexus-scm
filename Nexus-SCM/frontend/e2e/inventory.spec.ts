import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P28");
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

test("库存总览：现存/可用/在途分列、批次筛选、流水核对与更正申请弹窗", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/28");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("库存批次 INVENTORY");
  await expect(page.getByLabel("库存汇总")).toContainText("在途合计（只计一次）");
  await expect(page.getByLabel("库存汇总")).toContainText("270 件");
  await expect(page.getByRole("button", { name: "查看库存 苏州仓 B120" })).toBeVisible();
  // 上海仓属于其他组织，在当前授权组织下不可见
  await expect(page.getByRole("button", { name: "查看库存 上海仓 B120" })).toHaveCount(0);

  // 批次筛选
  const lotFilter = page.locator("#inv-lot-filter");
  await lotFilter.fill("B120");
  await lotFilter.press("Enter");
  const row = page.getByRole("button", { name: "查看库存 苏州仓 B120" });
  await expect(row).toBeVisible();

  // 打开详情检查流水与更正弹窗
  await row.focus();
  await row.press("Enter");
  await expect(page.getByRole("dialog", { name: "库存 苏州仓 / B120" })).toBeVisible();
  await expect(page.getByLabel("库存变动流水")).toContainText("demo-journal-1");
  await page.getByRole("button", { name: "发起库存更正" }).click();
  await expect(page.getByText("仅生成待核实调整单")).toBeVisible();
  await expect(page.getByRole("button", { name: /提交更正申请/ })).toBeDisabled();
  await page.locator("#inv-delta").fill("-50");
  await page.locator("#inv-reason").fill("自动化验收盘点差异");
  await page.locator("#inv-evidence").fill("00000000-0000-0000-0000-000000000099");
  await expect(page.getByRole("button", { name: /提交更正申请/ })).toBeEnabled();
  await page.keyboard.press("Escape");
  await expect(page.getByText("仅生成待核实调整单")).toHaveCount(0);
  expect(errors).toEqual([]);
});

test("库存总览页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/28");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("库存批次 INVENTORY");
  await expect(page.locator(".ant-table-row").first()).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `inventory-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});
