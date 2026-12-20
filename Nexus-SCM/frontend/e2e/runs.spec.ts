import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P48");
mkdirSync(screenshotDir, { recursive: true });
const demoRunId = "00000000-0000-0000-0000-0000000000c5";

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

test("运行日志页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/48");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("运行日志 RUNS");
  await page.locator("#runs-trace").fill("tr-p48-demo-001");
  await page.locator('form[role="search"] button[type="submit"]').click();
  await expect(
    page.getByRole("button", { name: `查看运行记录 ${demoRunId}`, exact: true }),
  ).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `runs-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("运行日志：关联号追踪、参数脱敏、只读步骤重放不重复写入与证据导出", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/48");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("运行日志 RUNS");

  await page.locator("#runs-trace").fill("tr-p48-demo-001");
  await page.locator('form[role="search"] button[type="submit"]').click();
  const demoRow = page.getByRole("button", {
    name: `查看运行记录 ${demoRunId}`,
    exact: true,
  });
  await expect(demoRow).toBeVisible();
  await expect(demoRow).toContainText("tr-p48-demo-001");
  await expect(demoRow).toContainText("人工复核：写入回执已对账，仅重放只读步骤");
  await demoRow.focus();
  await demoRow.press("Enter");

  const drawer = page.getByRole("dialog", { name: /运行记录 / });
  await expect(drawer).toBeVisible();
  await expect(drawer).toContainText("含外部写入步骤：写操作禁止重放");
  await expect(drawer).toContainText("人工修订记录");
  await expect(drawer).toContainText("人工复核：写入回执已对账，仅重放只读步骤");
  await expect(drawer).toContainText("nexus-local/assistant-1");
  await expect(drawer).toContainText("tr-p48-demo-001");
  const steps = drawer.getByLabel("步骤记录表");
  await expect(steps).toContainText("external_write_order");
  await expect(steps).toContainText("risk_overview");
  await expect(steps).toContainText("写操作");
  await expect(steps).toContainText("禁止重放");
  await expect(steps).toContainText("工具执行失败：RuntimeError: 风险服务超时");

  // 展开工具参数：敏感字段脱敏，不出现原始凭据或金额
  await steps.getByText("展开工具参数（第1步）").click();
  await expect(steps).toContainText("[REDACTED]");
  await expect(steps).toContainText("SO-DEMO-P48");
  await expect(steps).toContainText("已脱敏字段：amount、api_token");
  await expect(drawer).not.toContainText("demo-secret-token");
  await expect(drawer).not.toContainText("1200");

  // 导出运行证据（当前为含人工修订的原运行）
  await drawer.getByRole("button", { name: "导出证据" }).click();
  const exportModal = page.getByRole("dialog", { name: "导出运行证据" });
  await expect(exportModal).toBeVisible();
  await expect(exportModal).toContainText("包含模型标识与人工修订");
  await exportModal.getByLabel("导出理由").fill("E2E 审计抽检运行证据");
  await exportModal.getByRole("button", { name: "提交导出" }).click();
  await expect(exportModal).toBeHidden();
  await expect(page.getByText(/运行证据导出任务已提交/)).toBeVisible();
  await expect(page.getByRole("button", { name: "查看导出任务" })).toBeVisible();

  // 重放第 2 步只读步骤：生成关联原运行的新记录，不再触发第 1 步写操作
  await expect(drawer).toContainText("工具执行失败：RuntimeError: 风险服务超时");
  await drawer.getByRole("button", { name: "重放只读步骤 2" }).click();
  await expect(drawer).toContainText("只读重放记录：关联原运行的新记录");
  await expect(drawer).toContainText(`原运行 ${demoRunId} 第 2 步`);
  await expect(drawer).toContainText("已重放（只读）");
  const replaySteps = drawer.getByLabel("步骤记录表");
  await expect(replaySteps).toContainText("risk_overview");
  await expect(replaySteps).toContainText("只读");
  await expect(replaySteps).not.toContainText("external_write_order");
  await expect(replaySteps).not.toContainText("禁止重放");
  expect(errors).toEqual([]);
});
