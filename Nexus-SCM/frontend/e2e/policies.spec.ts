import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P14");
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

test("预警规则：回放去重命中与误报、新建草稿、发布、停用、回退与非法滞回提示", async ({
  page,
}) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/14");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("预警规则 POLICIES");

  // 打开种子生效规则并回放历史窗口
  const seededRow = page.getByRole("button", { name: "查看预警规则 库存覆盖天数 rev1" });
  await expect(seededRow).toBeVisible();
  await seededRow.focus();
  await seededRow.press("Enter");
  const drawer = page.getByRole("dialog", { name: "预警规则 库存覆盖天数 rev1" });
  await expect(drawer).toBeVisible();
  await expect(drawer).toContainText("指标 ≤ 4 天");
  await expect(drawer).toContainText("等于阈值时触发（包含等于）");
  await expect(drawer).toContainText("恢复：指标 ≥ 5 天");
  await expect(drawer).toContainText("窗口");
  await drawer.getByRole("button", { name: "历史回放" }).click();
  await expect(drawer).toContainText("有效 5 条");
  await expect(drawer).toContainText("4 次触发，恢复前连续命中合并 2 次");
  await expect(drawer).toContainText("去重主事件命中");
  await expect(drawer).toContainText("已裁定误报");
  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();

  // 新建合法草稿
  const family = `E2E库存规则-${Date.now()}`;
  await page.getByRole("button", { name: "新建规则" }).click();
  const draftModal = page.getByRole("dialog", { name: "新建预警规则草稿" });
  await expect(draftModal).toBeVisible();
  await draftModal.getByLabel("新建规则族").fill(family);
  await draftModal.getByLabel("新建阈值").fill("10");
  await draftModal.getByLabel("新建恢复值").fill("8");
  await draftModal.getByRole("button", { name: "保存草稿" }).click();
  await expect(draftModal).toBeHidden();

  const newRow = page.getByRole("button", { name: `查看预警规则 ${family} rev1` });
  await expect(newRow).toBeVisible();
  await newRow.focus();
  await newRow.press("Enter");
  const ruleDrawer = page.getByRole("dialog", { name: `预警规则 ${family} rev1` });
  await expect(ruleDrawer).toBeVisible();
  await expect(ruleDrawer).toContainText("规则尚未生效");
  await expect(ruleDrawer).toContainText("指标 ≥ 10 天");
  await expect(ruleDrawer).toContainText("等于恢复值时视为恢复");

  // 发布前先回放历史窗口
  await ruleDrawer.getByRole("button", { name: "历史回放" }).click();
  await expect(ruleDrawer).toContainText("回放窗口内没有命中");

  // 发布生效
  await ruleDrawer.getByRole("button", { name: "发布生效" }).click();
  const publishModal = page.getByRole("dialog", { name: "审批发布规则" });
  await expect(publishModal).toBeVisible();
  await publishModal.getByRole("button", { name: "确认发布" }).click();
  await expect(publishModal).toBeHidden();
  await expect(ruleDrawer).toContainText("生效中");
  await expect(ruleDrawer).toContainText("批准生效");

  // 停用
  await ruleDrawer.getByRole("button", { name: "停用规则" }).click();
  const disableModal = page.getByRole("dialog", { name: "停用预警规则" });
  await expect(disableModal).toBeVisible();
  await disableModal.getByLabel("停用原因").fill("E2E 验证停用：维护窗口");
  await disableModal.getByRole("button", { name: "确认停用" }).click();
  await expect(disableModal).toBeHidden();
  await expect(ruleDrawer).toContainText("规则已停用");
  await expect(ruleDrawer).toContainText("E2E 验证停用：维护窗口");

  // 回退启用
  await ruleDrawer.getByRole("button", { name: "回退启用" }).click();
  const rollbackModal = page.getByRole("dialog", { name: "回退启用规则" });
  await expect(rollbackModal).toBeVisible();
  await rollbackModal.getByRole("button", { name: "确认回退启用" }).click();
  await expect(rollbackModal).toBeHidden();
  await expect(ruleDrawer).toContainText("生效中");
  await expect(ruleDrawer).toContainText("回退启用");
  await page.keyboard.press("Escape");
  await expect(ruleDrawer).toBeHidden();

  // 非法滞回条件：服务端拒绝并保留弹窗显示错误
  await page.getByRole("button", { name: "新建规则" }).click();
  const invalidModal = page.getByRole("dialog", { name: "新建预警规则草稿" });
  await invalidModal.getByLabel("新建规则族").fill(`E2E非法滞回-${Date.now()}`);
  await invalidModal.getByLabel("新建阈值").fill("3");
  await invalidModal.getByLabel("新建恢复值").fill("5");
  await invalidModal.getByRole("button", { name: "保存草稿" }).click();
  await expect(invalidModal).toContainText("滞回条件无效");
  await invalidModal.getByRole("button", { name: /取\s*消/ }).click();
  await expect(invalidModal).toBeHidden();

  expect(errors.filter((text) => !text.includes("status of 422"))).toEqual([]);
});

test("预警规则页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/14");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("预警规则 POLICIES");
  await expect(page.locator(".ant-table-row").first()).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `policies-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});
