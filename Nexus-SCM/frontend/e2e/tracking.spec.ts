import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P33");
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

test("运输地图页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "计划员");
  await page.goto("/p/33");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("运输地图 TRACKING");
  await expect(page.getByRole("button", { name: "查看运单 SHP-P33-04 第1段" })).toBeVisible();
  await expect(page.getByLabel("运输路线地图")).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `tracking-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("运输地图：实际/计划轨迹、定位过期不虚构位置、无信号断点、无定位与节点时间线", async ({
  page,
}) => {
  const errors = collectConsoleErrors(page);
  await login(page, "计划员");
  await page.goto("/p/33");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("运输地图 TRACKING");

  // 列表状态区分
  const staleRow = page.getByRole("button", { name: "查看运单 SHP-P33-01 第1段" });
  await expect(staleRow).toContainText("定位过期");
  await expect(staleRow).toContainText("最后定位 SITE-HZ");
  await expect(
    page.getByRole("button", { name: "查看运单 SHP-P33-02 第1段" }),
  ).toContainText("无信号断点");
  await expect(
    page.getByRole("button", { name: "查看运单 SHP-P33-03 第1段" }),
  ).toContainText("已到达");
  const noPositionRow = page.getByRole("button", { name: "查看运单 SHP-P33-05 第1段" });
  await expect(noPositionRow).toContainText("无定位");
  await expect(noPositionRow).toContainText("仅计划线路");

  // 定位过期：只显示最后定位及时间，不虚构当前位置
  await staleRow.focus();
  await staleRow.press("Enter");
  const staleDrawer = page.getByRole("dialog", { name: /运单时间线 SHP-P33-01 第1段/ });
  await expect(staleDrawer).toBeVisible();
  await expect(staleDrawer).toContainText("轨迹过期：仅显示最后定位及时间，不虚构当前位置");
  await expect(staleDrawer).toContainText("180 分钟");
  await expect(staleDrawer.getByLabel("运单里程碑表")).toContainText("SITE-HZ");
  await expect(staleDrawer.getByLabel("运单里程碑表")).toContainText("WH-SUZHOU");
  await page.keyboard.press("Escape");
  await expect(staleDrawer).toBeHidden();

  // 定位断点：明确标示无信号区间
  const gapRow = page.getByRole("button", { name: "查看运单 SHP-P33-02 第1段" });
  await gapRow.focus();
  await gapRow.press("Enter");
  const gapDrawer = page.getByRole("dialog", { name: /运单时间线 SHP-P33-02 第1段/ });
  await expect(gapDrawer).toBeVisible();
  await expect(gapDrawer).toContainText("定位断点：存在 1 段无信号区间");
  await expect(gapDrawer.getByLabel("无信号区间表")).toContainText("序号断点");
  await expect(gapDrawer.getByLabel("无信号区间表")).toContainText("无信号间断 350 分钟");
  await page.keyboard.press("Escape");
  await expect(gapDrawer).toBeHidden();

  // 无定位：仅计划线路，不虚构当前位置
  await noPositionRow.focus();
  await noPositionRow.press("Enter");
  const noPositionDrawer = page.getByRole("dialog", { name: /运单时间线 SHP-P33-05 第1段/ });
  await expect(noPositionDrawer).toBeVisible();
  await expect(noPositionDrawer).toContainText("无定位状态：仅显示计划线路，不虚构当前位置");
  await expect(noPositionDrawer.getByLabel("运单里程碑表")).toContainText("不虚构当前位置");
  await expect(noPositionDrawer).toContainText("无固定位置");
  await page.keyboard.press("Escape");
  await expect(noPositionDrawer).toBeHidden();

  // 点击地图运输节点进入相应运单时间线
  await page.getByRole("button", { name: "查看节点 SITE-HZ 运单时间线" }).click();
  const nodeDrawer = page.getByRole("dialog", { name: /运单时间线 SHP-P33-03 第1段/ });
  await expect(nodeDrawer).toBeVisible();
  await expect(nodeDrawer).toContainText("已实际到达（状态不回退）");
  await page.keyboard.press("Escape");
  await expect(nodeDrawer).toBeHidden();

  // 选择运输路线过滤
  await page.locator("#tracking-route").click();
  await page.getByTitle("SHP-P33-02 · 中通模拟", { exact: true }).last().click();
  await page.locator('form[role="search"] button[type="submit"]').click();
  await expect(page.getByRole("button", { name: "查看运单 SHP-P33-02 第1段" })).toBeVisible();
  await expect(page.getByRole("button", { name: "查看运单 SHP-P33-01 第1段" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "查看运单 SHP-P33-05 第1段" })).toHaveCount(0);
  expect(errors).toEqual([]);
});
