import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P47");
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

test("企业知识库页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/47");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("企业知识库 KNOWLEDGE");
  await expect(page.getByRole("button", { name: "查看知识条目 SOP-库存覆盖-01 rev1" })).toBeVisible();
  await expect(page.getByRole("button", { name: "查看知识条目 SOP-召回口径-01 rev1" })).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `knowledge-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("企业知识库：生效与撤回引用失效、录入、审核通过、撤回", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/47");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("企业知识库 KNOWLEDGE");

  // 已撤回资料：历史引用显示已失效
  const revokedRow = page.getByRole("button", { name: "查看知识条目 SOP-召回口径-01 rev1" });
  await expect(revokedRow).toBeVisible();
  await expect(revokedRow).toContainText("已撤回");
  await revokedRow.focus();
  await revokedRow.press("Enter");
  const revokedDrawer = page.getByRole("dialog", { name: /知识条目 SOP-召回口径-01 rev1/ });
  await expect(revokedDrawer).toBeVisible();
  await expect(revokedDrawer).toContainText("已撤回：不再进入新答案，历史引用已标记失效");
  await expect(revokedDrawer).toContainText("政策文件撤回");
  await expect(revokedDrawer.getByLabel("历史引用表")).toContainText("已失效");
  await page.keyboard.press("Escape");
  await expect(revokedDrawer).toBeHidden();

  // 生效资料：有效引用与正文分片
  const activeRow = page.getByRole("button", { name: "查看知识条目 SOP-库存覆盖-01 rev1" });
  await activeRow.focus();
  await activeRow.press("Enter");
  const activeDrawer = page.getByRole("dialog", { name: /知识条目 SOP-库存覆盖-01 rev1/ });
  await expect(activeDrawer).toBeVisible();
  await expect(activeDrawer).toContainText("生效中");
  await expect(activeDrawer).toContainText("库存覆盖口径");
  await expect(activeDrawer.getByLabel("历史引用表")).toContainText("有效");
  await page.keyboard.press("Escape");
  await expect(activeDrawer).toBeHidden();

  // 录入新文档（管理员为录入人）
  const sourceKey = `E2E知识政策-${Date.now()}`;
  await page.getByRole("button", { name: "录入文档" }).click();
  const createModal = page.getByRole("dialog", { name: "录入企业文档" });
  await expect(createModal).toBeVisible();
  await createModal.getByLabel("来源文件编号").fill("00000000-0000-0000-0000-0000000000f3");
  await createModal.getByLabel("来源标识").fill(sourceKey);
  await createModal.getByRole("button", { name: "保存待审" }).click();
  await expect(createModal).toBeHidden();
  const pendingRow = page.getByRole("button", { name: `查看知识条目 ${sourceKey} rev1` });
  await expect(pendingRow).toBeVisible();
  await expect(pendingRow).toContainText("待审核");

  // 切换为非录入人的审核人（供应链总监）进行审核与撤回
  await login(page, "供应链总监");
  await page.goto("/p/47");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("企业知识库 KNOWLEDGE");
  const row = page.getByRole("button", { name: `查看知识条目 ${sourceKey} rev1` });
  await expect(row).toBeVisible();
  await row.focus();
  await row.press("Enter");
  const drawer = page.getByRole("dialog", { name: new RegExp(`知识条目 ${sourceKey} rev1`) });
  await expect(drawer).toBeVisible();
  await expect(drawer).toContainText("待审核：尚未进入检索索引");
  await drawer.getByRole("button", { name: "审核通过" }).click();
  const reviewModal = page.getByRole("dialog", { name: "审核通过知识条目" });
  await expect(reviewModal).toBeVisible();
  await reviewModal.getByLabel("审核说明").fill("E2E 审核通过：内容与来源核对无误");
  await reviewModal.getByRole("button", { name: "确认通过" }).click();
  await expect(reviewModal).toBeHidden();
  await expect(drawer).toContainText("生效中");
  await expect(drawer).toContainText("E2E 审核通过：内容与来源核对无误");

  // 撤回：不再进入新答案、历史引用标记失效
  await drawer.getByRole("button", { name: "撤回资料" }).click();
  const revokeModal = page.getByRole("dialog", { name: "撤回知识条目" });
  await expect(revokeModal).toBeVisible();
  await expect(revokeModal).toContainText("所有历史回答引用显示已失效");
  await revokeModal.getByLabel("撤回原因").fill("E2E 撤回：政策版本作废");
  await revokeModal.getByRole("button", { name: "确认撤回" }).click();
  await expect(revokeModal).toBeHidden();
  await expect(drawer).toContainText("已撤回：不再进入新答案，历史引用已标记失效");
  await expect(drawer).toContainText("E2E 撤回：政策版本作废");
  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();
  await expect(row).toContainText("已撤回");
  expect(errors.filter((text) => !text.includes("status of 403"))).toEqual([]);
});
