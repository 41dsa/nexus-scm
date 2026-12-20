import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P62");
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

test("审批流程页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/62");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("审批流程 APPROVAL-ROUTES");
  await expect(page.getByRole("button", { name: /查看审批路由/ }).first()).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({
      path: path.join(screenshotDir, `approval-routes-${width}.png`),
      fullPage: true,
    });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("审批流程：区间缺口与重叠阻断、本人自批阻断、代理期限与在途改签", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/62");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("审批流程 APPROVAL-ROUTES");

  // 试算：申请人命中 finance_manager，含有效代理与已到期代理忽略项
  await page.locator("#approval-preview-subject").click();
  await page
    .locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option")
    .filter({ hasText: "demo-planner" })
    .first()
    .click();
  await page.locator("#approval-preview-amount").fill("1000");
  await page.locator("#approval-preview-currency").fill("CNY");
  await page.locator("#approval-preview-level").fill("2");
  await page.getByRole("button", { name: /^试\s*算$/ }).click();
  const chainTable = page.getByLabel("试算审批链");
  await expect(chainTable).toContainText("finance_manager");
  await expect(chainTable).toContainText("代理");
  await expect(chainTable).toContainText("demo-buyer");
  await expect(page.getByText("已忽略的代理授权", { exact: false }).first()).toBeVisible();
  await expect(page.getByText("代理已到期", { exact: false }).first()).toBeVisible();

  // 本人自批阻断：申请人为 demo-finance，自身被排除但独立代理仍可处理
  await page.locator("#approval-preview-subject").click();
  await page
    .locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option")
    .filter({ hasText: "demo-finance" })
    .first()
    .click();
  await page.locator("#approval-preview-amount").fill("100");
  await page.getByRole("button", { name: /^试\s*算$/ }).click();
  await expect(page.getByText("本人自批已阻断", { exact: false }).first()).toBeVisible();
  await expect(page.getByText("试算结论：本人自批已阻断", { exact: false }).first()).toBeVisible();
  await expect(chainTable).not.toContainText("demo-finance");
  await expect(chainTable).toContainText("demo-buyer");

  // 配置金额区间：缺口阻断，从 0 开始成功，再配置重叠区间被阻断
  const testCurrency = `Q${String.fromCharCode(65 + Math.floor(Math.random() * 26))}${String.fromCharCode(
    65 + Math.floor(Math.random() * 26),
  )}`;
  await page.locator("#approval-level").fill("1");
  await page.locator("#approval-currency").fill(testCurrency);
  await page.locator("#approval-min").fill("100");
  await page.locator("#approval-max").fill("500");
  await page.locator("#approval-valid-from").fill("2026-12-20T00:00:00+00:00");
  await page.getByRole("button", { name: "保存路由" }).click();
  await expect(page.getByText("金额区间存在缺口", { exact: false }).first()).toBeVisible();
  await page.locator("#approval-min").fill("0");
  await page.getByRole("button", { name: "保存路由" }).click();
  await expect(
    page.getByRole("button", { name: new RegExp(`查看审批路由 .*-L1-${testCurrency}-0$`) }),
  ).toBeVisible();
  await page.locator("#approval-min").fill("400");
  await page.locator("#approval-max").fill("800");
  await page.getByRole("button", { name: "保存路由" }).click();
  await expect(page.getByText("金额区间重叠", { exact: false }).first()).toBeVisible();

  // 授权代理（已到期）：代理列表显示已到期，试算忽略
  await page.getByRole("button", { name: "授权代理" }).click();
  const delegateModal = page.getByRole("dialog", { name: "授权代理" });
  await expect(delegateModal).toBeVisible();
  await page.locator("#approval-delegate-grant").click();
  await page
    .locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option")
    .filter({ hasText: "finance_manager" })
    .first()
    .click();
  await page.waitForTimeout(350);
  await page.locator("#approval-delegate-person").click();
  await page
    .locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option")
    .filter({ hasText: "demo-buyer" })
    .first()
    .click();
  const pastFrom = new Date(Date.now() - 3 * 86400000).toISOString();
  const pastTo = new Date(Date.now() - 86400000).toISOString();
  await page.locator("#approval-delegate-from").fill(pastFrom);
  await page.locator("#approval-delegate-to").fill(pastTo);
  await delegateModal.getByRole("button", { name: "保存代理" }).click();
  await expect(delegateModal).toBeHidden();
  const delegationTable = page.getByLabel("代理授权列表");
  await expect(delegationTable).toContainText("已到期");

  // 在途改签：原实例作废并保留原链，新实例待审批并带重新授权记录
  const rerouteButton = page.getByRole("button", { name: /改签审批/ }).first();
  await expect(rerouteButton).toBeVisible();
  await rerouteButton.click();
  const rerouteModal = page.getByRole("dialog", { name: "在途改签" });
  await expect(rerouteModal).toBeVisible();
  await page.locator("#approval-reroute-route").click();
  await page
    .locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option")
    .first()
    .click();
  await page.locator("#approval-reroute-reason").fill("补充风控复核并保留原链");
  await rerouteModal.getByRole("button", { name: "确认改签" }).click();
  await expect(rerouteModal).toBeHidden();
  const approvalTable = page.getByLabel("审批实例列表");
  await expect(approvalTable).toContainText("已作废/改签");
  await expect(approvalTable).toContainText("重新授权 1 条");
  expect(errors.filter((entry) => !entry.includes("status of 422"))).toEqual([]);
});
