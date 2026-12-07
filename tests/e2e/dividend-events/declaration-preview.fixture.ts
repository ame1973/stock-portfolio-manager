import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";
import { expect, request } from "@playwright/test";
import type { components } from "../../../packages/contracts/src/schema";
import { test } from "../private-test";
import { database, headers, seedCandidateSource, stage, type Event } from "./helpers";

type Preview = components["schemas"]["DeclarationPreviewResult"];

test("cited declaration comparison stays temporary and private", async ({ page }) => {
  stage("DECLARATION_SETUP");
  const password = `synthetic-declaration-${randomUUID()}`;
  await page.goto("/");
  const bootstrap = execFileSync("uv", ["run", "spm-manage", "setup-token"], { encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] }).trim().split(": ").at(-1)!;
  await page.getByLabel(/初始化 token/).fill(bootstrap);
  await page.getByLabel(/設定密碼/).fill(password);
  await page.getByLabel("再次輸入密碼").fill(password);
  await page.getByRole("button", { name: "建立帳戶", exact: true }).click();
  await expect(page.getByText("已連線，資料庫已就緒")).toBeVisible();
  expect((await page.request.post("/api/v1/auth/reauth", { headers: await headers(page), data: { password } })).status()).toBe(200);
  const securityResponse = await page.request.post("/api/v1/securities", { headers: await headers(page), data: {
    exchange_code: "NASDAQ", display_ticker: "DECLARE", name: "Synthetic declaration security", quote_currency: "USD",
  } });
  expect(securityResponse.status()).toBe(201);
  const security = await securityResponse.json() as { id: string };
  const { source } = await seedCandidateSource(page, security.id);
  const eventResponse = await page.request.post("/api/v1/dividends/events", { headers: await headers(page), data: {
    security_id: security.id, event_type: "SPECIAL", ex_date: "2026-11-03", dps: "1", currency: "USD",
    adjustment_basis: "UNKNOWN", citation: "Synthetic event reference", source_url: null, reason: "Synthetic declaration preview event.",
  } });
  expect(eventResponse.status()).toBe(201);
  const event = await eventResponse.json() as Event;
  const before = database();
  const path = `/api/v1/dividends/events/${event.id}/declaration-preview`;
  const anonymous = await request.newContext({ baseURL: process.env.SPM_E2E_BASE_URL });
  try {
    const denied = await anonymous.post(path, { headers: { Origin: process.env.SPM_E2E_BASE_URL!, "X-CSRF-Token": "synthetic-anonymous",
      "Idempotency-Key": randomUUID(), "If-Match": `"${event.version}"` }, data: {
      event_id: event.id, revision_id: event.current_revision_id, revision_no: event.version, claims: [],
    } });
    expect(denied.status()).toBe(401); expect(denied.headers()["cache-control"]).toBe("no-store");
  } finally { await anonymous.dispose(); }

  stage("DECLARATION_UI");
  let sent = 0;
  page.on("request", entry => { if (new URL(entry.url()).pathname === path && entry.method() === "POST") sent++; });
  await page.setViewportSize({ width: 360, height: 900 });
  await page.goto("/dividends");
  await page.getByRole("button", { name: "查看事件與拒絕狀態" }).click();
  const opener = page.getByRole("button", { name: "比較宣告與估算" });
  await opener.focus(); await page.keyboard.press("Enter");
  const panel = page.getByRole("region", { name: "宣告與估算比較面板" });
  await expect(panel.getByRole("heading", { name: "宣告與估算比較" })).toBeFocused();
  const form = panel.getByRole("form", { name: "宣告與估算比較" });
  await expect(form).toBeVisible(); expect(sent).toBe(0);
  await form.getByRole("button", { name: "新增引用解讀" }).click();
  await form.getByLabel("引用 1 類型").selectOption("DECLARED");
  await form.getByLabel("引用 1 參考").fill("Synthetic reviewed declaration");
  await form.getByLabel("引用 1 解讀依據").fill("Synthetic explicit declaration interpretation.");
  await form.getByLabel("引用 1 網址（選填）").fill("https://example.test/doc?private=synthetic-secret#page");
  await form.getByLabel("引用 1 來源識別碼（選填）").fill(source.id);
  await form.getByLabel("引用 1 原始來源雜湊（選填）").fill(source.normalized_sha256);
  await form.getByRole("button", { name: "新增引用解讀" }).click();
  await form.getByLabel("引用 2 類型").selectOption("ESTIMATED");
  await form.getByLabel("引用 2 參考").fill("Synthetic reviewed estimate");
  await form.getByLabel("引用 2 解讀依據").fill("Synthetic explicit estimate interpretation.");
  expect(sent).toBe(0);
  const received = page.waitForResponse(response => new URL(response.url()).pathname === path && response.request().method() === "POST");
  const submit = form.getByRole("button", { name: "比較已輸入解讀" });
  await submit.focus(); await page.keyboard.press("Enter");
  const response = await received;
  expect(response.status()).toBe(200); expect(response.headers()["cache-control"]).toBe("no-store");
  expect(response.request().headers()["if-match"]).toBe(`"${event.version}"`);
  const sentBody = response.request().postDataJSON() as components["schemas"]["DeclarationInput"];
  expect(sentBody.event_id).toBe(event.id); expect(sentBody.revision_id).toBe(event.current_revision_id);
  expect(sentBody.revision_no).toBe(event.version); expect(sentBody.claims).toHaveLength(2);
  expect(sentBody.claims.find(item => item.kind === "DECLARED")?.source).toEqual({ observation_id: source.id, source_sha256: source.normalized_sha256 });
  const actual = await response.json() as Preview;
  expect(actual.state).toBe("CONFLICT"); expect(actual.scope).toBe("CITED_INPUT_ONLY");
  expect(actual.source_link_scope).toBe("NOT_ESTABLISHED"); expect(actual.payment_scope).toBe("NOT_ESTABLISHED");
  expect(actual.claims.find(item => item.kind === "DECLARED")?.citation).toMatchObject({ url: null, url_withheld: true });
  const result = form.getByRole("region", { name: "暫時宣告比較結果" });
  await expect(result).toContainText("所選解讀互相矛盾");
  await expect(result).toContainText("沒有儲存"); await expect(result).toContainText("網址含查詢或片段，未回傳");
  await expect(submit).toBeFocused();
  for (const width of [360, 768, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    await page.emulateMedia({ colorScheme: width === 768 ? "dark" : "light", reducedMotion: "reduce" });
    await expect(result).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  }
  expect(database()).toEqual(before);
  expect(await page.evaluate(() => localStorage.length + sessionStorage.length)).toBe(0);
  expect(await page.evaluate(() => caches.keys())).toEqual([]);

  stage("DECLARATION_ABORT");
  let release!: () => void; let arrived!: () => void;
  const held = new Promise<void>(resolve => { release = resolve; });
  const intercepted = new Promise<void>(resolve => { arrived = resolve; });
  const routePath = "**/api/v1/dividends/events/*/declaration-preview";
  await page.route(routePath, async route => { arrived(); await held; await route.continue().catch(() => undefined); });
  try {
    await result.getByRole("button", { name: "重新比較解讀" }).click(); await intercepted;
    await form.getByLabel("引用 2 解讀依據").fill("Updated synthetic estimate interpretation.");
    await expect(result).toHaveCount(0);
  } finally { release(); await page.unroute(routePath); }
  await panel.getByRole("button", { name: "取消宣告比較" }).click();
  await expect(form).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "股息事件", level: 1 })).toBeFocused();
  expect(database()).toEqual(before);
  const log = readFileSync(process.env.SPM_DECLARATION_SERVER_LOG!, "utf8");
  expect(log).toContain("/declaration-preview");
  expect(log).not.toContain(bootstrap); expect(log).not.toContain(password);
  expect(log).not.toContain("private=synthetic-secret"); expect(log).not.toContain("Synthetic reviewed declaration");
});
