import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P36");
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

test("异常分析页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/36");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("异常分析 DELAYS");
  await expect(page.getByRole("button", { name: "查看延误 SHP-P36-DEMO-01" })).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `delays-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("异常分析：严格阈值边界、主因一次统计、下游影响与晚到消息更正", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/36");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("异常分析 DELAYS");

  await expect(page.getByText("严格大于", { exact: false }).first()).toBeVisible();
  const routeTable = page.getByLabel("线路聚类表");
  await expect(routeTable).toContainText("WH-SUZHOU");
  await expect(routeTable).toContainText("SITE-NJ");
  const causeTable = page.getByLabel("主因聚类表");
  await expect(causeTable).toContainText("P36-极端天气演示");
  await expect(causeTable).toContainText("P36-港口拥堵演示");

  // 默认阈值 48 严格大于：84h 与预测 72h 命中；恰好 48h 不命中
  await expect(page.getByRole("button", { name: "查看延误 SHP-P36-DEMO-01" })).toBeVisible();
  await expect(page.getByRole("button", { name: "查看延误 SHP-P36-DEMO-02" })).toBeVisible();
  await expect(page.getByRole("button", { name: "查看延误 SHP-P36-DEMO-03" })).toHaveCount(0);
  await page.locator('form[role="search"] button[type="submit"]').click();

  // 阈值调整到 47：恰好 48h 的运段纳入
  await page.locator("#delay-threshold").fill("47");
  await page.locator('form[role="search"] button[type="submit"]').click();
  await expect(page.getByRole("button", { name: "查看延误 SHP-P36-DEMO-03" })).toBeVisible();
  const row03 = page.getByRole("button", { name: "查看延误 SHP-P36-DEMO-03" });
  await expect(row03).toContainText("48");

  // 打开预测运段详情：标记预测、受影响销售订单行与采购行
  const row02 = page.getByRole("button", { name: "查看延误 SHP-P36-DEMO-02" });
  await row02.focus();
  await row02.press("Enter");
  const drawer02 = page.getByRole("dialog", { name: /延误 SHP-P36-DEMO-02/ });
  await expect(drawer02).toBeVisible();
  await expect(drawer02).toContainText("未到达：使用 ETA 计算偏差并标记预测");
  await expect(drawer02).toContainText("P36-港口拥堵演示");
  await expect(drawer02.getByLabel("受影响订单行表")).toContainText("SO-DEMO-2026-12-03");
  await expect(drawer02.getByLabel("受影响采购行表")).toContainText("PO-P36-DEMO-01");
  await page.keyboard.press("Escape");
  await expect(drawer02).toBeHidden();

  // 打开 84h 实际延误：主因为等级更高的极端天气，同一延误按主因只统计一次
  const row01 = page.getByRole("button", { name: "查看延误 SHP-P36-DEMO-01" });
  await row01.focus();
  await row01.press("Enter");
  const drawer01 = page.getByRole("dialog", { name: /延误 SHP-P36-DEMO-01/ });
  await expect(drawer01).toBeVisible();
  await expect(drawer01).toContainText("已到达：使用实际到达计算偏差");
  await expect(drawer01).toContainText("P36-极端天气演示");
  await expect(drawer01).toContainText("小时");
  await expect(drawer01.getByLabel("受影响订单行表")).toContainText("SO-DEMO-2026-12-03");
  await expect(drawer01.getByLabel("受影响采购行表")).toContainText("PO-P36-DEMO-01");

  // 纠正晚到消息：实际到达提前到 06:00，偏差 84h -> 78h
  await drawer01.getByRole("button", { name: "纠正晚到消息" }).click();
  const correctModal = page.getByRole("dialog", { name: "纠正晚到消息" });
  await expect(correctModal).toBeVisible();
  await page.locator("#delay-correct-occurred").fill("2026-12-19T06:00:00+00:00");
  await page.locator("#delay-correct-location").fill("SITE-NJ");
  await page.locator("#delay-correct-evidence").fill("00000000-0000-0000-0000-0000000000aa");
  await correctModal.getByRole("button", { name: "提交更正" }).click();
  await expect(correctModal).toBeHidden();
  await expect(drawer01).toContainText("78");
  await expect(row01).toContainText("78");
  await page.keyboard.press("Escape");
  await expect(drawer01).toBeHidden();
  expect(errors).toEqual([]);
});
