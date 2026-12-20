import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P45");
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

test("智能体配置页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/45");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("智能体配置 AGENT-CONFIG");
  await expect(page.getByRole("button", { name: "配置 缺料分析智能体" })).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({
      path: path.join(screenshotDir, `agent-config-${width}.png`),
      fullPage: true,
    });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("智能体配置：保存预览、评测发布、权限缺项与回退配置", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/45");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("智能体配置 AGENT-CONFIG");

  const agentRow = page.getByRole("button", { name: "配置 缺料分析智能体" });
  await agentRow.focus();
  await agentRow.press("Enter");
  await expect(page.getByText("下次触发预览：", { exact: false }).first()).toBeVisible();
  await expect(page.getByText("工具清单（不得超过服务身份授权）")).toBeVisible();

  // 修改时区/周期/成本上限并保存草稿，预览下一次触发时间
  await page.locator("#agent-config-schedule").fill("30 8 * * 1-5");
  await page.locator("#agent-config-zone").fill("Asia/Shanghai");
  await page.locator("#agent-config-budget").fill("2.5");
  await page.getByRole("button", { name: "保存草稿" }).click();
  const historyTable = page.getByLabel("配置版本历史表");
  await expect(historyTable).toContainText("草稿");
  await expect(page.getByText("30 8 * * 1-5").first()).toBeVisible();
  await expect(page.getByText("下次触发预览：", { exact: false }).first()).toBeVisible();

  // 发布：先选未通过评测被拒绝并说明原因，再选通过评测发布成功
  await page.getByRole("button", { name: "发布配置" }).click();
  const publishModal = page.getByRole("dialog", { name: "发布配置" });
  await expect(publishModal).toBeVisible();
  await page.locator("#agent-config-evaluation").click();
  await page
    .locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option")
    .filter({ hasText: "agent-config-fail" })
    .first()
    .click();
  await publishModal.getByRole("button", { name: "确认发布" }).click();
  await expect(publishModal).toContainText("发布失败");
  await expect(publishModal).toContainText("评测未通过，不能发布配置");
  await page.locator("#agent-config-evaluation").click();
  await page
    .locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option")
    .filter({ hasText: "agent-config-v1" })
    .first()
    .click();
  await publishModal.getByRole("button", { name: "确认发布" }).click();
  await expect(publishModal).toBeHidden();
  await expect(historyTable).toContainText("已发布");
  await expect(page.getByRole("button", { name: "发布配置" })).toBeDisabled();

  // 回退到稳定版本 v1，显示回退原因与历史状态
  await page.getByRole("button", { name: "回退到版本 1" }).click();
  const rollbackModal = page.getByRole("dialog", { name: "回退配置" });
  await expect(rollbackModal).toBeVisible();
  await page.locator("#agent-config-rollback-reason").fill("演示回退稳定版");
  await rollbackModal.getByRole("button", { name: "确认回退" }).click();
  await expect(rollbackModal).toBeHidden();
  await expect(page.getByText("最近回退原因：演示回退稳定版")).toBeVisible();
  await expect(historyTable).toContainText("已回退");
  await expect(page.getByText("当前 v1", { exact: false })).toBeVisible();
  expect(errors.filter((entry) => !entry.includes("status of 422"))).toEqual([]);
});
