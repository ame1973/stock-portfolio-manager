import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import { expect, request } from "@playwright/test";
import { test } from "../private-test";
import { database, headers, stage, type Event } from "./helpers";

test("recorded date calendar reads actual private pages without financial claims", async ({ page }) => {
  stage("TIMELINE_SETUP");
  const password = `synthetic-timeline-${randomUUID()}`;
  await page.goto("/");
  const bootstrap = execFileSync("uv", ["run", "spm-manage", "setup-token"], { encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] }).trim().split(": ").at(-1)!;
  await page.getByLabel(/初始化 token/).fill(bootstrap);
  await page.getByLabel(/設定密碼/).fill(password);
  await page.getByLabel("再次輸入密碼").fill(password);
  await page.getByRole("button", { name: "建立帳戶", exact: true }).click();
  await expect(page.getByText("已連線，資料庫已就緒")).toBeVisible();
  expect((await page.request.post("/api/v1/auth/reauth", { headers: await headers(page), data: { password } })).status()).toBe(200);
  const securityResponse = await page.request.post("/api/v1/securities", { headers: await headers(page), data: {
    exchange_code: "NASDAQ", display_ticker: "TIMELINE", name: "Synthetic timeline security", quote_currency: "USD",
  } });
  expect(securityResponse.status()).toBe(201);
  const security = await securityResponse.json() as { id: string };
  const events: Event[] = [];
  for (let day = 1; day <= 26; day++) {
    const response = await page.request.post("/api/v1/dividends/events", { headers: await headers(page), data: {
      security_id: security.id, event_type: "SPECIAL", ex_date: `2026-11-${String(day).padStart(2, "0")}`,
      pay_date: day === 3 ? "2026-12-03" : day === 4 ? "2026-11-18" : null,
      dps: day === 4 ? "92233720368.54775807" : "1", currency: "USD", adjustment_basis: "UNKNOWN",
      citation: "Synthetic timeline reference", source_url: null, reason: "Synthetic date navigation event.",
    } });
    expect(response.status()).toBe(201);
    events.push(await response.json() as Event);
  }
  const before = database();
  const timelinePath = "/api/v1/dividends/events/timeline";
  stage("TIMELINE_API");
  const anonymous = await request.newContext({ baseURL: process.env.SPM_E2E_BASE_URL });
  try {
    const denied = await anonymous.get(`${timelinePath}?date_basis=EX_DATE`);
    expect(denied.status()).toBe(401); expect(denied.headers()["cache-control"]).toBe("no-store");
  } finally { await anonymous.dispose(); }

  stage("TIMELINE_UI");
  for (const width of [360, 768, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await page.emulateMedia({ colorScheme: width === 768 ? "dark" : "light", reducedMotion: "reduce" });
    await page.goto("/dividends");
    const opener = page.getByRole("button", { name: "查看股息時間線" });
    await opener.focus(); await page.keyboard.press("Enter");
    const panel = page.getByRole("region", { name: "股息時間線" });
    const month = panel.getByLabel("時間線月份"); const basis = panel.getByLabel("時間線日期依據");
    expect((await month.boundingBox())?.height).toBeGreaterThanOrEqual(44);
    expect((await basis.boundingBox())?.height).toBeGreaterThanOrEqual(44);
    await month.fill("2026-11");
    await expect(panel.getByRole("table", { name: "2026-11 已記錄除淨日" })).toBeVisible();
    await expect(panel.getByRole("listitem")).toHaveCount(25);
    await expect(panel).toContainText("未知日期不列入");
    await expect(panel).toContainText("還有下一頁");
    await expect(panel.getByLabel("2026-11-26，本頁 1 筆")).toBeVisible();
    await expect(panel.getByLabel("2026-11-01，本頁 0 筆")).toBeVisible();
    if (width === 360) {
      const second = page.waitForResponse(response => {
        const url = new URL(response.url()); return url.pathname === timelinePath && url.searchParams.has("cursor");
      });
      await panel.getByRole("button", { name: "下一頁時間線" }).click();
      expect((await second).headers()["cache-control"]).toBe("no-store");
      await expect(panel.getByRole("listitem")).toHaveCount(1);
      await expect(panel.getByLabel("2026-11-01，本頁 1 筆")).toBeVisible();
      await panel.getByRole("button", { name: "上一頁時間線" }).click();
      await expect(panel.getByRole("listitem")).toHaveCount(25);
      const exactDay = page.waitForResponse(response => {
        const url = new URL(response.url()); return url.pathname === timelinePath && url.searchParams.get("date_basis") === "EX_DATE"
          && url.searchParams.get("from_date") === "2026-11-01" && url.searchParams.get("to_date") === "2026-11-01";
      });
      const firstDay = panel.getByRole("button", { name: /^2026-11-01，/ });
      const dayBox = await firstDay.boundingBox();
      expect(dayBox?.height).toBeGreaterThanOrEqual(44); expect(dayBox?.width).toBeGreaterThanOrEqual(44);
      await firstDay.focus(); await page.keyboard.press("Enter");
      expect((await exactDay).headers()["cache-control"]).toBe("no-store");
      await expect(panel.getByRole("listitem")).toHaveCount(1);
      await expect(panel).toContainText("除淨日 2026-11-01");
      await expect(firstDay).toBeFocused(); await expect(firstDay).toHaveAttribute("aria-pressed", "true");
      await expect(panel.getByLabel("2026-11-02，本頁未查詢")).toBeVisible();
      const monthAgain = page.waitForResponse(response => {
        const url = new URL(response.url()); return url.pathname === timelinePath && url.searchParams.get("date_basis") === "EX_DATE"
          && url.searchParams.get("from_date") === "2026-11-01" && url.searchParams.get("to_date") === "2026-11-30";
      });
      await page.keyboard.press("Enter");
      expect((await monthAgain).headers()["cache-control"]).toBe("no-store");
      await expect(panel.getByRole("listitem")).toHaveCount(25);
      await expect(firstDay).toBeFocused(); await expect(firstDay).toHaveAttribute("aria-pressed", "false");
    }
    const selected = page.waitForResponse(response => {
      const url = new URL(response.url()); return url.pathname === timelinePath && url.searchParams.get("date_basis") === "PAY_DATE";
    });
    await basis.selectOption("PAY_DATE");
    expect((await selected).headers()["cache-control"]).toBe("no-store");
    await expect(panel.getByRole("table", { name: "2026-11 已記錄付款日" })).toBeVisible();
    await expect(panel.getByLabel("2026-11-18，本頁 1 筆")).toBeVisible();
    await expect(panel.getByRole("listitem")).toHaveCount(1);
    await expect(panel).toContainText("92233720368.54775807");
    if (width === 360) {
      const exactPayDay = page.waitForResponse(response => {
        const url = new URL(response.url()); return url.pathname === timelinePath && url.searchParams.get("date_basis") === "PAY_DATE"
          && url.searchParams.get("from_date") === "2026-11-18" && url.searchParams.get("to_date") === "2026-11-18";
      });
      await panel.getByRole("button", { name: "2026-11-18，本頁 1 筆" }).click();
      expect((await exactPayDay).headers()["cache-control"]).toBe("no-store");
      await expect(panel.getByRole("listitem")).toHaveCount(1);
      await expect(panel.getByLabel("2026-11-03，本頁未查詢")).toBeVisible();
    }
    await expect(panel).toContainText("不代表付款、收入或持倉資格");
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    const eventRead = page.waitForResponse(response => {
      const url = new URL(response.url()); return url.pathname === "/api/v1/dividends/events" && url.searchParams.get("q") === events[3]!.id;
    });
    await panel.getByRole("button", { name: "查看此時間線事件" }).click();
    expect((await eventRead).status()).toBe(200);
    await expect(panel).toHaveCount(0);
    await expect(page.getByRole("heading", { name: "股息事件", level: 1 })).toBeFocused();
  }
  expect(database()).toEqual(before);
  expect(await page.evaluate(() => localStorage.length + sessionStorage.length)).toBe(0);
  expect(await page.evaluate(() => caches.keys())).toEqual([]);
  const log = readFileSync(process.env.SPM_TIMELINE_SERVER_LOG!, "utf8");
  expect(log).toContain("GET /api/v1/dividends/events/timeline");
  expect(log).not.toContain(bootstrap);
  expect(log).not.toContain(password);
});
