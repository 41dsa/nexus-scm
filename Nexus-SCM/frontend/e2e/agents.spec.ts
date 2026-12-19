import { mkdirSync } from "node:fs";
import path from "node:path";
import { expect, test, type Page } from "@playwright/test";

const screenshotDir = path.resolve(process.cwd(), "../docs/evidence/P44");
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

test("智能体管理页三种宽度无横向溢出并保存截图", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/44");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("智能体管理 AGENTS");
  await expect(page.getByRole("button", { name: "查看智能体 缺料分析智能体" })).toBeVisible();
  await expect(page.getByRole("button", { name: "查看智能体 订单延期巡检智能体" })).toBeVisible();

  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({ width, height: width === 390 ? 844 : 900 });
    await page.waitForTimeout(250);
    const overflow = await page.evaluate(() => ({
      scrollWidth: document.documentElement.scrollWidth,
      innerWidth: window.innerWidth,
    }));
    expect(overflow.scrollWidth, `width=${width}`).toBeLessThanOrEqual(overflow.innerWidth);
    await page.screenshot({ path: path.join(screenshotDir, `agents-${width}.png`), fullPage: true });
  }
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(page.locator(".ns-mobile-card").first()).toBeVisible();
  expect(errors).toEqual([]);
});

test("智能体管理：目录职责、失败趋势与费用、手动运行、停用与新任务阻断", async ({ page }) => {
  const errors = collectConsoleErrors(page);
  await login(page, "系统管理员");
  await page.goto("/p/44");
  await expect(page.getByRole("heading", { level: 1 })).toHaveText("智能体管理 AGENTS");

  const activeRow = page.getByRole("button", { name: "查看智能体 缺料分析智能体" });
  await expect(activeRow).toBeVisible();
  await expect(activeRow).toContainText("每日检查库存覆盖并识别缺料风险");
  await expect(activeRow).toContainText("运行中");
  const pausedRow = page.getByRole("button", { name: "查看智能体 订单延期巡检智能体" });
  await expect(pausedRow).toBeVisible();
  await expect(pausedRow).toContainText("已停用");

  await activeRow.focus();
  await activeRow.press("Enter");
  const drawer = page.getByRole("dialog", { name: "智能体 缺料分析智能体" });
  await expect(drawer).toBeVisible();
  await expect(drawer).toContainText("每日检查库存覆盖并识别缺料风险");
  await expect(drawer).toContainText("华东工厂");
  await expect(drawer).toContainText("inventory_overview");
  await expect(drawer).toContainText("task_overview");
  await expect(drawer).toContainText("失败趋势与运行记录");
  await expect(drawer).toContainText("失败率");
  await expect(drawer.getByLabel("最近运行记录表")).toContainText("成功");
  await expect(drawer.getByLabel("最近运行记录表")).toContainText("失败");

  const statsLocator = drawer.getByText(/共 \d+ 次 · 成功 \d+ 次/);
  const beforeText = await statsLocator.innerText();
  const beforeMatch = beforeText.match(/共 (\d+) 次 · 成功 (\d+) 次/);
  expect(beforeMatch).not.toBeNull();
  const runsBefore = Number(beforeMatch?.[1] ?? "0");
  const successBefore = Number(beforeMatch?.[2] ?? "0");

  // 手动运行：只调用授权只读工具并刷新成功数与运行记录
  await drawer.getByRole("button", { name: /手动运行/ }).click();
  await expect(drawer).toContainText(`共 ${runsBefore + 1} 次 · 成功 ${successBefore + 1} 次`);
  await expect(drawer.getByLabel("最近运行记录表").locator(".ant-table-row").first()).toContainText(
    "成功",
  );

  // 停用：确认影响提示并填写原因
  await drawer.getByRole("button", { name: "停用智能体" }).click();
  const modal = page.getByRole("dialog", { name: "停用智能体" });
  await expect(modal).toBeVisible();
  await expect(modal).toContainText("执行中的运行与已发动作不会被删除");
  await modal.getByLabel("停用原因").fill("E2E 验证停用：等待人工复核");
  await page.keyboard.press("Escape");
  await expect(modal).toBeHidden();
  await drawer.getByRole("button", { name: "停用智能体" }).click();
  const modal2 = page.getByRole("dialog", { name: "停用智能体" });
  await modal2.getByLabel("停用原因").fill("E2E 验证停用：等待人工复核");
  await modal2.getByRole("button", { name: "确认停用" }).click();
  await expect(modal2).toBeHidden();
  await expect(drawer).toContainText("智能体已停用");
  await expect(drawer).toContainText("E2E 验证停用：等待人工复核");
  await expect(drawer).toContainText("在途运行与已发动作保留对账");
  await expect(drawer.getByRole("button", { name: /手动运行/ })).toHaveCount(0);
  await page.keyboard.press("Escape");
  await expect(drawer).toBeHidden();
  await expect(activeRow).toContainText("已停用");

  // 已停用智能体的详情不再提供手动运行入口
  await activeRow.focus();
  await activeRow.press("Enter");
  const pausedDrawer = page.getByRole("dialog", { name: "智能体 缺料分析智能体" });
  await expect(pausedDrawer).toContainText("智能体已停用");
  await expect(pausedDrawer.getByRole("button", { name: /手动运行/ })).toHaveCount(0);
  await page.keyboard.press("Escape");
  expect(errors).toEqual([]);
});
