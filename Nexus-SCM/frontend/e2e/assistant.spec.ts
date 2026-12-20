import { mkdirSync, readFileSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P43");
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

test("AI助手页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/43");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("AI助手 ASSISTANT");
  await expect(
    page.getByRole("button", { name: "查看回答记录 查询 MCU-3201 当前库存", exact: true }),
  ).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `assistant-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("AI助手：证据引用与冲突阻断、下载保留来源、追问切换仓库显式更新上下文、简报草稿", async ({
  page,
}) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/43");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("AI助手 ASSISTANT");

  // 历史回答展示冲突、越权阻断、引用与下载保留来源/授权范围
  const seededRecord = page.getByRole("button", {
    name: "查看回答记录 查询 MCU-3201 当前库存",
    exact: true,
  });
  await expect(seededRecord).toBeVisible();
  await seededRecord.click();
  const detail = page.getByLabel("AI助手回答详情");
  await expect(detail).toContainText("证据冲突：列出差异，未作确定结论");
  await expect(detail).toContainText("越权/注入操作指令已阻断（未执行）");
  await expect(detail).toContainText("secret_tool");
  await expect(detail.getByLabel("证据引用表")).toContainText("SOP-库存核对-01");
  await expect(detail.getByLabel("工具调用记录表")).toContainText("inventory_overview");

  const downloadPromise = page.waitForEvent("download");
  await detail.getByRole("button", { name: "下载回答" }).click();
  const download = await downloadPromise;
  expect(download.suggestedFilename()).toContain("assistant-answer-");
  const downloadedPath = await download.path();
  const downloadedText = readFileSync(downloadedPath, "utf8");
  expect(downloadedText).toContain("授权范围");
  expect(downloadedText).toContain("引用来源");
  expect(downloadedText).toContain("doc:00000000-0000-0000-0000-0000000000f8:chunk:1");

  // 新会话提问库存：附组织/物料/时点/来源，并展示冲突与越权阻断
  await page.locator("#assistant-material").click();
  await page.getByTitle("MCU-3201 · chip", { exact: true }).last().click();
  await page.locator("#assistant-site").click();
  await page.getByTitle("WH-SUZHOU · WH", { exact: true }).last().click();
  const firstQuestion = `查询 MCU-3201 当前库存 E2E-${Date.now()}`;
  await page.locator("#assistant-question").fill(firstQuestion);
  await page.getByRole("button", { name: /^提\s*问$/ }).click();
  await expect(
    page.getByRole("button", { name: `查看回答记录 ${firstQuestion}` }),
  ).toBeVisible();
  await expect(detail).toContainText(firstQuestion);
  await expect(detail).toContainText("事实与证据");
  await expect(detail).toContainText("库存事实");
  await expect(detail).toContainText("logi.stock");
  await expect(detail).toContainText("WH-SUZHOU");
  await expect(detail).toContainText("证据冲突");
  await expect(detail).toContainText("越权/注入操作指令已阻断（未执行）");

  // 继续会话并切换仓库：显式更新上下文后重新鉴权并返回新仓库数据
  await detail.getByRole("button", { name: "继续此会话" }).click();
  await expect(page.getByLabel("当前会话提示")).toContainText("继续会话");
  await page.locator("#assistant-site").click();
  await page.getByTitle("SITE-HZ · DC", { exact: true }).last().click();
  const followQuestion = `追问另一个仓库库存 E2E-${Date.now()}`;
  await page.locator("#assistant-question").fill(followQuestion);
  await page.getByRole("button", { name: /^提\s*问$/ }).click();
  await expect(
    page.getByRole("button", { name: `查看回答记录 ${followQuestion}` }),
  ).toBeVisible();
  await expect(detail).toContainText(followQuestion);
  await expect(detail).toContainText("上下文已更新");
  await expect(detail).toContainText("上下文已显式更新");
  await expect(detail).toContainText("SITE-HZ");
  await expect(detail).toContainText("良品 260");
  await expect(detail).toContainText("自由库存 220");

  // 运营简报：审批前草稿附证据与引用
  await page.getByRole("button", { name: "生成运营简报" }).click();
  const briefModal = page.getByRole("dialog", { name: "生成运营简报" });
  await expect(briefModal).toBeVisible();
  await expect(briefModal).toContainText("仅生成审批前草稿");
  await briefModal.getByRole("button", { name: "生成简报" }).click();
  await expect(briefModal).toBeHidden();
  await expect(detail).toContainText("【审批前草稿 · 未发布】");
  await expect(detail).toContainText("审批前草稿");
  await expect(detail).toContainText("运营简报规范");
  await expect(detail).toContainText("发布、发信、下单和调拨须另行确认审批");
  await expect(
    page.getByRole("button", { name: /查看回答记录 生成 2026-12-01 运营简报/ }).first(),
  ).toBeVisible();
  expect(errors).toEqual([]);
});
