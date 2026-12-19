import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P34");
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

test("运单管理：一运单多行计数为一、箱号检索与运输段交接", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/34");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("运单管理 SHIPMENTS");
  await expect(page.getByLabel("运输汇总")).toContainText("1 票");
  const rows = page.getByRole("button", { name: "查看运单 M-700 BOX-001" });
  await expect(rows).toHaveCount(3);

  const boxFilter = page.locator("#ship-box-filter");
  await boxFilter.fill("BOX-001");
  await boxFilter.press("Enter");
  await expect(rows).toHaveCount(3);

  await rows.first().focus();
  await rows.first().press("Enter");
  const drawer = page.getByRole("dialog", { name: "运单 M-700" });
  await expect(drawer).toBeVisible();
  await expect(drawer.getByLabel("运输段")).toContainText("苏州仓 → 上海仓");
  await expect(drawer.getByLabel("运输段")).toContainText("模拟承运商");
  await page.keyboard.press("Escape");
  expect(errors).toEqual([]);
});

test("运单管理页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/34");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("运单管理 SHIPMENTS");
  await expect(page.locator(".ant-table-row").first()).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `shipments-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});
