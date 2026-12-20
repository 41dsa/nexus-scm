import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P09");
mkdirSync(screenshotDir, { recursive: true });

async function login(page: Page, accountLabel: string): Promise<void> {
  await page.goto("/");
  await page.evaluate(() => window.localStorage.clear());
  await page.reload();
  await page.getByRole("button", { name: `以${accountLabel}身份登录` }).click();
  await expect(page.getByRole("navigation", { name: "主导航" })).toBeVisible();
}

async function chooseSite(page: Page, code: string): Promise<void> {
  await page.locator("#node-site").click();
  await page
    .locator(".ant-select-dropdown:not(.ant-select-dropdown-hidden) .ant-select-item-option")
    .filter({ hasText: code })
    .first()
    .click();
  await page.locator('form[role="search"] button[type="submit"]').click();
}

function collectConsoleErrors(page: Page): string[] {
  const errors: string[] = [];
  page.on("console", (msg) => {
    if (msg.type() === "error") errors.push(msg.text());
  });
  page.on("pageerror", (err) => errors.push(err.message));
  return errors;
}

test("节点详情页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/9");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("节点详情 NODES");
  await expect(page.locator("#node-site")).toBeVisible();
  await chooseSite(page, "WH-SUZHOU");
  await expect(page.getByText("节点 WH-SUZHOU", { exact: false }).first()).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({
      path: path.join(screenshotDir, `node-details-${width}.png`),
      fullPage: true,
    });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("节点详情：本地班次、当班入库计划、入库批次检验放行、里程碑源时区与短缺工单", async ({
  page,
}) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/9");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("节点详情 NODES");

  await chooseSite(page, "WH-SUZHOU");
  const materialRow = page.getByRole("button", { name: "查看物料 MCU-3201" });
  await expect(materialRow).toBeVisible();
  await expect(page.getByText("节点 WH-SUZHOU", { exact: false }).first()).toBeVisible();

  // 当班入库计划只匹配当前 DAY 班次有效分段
  const inboundTable = page.getByLabel("当班入库计划表");
  await expect(inboundTable).toContainText("PO-P36-DEMO-01");
  await expect(inboundTable).toContainText("30");
  await expect(inboundTable).toContainText("#1");
  await expect(inboundTable).not.toContainText("#2");

  // 入库批次：已放行与待检状态、放行时间、当地归日
  const batchTable = page.getByLabel("入库批次表");
  await expect(batchTable).toContainText("RCPT-P09-DEMO-1");
  await expect(batchTable).toContainText("已放行");
  await expect(batchTable).toContainText("RCPT-P09-DEMO-2");
  await expect(batchTable).toContainText("待检/未放行");

  // 里程碑同时保留源时区与当地日期
  const milestoneTable = page.getByLabel("节点里程碑表");
  await expect(milestoneTable).toContainText("Asia/Shanghai");
  await expect(milestoneTable).toContainText("当地");

  // 点击物料查看关联工单与缺口时点/库存详情
  await materialRow.focus();
  await materialRow.press("Enter");
  const drawer = page.getByRole("dialog", { name: /节点物料 MCU-3201/ });
  await expect(drawer).toBeVisible();
  await expect(drawer).toContainText("现存与自由库存");
  await expect(drawer).toContainText("需求 / 短缺 / 当班入库");
  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();

  // 切换夜班：只匹配 NIGHT 班次有效计划
  await page.locator("#node-shift").click();
  await page.getByTitle("夜班 NIGHT", { exact: true }).last().click();
  await page.locator('form[role="search"] button[type="submit"]').click();
  await expect(inboundTable).toContainText("#2");
  await expect(inboundTable).toContainText("12");
  await expect(inboundTable).not.toContainText("#1");
  expect(errors).toEqual([]);
});
