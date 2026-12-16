import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { writeFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { expect, request, type Page } from "@playwright/test";
import type { components } from "../../../packages/contracts/src/schema";
import { test } from "../private-test";

type Holding = components["schemas"]["PortfolioSecurityHoldings"];
const origin = process.env.SPM_E2E_BASE_URL!;
const cli = fileURLToPath(new URL("../../../.venv/bin/spm-manage", import.meta.url));
function stage(value: string) { writeFileSync(join(process.env.SPM_E2E_CREDENTIAL_ROOT!, "stage"), value); }
async function headers(page: Page) {
  const csrf = await (await page.request.get("/api/v1/auth/csrf")).json() as { csrf_token: string };
  return { Origin: origin, "X-CSRF-Token": csrf.csrf_token, "Idempotency-Key": randomUUID() };
}
async function create(page: Page, path: string, data: Record<string, unknown>) {
  const response = await page.request.post(`/api/v1/${path}`, { headers: await headers(page), data });
  expect(response.status()).toBe(201);
  return await response.json() as { id: string; status?: string };
}

test("real recorded trades reach the responsive private holdings browser", async ({ page }) => {
  stage("SETUP");
  const password = `synthetic-holdings-${randomUUID()}`;
  await page.goto("/");
  const bootstrap = execFileSync(cli, ["setup-token"], { encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] }).trim().split(": ").at(-1)!;
  await page.getByLabel(/初始化 token/).fill(bootstrap);
  await page.getByLabel(/設定密碼/).fill(password);
  await page.getByLabel("再次輸入密碼").fill(password);
  await page.getByRole("button", { name: "建立帳戶", exact: true }).click();
  await expect(page.getByText("已連線，資料庫已就緒")).toBeVisible();

  stage("SEED");
  const portfolio = await create(page, "portfolios", { name: "Synthetic holdings portfolio" });
  const broker = await create(page, "brokers", { name: "Synthetic holdings broker" });
  const source = await create(page, "accounts", { portfolio_id: portfolio.id, broker_id: broker.id, name: "Synthetic source account", default_currency: "USD" });
  const target = await create(page, "accounts", { portfolio_id: portfolio.id, broker_id: broker.id, name: "Synthetic second account", default_currency: "USD" });
  const security = await create(page, "securities", { exchange_code: "NASDAQ", display_ticker: "HOLDSYN", name: "Synthetic holdings security", quote_currency: "USD", identifier_effective_from: "2020-01-01" });
  const futureSecurity = await create(page, "securities", { exchange_code: "NASDAQ", display_ticker: "DRAFTSYN", name: "Synthetic future-only security", quote_currency: "USD", identifier_effective_from: "2020-01-01" });
  const unused = await create(page, "securities", { exchange_code: "NASDAQ", display_ticker: "UNUSEDSYN", name: "Synthetic unused security", quote_currency: "USD", identifier_effective_from: "2020-01-01" });
  const common = { portfolio_id: portfolio.id, security_id: security.id, currency: "USD", fx_rate_hkd: "7.8", tax: "0" };
  await create(page, "trades", { ...common, account_id: source.id, side: "BUY", trade_date: "2026-01-01", quantity: "10", price: "100", fee: "1" });
  await create(page, "trades", { ...common, account_id: source.id, side: "SELL", trade_date: "2026-01-02", quantity: "4", price: "120", fee: "2" });
  await create(page, "trades", { ...common, account_id: target.id, side: "BUY", trade_date: "2026-01-02", quantity: "3", price: "40", fee: "0" });
  const draft = await create(page, "trades", { ...common, account_id: source.id, side: "BUY", trade_date: "2050-01-01", quantity: "99", price: "1", fee: "0", fx_rate_hkd: null });
  expect(draft.status).toBe("DRAFT_SCHEDULED");
  const futureOnly = await create(page, "trades", { ...common, security_id: futureSecurity.id, account_id: source.id, side: "BUY", trade_date: "2050-01-01", quantity: "2", price: "1", fee: "0", fx_rate_hkd: null });
  expect(futureOnly.status).toBe("DRAFT_SCHEDULED");
  const references = await page.request.get(`/api/v1/portfolios/${portfolio.id}/recorded-securities`);
  expect(references.status()).toBe(200); expect(references.headers()["cache-control"]).toBe("no-store");
  const listed = await references.json() as components["schemas"]["PortfolioSecurityReferences"];
  expect(listed.items.map(item => item.security_id).sort()).toEqual([security.id, futureSecurity.id].sort());
  expect(listed.items.map(item => item.security_id)).not.toContain(unused.id);
  expect(listed.current_position).toBe("NOT_ESTABLISHED");
  const endpoint = `/api/v1/portfolios/${portfolio.id}/securities/${security.id}/holdings`;
  const server = await page.request.get(`${endpoint}?as_of=2026-01-05`);
  expect(server.status()).toBe(200); expect(server.headers()["cache-control"]).toBe("no-store");
  const recorded = await server.json() as Holding;
  const first = recorded.items.find(item => item.account_id === source.id)!;
  const second = recorded.items.find(item => item.account_id === target.id)!;
  expect(first.quantity).toBe("6.00000000");
  expect(first.cost_hkd).toMatch(/^4684\.68[0]*$/); expect(first.realized_hkd).toMatch(/^605\.28[0]*$/);
  expect(second.quantity).toBe("3.00000000"); expect(second.cost_hkd).toMatch(/^936(\.0+)?$/);
  expect(recorded.history_completeness).toBe("UNVERIFIED");
  const anonymous = await request.newContext({ baseURL: origin });
  try {
    expect((await anonymous.get(endpoint)).status()).toBe(401);
    const deniedReferences = await anonymous.get(`/api/v1/portfolios/${portfolio.id}/recorded-securities`);
    expect(deniedReferences.status()).toBe(401); expect(deniedReferences.headers()["cache-control"]).toBe("no-store");
  } finally { await anonymous.dispose(); }

  stage("RESPONSIVE");
  for (const width of [360, 768, 1440]) {
    stage(`VIEW_${width}_NAV`);
    await page.setViewportSize({ width, height: 900 });
    await page.emulateMedia({ colorScheme: width === 768 ? "dark" : "light", reducedMotion: "reduce" });
    await page.goto("/portfolio");
    await expect(page.getByRole("heading", { name: "已記錄持倉" })).toBeVisible();
    await expect(page.getByLabel("持倉組合", { exact: true })).toBeEnabled();
    await expect(page.getByLabel("持倉證券", { exact: true })).toBeEnabled();
    if (width === 360) {
      await page.getByLabel("搜尋持倉組合").focus();
      await page.keyboard.press("Tab");
      await expect(page.getByLabel("持倉組合", { exact: true })).toBeFocused();
      expect(await page.getByLabel("持倉組合", { exact: true }).evaluate(element => getComputedStyle(element).outlineWidth)).toBe("2px");
      const nav = page.getByRole("navigation", { name: "手機主要導覽" });
      for (const link of await nav.getByRole("link").all()) {
        const bounds = await link.boundingBox();
        expect(bounds?.width).toBeGreaterThanOrEqual(44); expect(bounds?.height).toBeGreaterThanOrEqual(44);
      }
    }
    stage(`VIEW_${width}_SELECT`);
    await page.getByLabel("持倉組合", { exact: true }).selectOption(portfolio.id);
    const list = page.getByRole("region", { name: "組合涉及的證券" });
    await expect(list).toContainText("清單不是目前持倉");
    await expect(list.getByRole("button", { name: "查看 DRAFTSYN / NASDAQ 的已記錄持倉" })).toBeVisible();
    await expect(list.getByRole("button", { name: "查看 UNUSEDSYN / NASDAQ 的已記錄持倉" })).toHaveCount(0);
    if (width === 360) {
      await list.getByRole("button", { name: "查看 DRAFTSYN / NASDAQ 的已記錄持倉" }).click();
      await expect(page.getByText(/此範圍沒有已記錄的生效交易或轉倉/)).toBeVisible();
    }
    await list.getByRole("button", { name: "查看 HOLDSYN / NASDAQ 的已記錄持倉" }).click();
    await expect(page.getByLabel("持倉證券", { exact: true })).toHaveValue(security.id);
    await page.getByLabel("持倉生效日（留空使用市場今日）").fill("2026-01-05");
    await expect(page.getByText("有效日期：2026-01-05；已記錄歷史的完整性未驗證。")).toBeVisible();
    await expect(page.getByText(/帳簿完整性未驗證；此處沒有市價/)).toBeVisible();
    stage(`VIEW_${width}_VALUES`);
    if (width < 1024) {
      const card = page.getByRole("article", { name: "帳戶持倉明細" }).filter({ hasText: "Synthetic source account" });
      await expect(card.getByText(first.quantity!, { exact: true })).toBeVisible();
      await expect(card.getByText(`HKD ${first.cost_hkd}`, { exact: true })).toBeVisible();
      await expect(card.getByText(`HKD ${first.realized_hkd}`, { exact: true })).toBeVisible();
      await expect(page.getByRole("article", { name: "帳戶持倉明細" }).filter({ hasText: "Synthetic second account" }).getByText(second.quantity!, { exact: true })).toBeVisible();
      await expect(page.getByRole("navigation", { name: "手機主要導覽" }).getByRole("link", { name: "已記錄持倉" })).toBeVisible();
    } else {
      const table = page.getByRole("region", { name: "帳戶持倉伺服器分頁表格" });
      await expect(table).toContainText(first.quantity!); await expect(table).toContainText(first.cost_hkd!);
      const row = table.getByRole("row").filter({ hasText: "Synthetic source account" });
      await row.getByRole("button", { name: "查看原值與操作" }).click();
      await expect(table.getByRole("article", { name: "帳戶持倉明細" }).getByText(`HKD ${first.realized_hkd}`, { exact: true })).toBeVisible();
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    expect((await page.getByLabel("持倉證券", { exact: true }).boundingBox())?.height).toBeGreaterThanOrEqual(44);
    expect(await page.evaluate(() => localStorage.length + sessionStorage.length)).toBe(0);
  }

  stage("FAILURE");
  const pattern = "**/api/v1/portfolios/*/securities/*/holdings*";
  await page.route(pattern, route => route.fulfill({ status: 503, contentType: "application/json", headers: { "Cache-Control": "no-store" }, body: JSON.stringify({ code: "HOLDINGS_UNAVAILABLE", message: "Synthetic failure", request_id: "test", details: {} }) }));
  await page.getByRole("button", { name: "從第一頁重新讀取" }).click();
  await expect(page.getByRole("alert")).toContainText("無法安全讀取");
  await expect(page.getByText(first.quantity!, { exact: true })).toHaveCount(0);
  await page.unroute(pattern);
  await page.getByRole("button", { name: "重試讀取持倉" }).click();
  await expect(page.getByRole("region", { name: "帳戶持倉伺服器分頁表格" })).toContainText(first.quantity!);

  stage("REVIEW");
  await create(page, "corporate-actions", { security_id: security.id, action_type: "MERGER", effective_date: "2026-01-03", status: "NEEDS_REVIEW", reason: "Synthetic unallocated merger terms" });
  await page.getByRole("button", { name: "從第一頁重新讀取" }).click();
  await expect(page.getByRole("alert")).toContainText("此證券的持倉需要覆核");
  await expect(page.getByText(first.quantity!, { exact: true })).toHaveCount(0);
  await expect(page.getByText(first.cost_hkd!, { exact: true })).toHaveCount(0);
  expect(await page.evaluate(() => localStorage.length + sessionStorage.length)).toBe(0);
  expect(await page.evaluate(() => caches.keys())).toEqual([]);
  await page.getByRole("button", { name: "登出" }).click();
  await expect(page.getByRole("button", { name: "登入" })).toBeVisible();
  expect((await page.request.get(endpoint)).status()).toBe(401);
  expect((await page.request.get(`/api/v1/portfolios/${portfolio.id}/recorded-securities`)).status()).toBe(401);
});
