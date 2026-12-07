import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import { expect } from "@playwright/test";
import type { components } from "../../../packages/contracts/src/schema";
import { test } from "../private-test";
import { database, headers, seedCandidateSource, stage } from "./helpers";

type Observation = components["schemas"]["DividendObservationRecord"];
type SuggestionResult = components["schemas"]["SourceSuggestionResult"];

test("explicit source suggestions remain private review hints in the candidate form", async ({ page }) => {
  stage("SUGGESTIONS_SETUP");
  const password = `synthetic-source-suggestions-${randomUUID()}`;
  await page.goto("/");
  const bootstrap = execFileSync("uv", ["run", "spm-manage", "setup-token"], { encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] }).trim().split(": ").at(-1)!;
  await page.getByLabel(/初始化 token/).fill(bootstrap);
  await page.getByLabel(/設定密碼/).fill(password);
  await page.getByLabel("再次輸入密碼").fill(password);
  await page.getByRole("button", { name: "建立帳戶", exact: true }).click();
  await expect(page.getByText("已連線，資料庫已就緒")).toBeVisible();
  expect((await page.request.post("/api/v1/auth/reauth", { headers: await headers(page), data: { password } })).status()).toBe(200);
  const securityResponse = await page.request.post("/api/v1/securities", { headers: await headers(page), data: {
    exchange_code: "NASDAQ", display_ticker: "HINTS", name: "Synthetic source suggestions", quote_currency: "USD",
  } });
  expect(securityResponse.status()).toBe(201);
  const security = await securityResponse.json() as { id: string };
  stage("SUGGESTIONS_SEED");
  const { source: first, reason } = await seedCandidateSource(page, security.id);
  const citation = await page.request.post("/api/v1/providers/cited-observations", { headers: await headers(page), data: {
    operation: "DIVIDENDS", provider_id: "manual", security_id: security.id, provider_symbol: "CANDE2E.CITED",
    ex_date: "2026-11-03", event_type: "REGULAR", dps: "0.4", currency: null, source_currency: "EUR", adjustment_basis: "UNKNOWN",
    citation: { citation: "Synthetic second source", reason, url: null },
  } });
  expect(citation.status()).toBe(201);
  const created = await citation.json() as { observation_id: string };
  const sourceResponse = await page.request.get(`/api/v1/dividends/observations?security_id=${security.id}`);
  expect(sourceResponse.status()).toBe(200); expect(sourceResponse.headers()["cache-control"]).toBe("no-store");
  const sourcePage = await sourceResponse.json() as { items: Observation[] };
  const second = sourcePage.items.find(row => row.id === created.observation_id)!;
  expect(second.source_currency).toBe("EUR"); expect(second.currency).toBeNull();
  const before = database();

  stage("SUGGESTIONS_UI");
  await page.setViewportSize({ width: 360, height: 900 });
  await page.goto("/dividends");
  await page.getByRole("link", { name: "查看股息候選資料" }).click();
  await page.getByRole("button", { name: "新增股息候選" }).click();
  const sheet = page.getByRole("dialog", { name: "新增股息候選" });
  const form = sheet.getByRole("form", { name: "新增股息候選" });
  await expect(sheet.getByRole("button", { name: "關閉編輯" })).toBeFocused();
  await form.getByLabel("候選證券", { exact: true }).selectOption(security.id);
  await form.getByRole("button", { name: "瀏覽來源觀測" }).click();
  for (const source of [first, second]) {
    const card = form.getByRole("article", { name: `可選來源 ${source.id}` });
    await expect(card).toContainText(source.normalized_sha256);
    await card.getByRole("button", { name: "加入此來源" }).click();
  }
  await form.getByLabel("來源 1 關聯依據").fill("Synthetic explicit first-source reason.");
  await form.getByLabel("來源 2 關聯依據").fill("Synthetic explicit second-source reason.");
  const path = "/api/v1/dividends/observations/suggestions";
  const received = page.waitForResponse(response => new URL(response.url()).pathname === path && response.request().method() === "POST");
  const opener = form.getByRole("button", { name: "比較已列來源" });
  await opener.focus(); await page.keyboard.press("Enter");
  const response = await received;
  expect(response.status()).toBe(200); expect(response.headers()["cache-control"]).toBe("no-store");
  const expectedPins = [first, second].map(source => ({ observation_id: source.id, source_sha256: source.normalized_sha256 }))
    .sort((left, right) => left.observation_id < right.observation_id ? -1 : left.observation_id > right.observation_id ? 1 : 0);
  expect(response.request().postDataJSON()).toEqual({ security_id: security.id, sources: expectedPins });
  const actual = await response.json() as SuggestionResult;
  expect(actual.sources).toHaveLength(2); expect(actual.hints).toHaveLength(1);
  expect(actual.hints[0]!.reasons).toContain("POSSIBLE_DATE_MISMATCH");
  expect(actual.hints[0]!.reasons).toContain("DIFFERENT_REPORTED_DPS");
  expect(actual.sources.map(source => source.source_currency)).toContain("EUR");
  expect(actual.event_match_scope).toBe("NOT_ESTABLISHED");
  const panel = form.getByRole("region", { name: "來源比較提示" });
  await expect(panel).toContainText("來源幣別 EUR");
  await expect(panel).toContainText("除淨日相差不超過三天");
  await expect(panel).toContainText("每股金額不同");
  await expect(panel).toContainText("不會自動合併或建立事件");
  await expect(form.getByRole("button", { name: "收合來源比較" })).toBeFocused();
  await expect(form.getByLabel("來源 1 關聯依據")).toHaveValue("Synthetic explicit first-source reason.");
  await expect(form.getByLabel("來源 2 關聯依據")).toHaveValue("Synthetic explicit second-source reason.");
  await expect(form.getByLabel("候選每股金額（選填）")).toHaveValue("");
  await expect(form.getByLabel("候選股息幣別")).toHaveValue("");
  for (const width of [360, 768, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await page.emulateMedia({ colorScheme: width === 768 ? "dark" : "light", reducedMotion: "reduce" });
    const box = (await sheet.boundingBox())!;
    expect(box.x).toBeGreaterThanOrEqual(0); expect(box.x + box.width).toBeLessThanOrEqual(width);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    await expect(panel).toBeVisible();
  }
  expect(database()).toEqual(before);
  expect(await page.evaluate(() => localStorage.length + sessionStorage.length)).toBe(0);
  expect(await page.evaluate(() => caches.keys())).toEqual([]);

  stage("SUGGESTIONS_ABORT");
  await form.getByRole("button", { name: "收合來源比較" }).click();
  let release!: () => void; let arrived!: () => void;
  const held = new Promise<void>(resolve => { release = resolve; });
  const intercepted = new Promise<void>(resolve => { arrived = resolve; });
  const routePath = "**/api/v1/dividends/observations/suggestions";
  await page.route(routePath, async route => {
    arrived(); await held; await route.continue().catch(() => undefined);
  });
  try {
    await form.getByRole("button", { name: "比較已列來源" }).click(); await intercepted;
    await form.getByLabel("來源 2 原始雜湊").fill("f".repeat(64));
    await expect(panel).toHaveCount(0);
    await expect(form.getByRole("button", { name: "比較已列來源" })).toBeEnabled();
  } finally { release(); await page.unroute(routePath); }
  expect(database()).toEqual(before);
  const log = readFileSync(process.env.SPM_SUGGESTIONS_SERVER_LOG!, "utf8");
  expect(log).toContain("POST /api/v1/dividends/observations/suggestions");
  expect(log).not.toContain(bootstrap); expect(log).not.toContain(password);
  expect(log).not.toContain("private=synthetic-secret");
});
