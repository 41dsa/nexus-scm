import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P04");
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

test("消息中心：渠道筛选、通知详情、重试发送、已读与订阅", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/4");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("消息中心 NOTIFICATIONS");

  // 按渠道筛选外部通知
  await page.locator("#notify-channel-filter").click();
  await page.getByTitle("企业消息").click();
  await page.getByRole("button", { name: /查\s*询/ }).click();
  const externalRow = page.getByRole("button", { name: /查看通知 企业消息/ }).first();
  await expect(externalRow).toBeVisible();
  await externalRow.focus();
  await externalRow.press("Enter");
  await expect(page.getByText("内容摘要")).toBeVisible();
  const retryButton = page.getByRole("button", { name: /重试发送/ });
  if (await retryButton.count()) {
    await retryButton.click();
    await expect(page.getByText("仅重试外部通知发送")).toBeVisible();
    await expect(page.getByRole("button", { name: /确认重试/ })).toBeDisabled();
    await page.locator("#notify-retry-reason").fill("自动化验收重试");
    await page.getByRole("button", { name: /确认重试/ }).click();
    await expect(page.getByText(/重试已受理/)).toBeVisible();
    await expect(page.getByText(/最近重试任务/)).toBeVisible();
    await expect(page.getByRole("button", { name: /查看通知 企业消息/ }).first()).toContainText("已送达");
  } else {
    // 已重试过：保持已送达状态且不再提供重试入口
    await expect(page.locator(".ant-drawer").getByText("已送达")).toBeVisible();
    await page.keyboard.press("Escape");
  }

  // 清除筛选，打开站内通知并标记已读
  await page.getByRole("button", { name: /清除筛选/ }).click();
  const inAppRow = page.getByRole("button", { name: /查看通知 站内消息/ }).first();
  await expect(inAppRow).toBeVisible();
  await inAppRow.click();
  const readButton = page.getByRole("button", { name: "标记已读" });
  if (await readButton.count()) {
    await readButton.click();
    await expect(page.getByText("已标记为已读")).toBeVisible();
    await expect(page.getByRole("button", { name: /查看通知 站内消息/ }).first()).toContainText("已读");
  } else {
    await expect(page.locator(".ant-drawer").getByText("已读").first()).toBeVisible();
    await page.keyboard.press("Escape");
  }

  // 订阅渠道
  await page.getByRole("button", { name: /^订\s*阅$/ }).click();
  await expect(page.getByText("仅投递符合订阅渠道与严重等级的消息")).toBeVisible();
  await page.getByRole("button", { name: /保存订阅/ }).click();
  await expect(page.getByText("订阅已保存")).toBeVisible();
  expect(errors).toEqual([]);
});

test("消息中心三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/4");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("消息中心 NOTIFICATIONS");
  await expect(page.locator(".ant-table-row").first()).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `notifications-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});
