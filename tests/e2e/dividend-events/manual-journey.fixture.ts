import { execFileSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import { writeFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { expect, type Page } from "@playwright/test";
import type { components } from "../../../packages/contracts/src/schema";
import { test } from "../private-test";

type Schemas = components["schemas"];
type Snapshot = { receipts: [string, string, number, number, number, number, string][];
  cash: [string, string, number, number, number, string | null][]; audits: string[];
  entitlement_count: number; projection_count: number; revision_count: number; cash_count: number; upstream_count: number; job_count: number };
const origin = process.env.SPM_E2E_BASE_URL!;
const python = fileURLToPath(new URL("../../../.venv/bin/python", import.meta.url));
const cli = fileURLToPath(new URL("../../../.venv/bin/spm-manage", import.meta.url));
function stage(value: string) { writeFileSync(join(process.env.SPM_E2E_CREDENTIAL_ROOT!, "stage"), value); }
async function headers(page: Page, version?: string) {
  const csrf = await (await page.request.get("/api/v1/auth/csrf")).json() as { csrf_token: string };
  return { Origin: origin, "X-CSRF-Token": csrf.csrf_token, "Idempotency-Key": randomUUID(), ...(version ? { "If-Match": `"${version}"` } : {}) };
}
function snapshot(eventId: string, receiptId = ""): Snapshot {
  return JSON.parse(execFileSync(python, ["-I", "-c", `
import json, os, sqlite3, sys, tempfile
from pathlib import Path
root = Path(os.environ['SPM_E2E_CREDENTIAL_ROOT']).resolve(strict=True)
assert root.parent == Path(tempfile.gettempdir()).resolve() and root.name.startswith('spm-credential-browser-')
assert Path(os.environ['DATA_DIR']) == root / 'data'
with sqlite3.connect(f"file:{root / 'data' / 'portfolio.sqlite3'}?mode=ro", uri=True) as db:
    db.execute('PRAGMA query_only=ON')
    assert db.execute('PRAGMA integrity_check').fetchone() == ('ok',)
    assert db.execute('PRAGMA foreign_key_check').fetchall() == []
    event, receipt = sys.argv[1:]
    print(json.dumps({
      'receipts': db.execute('SELECT id,status,version,received_micro,received_hkd_micro,fx_rate_hkd_e12,revision_id FROM dividend_direct_receipts WHERE event_id=? ORDER BY id', (event,)).fetchall(),
      'cash': db.execute("SELECT id,entry_role,amount_micro,booked_hkd_micro,fx_rate_hkd_e12,reverses_entry_id FROM cash_ledger_entries WHERE source_type='DIVIDEND_DIRECT_RECEIPT' AND source_id=? ORDER BY entry_role", (receipt,)).fetchall(),
      'audits': [r[0] for r in db.execute("SELECT action FROM audit_events WHERE entity_id=? AND entity_type LIKE 'dividend_direct_receipt%' ORDER BY action", (receipt,))],
      'entitlement_count': db.execute('SELECT count(*) FROM dividend_entitlements').fetchone()[0],
      'projection_count': db.execute('SELECT count(*) FROM dividend_projection_versions').fetchone()[0],
      'revision_count': db.execute('SELECT count(*) FROM dividend_event_revisions WHERE event_id=?', (event,)).fetchone()[0],
      'cash_count': db.execute('SELECT count(*) FROM cash_ledger_entries').fetchone()[0],
      'upstream_count': db.execute('SELECT count(*) FROM upstream_attempts').fetchone()[0],
      'job_count': db.execute('SELECT count(*) FROM jobs').fetchone()[0],
    }))
`, eventId, receiptId], { encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] })) as Snapshot;
}
async function reauthenticate(page: Page, password: string) {
  const sheet = page.getByRole("dialog");
  const auth = sheet.getByRole("form", { name: "重新驗證" });
  await auth.getByLabel("目前密碼").fill(password);
  await auth.getByRole("button", { name: "確認目前密碼" }).click();
  await expect(auth.getByRole("status")).toContainText("已重新驗證");
}

test("manual event and direct receipt reach the account wallet and exact void", async ({ page }) => {
  stage("SETUP");
  const password = `synthetic-manual-dividend-${randomUUID()}`;
  const urls: string[] = []; page.on("request", request => urls.push(request.url()));
  await page.setViewportSize({ width: 360, height: 900 });
  await page.goto("/");
  const token = execFileSync(cli, ["setup-token"], { encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] }).trim().split(": ").at(-1)!;
  await page.getByLabel(/初始化 token/).fill(token);
  await page.getByLabel(/設定密碼/).fill(password);
  await page.getByLabel("再次輸入密碼").fill(password);
  await page.getByRole("button", { name: "建立帳戶", exact: true }).click();
  await expect(page.getByText("已連線，資料庫已就緒")).toBeVisible();

  stage("MASTER");
  async function create(resource: string, data: object) {
    const response = await page.request.post(`/api/v1/${resource}`, { headers: await headers(page), data });
    expect(response.status()).toBe(201);
    return await response.json() as { id: string };
  }
  const portfolio = await create("portfolios", { name: "Synthetic dividend portfolio" });
  const broker = await create("brokers", { name: "Synthetic dividend broker" });
  const account = await create("accounts", { portfolio_id: portfolio.id, broker_id: broker.id, name: "Synthetic dividend account", default_currency: "USD" });
  const security = await create("securities", { exchange_code: "NASDAQ", display_ticker: "MANUALDIV", name: "Synthetic dividend security", quote_currency: "USD", identifier_effective_from: "2020-01-01" });

  stage("EVENT_OPEN"); await page.goto("/dividends");
  await page.getByRole("button", { name: "新增人工股息事件", exact: true }).click();
  const eventSheet = page.getByRole("dialog", { name: "新增人工股息事件" });
  await reauthenticate(page, password);
  const eventForm = eventSheet.getByRole("form", { name: "新增人工股息事件" });
  const eventSecurity = eventForm.getByLabel("人工事件證券", { exact: true });
  await expect(eventSecurity).toBeEnabled();
  await expect(eventSecurity.locator(`option[value="${security.id}"]`)).toHaveCount(1);
  await eventSecurity.selectOption(security.id);
  await eventForm.getByLabel("事件類型").selectOption("REGULAR");
  await eventForm.getByLabel("事件除淨日").fill("2026-01-05");
  await eventForm.getByLabel("事件每股金額").fill("1");
  await eventForm.getByLabel("事件股息幣別").selectOption("USD");
  await eventForm.getByLabel("事件金額口徑").selectOption("AS_DECLARED");
  await eventForm.getByLabel("事件付款日（選填）").fill("2026-01-06");
  await eventForm.getByLabel("事件引用參考").fill("Synthetic manual source");
  await eventForm.getByLabel("事件決定依據").fill("Synthetic manual event without independent document verification.");
  await eventForm.getByRole("checkbox", { name: /我明白這只記錄人工決定/ }).check();
  stage("EVENT_SAVE");
  const createdEvent = page.waitForResponse(response => new URL(response.url()).pathname === "/api/v1/dividends/events" && response.request().method() === "POST");
  await eventForm.getByRole("button", { name: "儲存人工事件" }).click();
  const eventResponse = await createdEvent; expect(eventResponse.status()).toBe(201);
  const event = await eventResponse.json() as Schemas["DividendEventRecord"];
  expect(event).toMatchObject({ security_id: security.id, decision_kind: "MANUAL", currency: "USD", pay_date: "2026-01-06", document_verification: "NOT_ESTABLISHED", eligibility_scope: "NOT_ESTABLISHED" });
  await expect(eventSheet).toHaveCount(0);
  expect(snapshot(event.id)).toMatchObject({ receipts: [], cash: [], audits: [], entitlement_count: 0, projection_count: 0, revision_count: 1, cash_count: 0, upstream_count: 0, job_count: 0 });

  async function openReceiptPanel() {
    await page.goto("/dividends");
    const article = page.getByRole("article", { name: `股息事件 ${event.id}` });
    if (page.viewportSize()!.width >= 1024) await page.locator(`tr[data-record-id="${event.id}"]`).getByRole("button", { name: "查看原值與操作" }).click();
    else await article.getByRole("button", { name: "查看事件與拒絕狀態" }).click();
    await article.getByRole("button", { name: "查看帳戶收款紀錄" }).click();
    const panel = article.getByRole("region", { name: "已記錄股息收款" });
    await panel.getByRole("button", { name: "選擇收款紀錄帳戶 Synthetic dividend account" }).click();
    await expect(panel.getByRole("link", { name: "查看此帳戶現金與期初" })).toHaveAttribute("href", `/cash/accounts/${account.id}`);
    return panel;
  }
  stage("RECEIPT_OPEN"); const panel = await openReceiptPanel();
  await panel.getByRole("button", { name: "準備直接記錄收款", exact: true }).click();
  await panel.getByRole("button", { name: "核對後記錄直接收款" }).click();
  const receiptSheet = page.getByRole("dialog", { name: "記錄直接股息收款" });
  await expect(receiptSheet).toContainText("目前尚無支援的解除流程");
  await reauthenticate(page, password);
  const form = receiptSheet.getByRole("form", { name: "記錄直接股息收款" });
  stage("RECEIPT_INVALID");
  await form.getByRole("button", { name: "記錄收款", exact: true }).click();
  await expect(form).toContainText("請明確選擇實收幣別");
  expect(snapshot(event.id)).toMatchObject({ receipts: [], cash: [], entitlement_count: 0, projection_count: 0 });
  await form.getByLabel("實收日期").fill("2026-01-06");
  await form.getByLabel("實收幣別").selectOption("USD");
  await form.getByLabel("實收淨額").fill("6.125");
  await form.getByLabel("實際稅額").selectOption("UNKNOWN");
  await form.getByLabel("實際費用").selectOption("UNKNOWN");
  await form.getByLabel("港幣歷史匯率").selectOption("PROVIDED");
  await form.getByLabel("USD 兌 HKD 匯率").fill("7.9");
  await form.getByLabel("港幣匯率來源").fill("Synthetic historical FX");
  await form.getByLabel("收款依據").fill("Synthetic recorded cash without an entitlement.");
  await form.getByRole("checkbox", { name: /我明白這只是擁有人記錄的現金/ }).check();
  await form.getByRole("checkbox", { name: /我明白直接收款會持續阻擋/ }).check();
  stage("RECEIPT_SAVE");
  const createdReceipt = page.waitForResponse(response => new URL(response.url()).pathname === "/api/v1/dividends/direct-receipts" && response.request().method() === "POST");
  await form.getByRole("button", { name: "記錄收款", exact: true }).click();
  const saved = await createdReceipt; expect(saved.status()).toBe(201); expect(saved.headers()["cache-control"]).toBe("no-store");
  const receipt = await saved.json() as Schemas["DirectReceiptCreated"];
  expect(receipt).toMatchObject({ event_id: event.id, account_id: account.id, received_amount: "6.125000", received_hkd: "48.387500", tax: null, fee: null,
    fx_rate_hkd: "7.900000000000", receipt_basis: "DIRECT_EVENT_ACCOUNT", payment_scope: "OWNER_RECORDED_NOT_VERIFIED", eligibility_scope: "NOT_ESTABLISHED" });
  await expect(receiptSheet).toHaveCount(0);
  const afterReceipt = snapshot(event.id, receipt.id);
  expect(afterReceipt.receipts).toEqual([[receipt.id, "ACTIVE", 1, 6125000, 48387500, 7900000000000, event.current_revision_id]]);
  expect(afterReceipt.cash).toEqual([[receipt.cash_entry_id, "PRIMARY", 6125000, 48387500, 7900000000000, null]]);
  expect(afterReceipt.audits).toContain("DIVIDEND_DIRECT_RECEIPT_RECORDED");
  expect(afterReceipt).toMatchObject({ entitlement_count: 0, projection_count: 0, revision_count: 1, cash_count: 1, upstream_count: 0, job_count: 0 });
  stage("RECEIPT_REPLAY");
  const receiptHeaders = saved.request().headers();
  const receiptReplay = await page.request.post("/api/v1/dividends/direct-receipts", { headers: { Origin: origin, "X-CSRF-Token": receiptHeaders["x-csrf-token"]!,
    "Idempotency-Key": receiptHeaders["idempotency-key"]!, "If-Match": receiptHeaders["if-match"]! }, data: saved.request().postDataJSON() });
  expect(receiptReplay.status()).toBe(201); expect(await receiptReplay.json()).toEqual(receipt); expect(snapshot(event.id, receipt.id)).toEqual(afterReceipt);

  stage("CASH_POSTED");
  const recordedPanel = await openReceiptPanel();
  await expect(recordedPanel).toContainText("保留稽核記錄相符，付款仍未驗證");
  await expect(recordedPanel).toContainText("USD 6.125000");
  const cashLink = recordedPanel.getByRole("link", { name: "查看此帳戶現金與期初" });
  expect((await cashLink.boundingBox())?.height).toBeGreaterThanOrEqual(44);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await cashLink.focus(); await page.keyboard.press("Enter");
  await expect(page).toHaveURL(new RegExp(`/cash/accounts/${account.id}$`));
  const wallet = page.getByRole("listitem", { name: "USD 錢包" });
  await expect(wallet).toContainText("USD 6.125000"); await expect(wallet).toContainText("HKD 48.387500");
  await expect(wallet).toContainText("未知，不是零"); expect(snapshot(event.id, receipt.id)).toEqual(afterReceipt);

  stage("VOID_OPEN"); await page.setViewportSize({ width: 1440, height: 900 });
  const voidPanel = await openReceiptPanel();
  await voidPanel.getByRole("button", { name: `核對作廢直接收款 ${receipt.id}` }).click();
  await voidPanel.getByRole("button", { name: "繼續核對並作廢直接收款" }).click();
  const voidSheet = page.getByRole("dialog", { name: "作廢直接股息收款" });
  await expect(voidSheet).toContainText("作廢不會解除事件修訂"); await reauthenticate(page, password);
  const voidForm = voidSheet.getByRole("form", { name: "作廢直接股息收款" });
  await voidForm.getByLabel("作廢依據").fill("Synthetic correction of the recorded cash.");
  await voidForm.getByRole("checkbox", { name: /我已核對原收款/ }).check();
  stage("VOID_SAVE");
  const voidResponse = page.waitForResponse(response => new URL(response.url()).pathname === `/api/v1/dividends/direct-receipts/${receipt.id}/void` && response.request().method() === "POST");
  await voidForm.getByRole("button", { name: "作廢收款並沖銷現金" }).click();
  const reversed = await voidResponse; expect(reversed.status()).toBe(200); expect(reversed.headers()["cache-control"]).toBe("no-store");
  const voided = await reversed.json() as Schemas["DirectReceiptVoided"];
  expect(voided).toMatchObject({ id: receipt.id, cash_entry_id: receipt.cash_entry_id, status: "VOID", version: "2", eligibility_scope: "NOT_ESTABLISHED" });
  await expect(voidSheet).toHaveCount(0);
  const afterVoid = snapshot(event.id, receipt.id);
  expect(afterVoid.receipts).toEqual([[receipt.id, "VOID", 2, 6125000, 48387500, 7900000000000, event.current_revision_id]]);
  expect(afterVoid.cash).toEqual([[receipt.cash_entry_id, "PRIMARY", 6125000, 48387500, 7900000000000, null],
    [voided.reversal_entry_id, "REVERSAL", -6125000, -48387500, 7900000000000, receipt.cash_entry_id]]);
  expect(afterVoid.audits).toContain("DIVIDEND_DIRECT_RECEIPT_RECORDED"); expect(afterVoid.audits).toContain("DIVIDEND_DIRECT_RECEIPT_VOIDED");
  expect(afterVoid).toMatchObject({ entitlement_count: 0, projection_count: 0, revision_count: 1, cash_count: 2, upstream_count: 0, job_count: 0 });
  stage("VOID_REPLAY");
  const voidHeaders = reversed.request().headers();
  const replayVoid = await page.request.post(`/api/v1/dividends/direct-receipts/${receipt.id}/void`, { headers: { Origin: origin, "X-CSRF-Token": voidHeaders["x-csrf-token"]!,
    "Idempotency-Key": voidHeaders["idempotency-key"]!, "If-Match": voidHeaders["if-match"]! }, data: reversed.request().postDataJSON() });
  expect(replayVoid.status()).toBe(200); expect(await replayVoid.json()).toEqual(voided); expect(snapshot(event.id, receipt.id)).toEqual(afterVoid);

  stage("CASH_VOIDED"); const afterPanel = await openReceiptPanel();
  await expect(afterPanel).toContainText("已作廢收款"); await expect(afterPanel).toContainText("付款仍未驗證");
  await expect(afterPanel.getByRole("button", { name: `核對作廢直接收款 ${receipt.id}` })).toBeDisabled();
  await afterPanel.getByRole("link", { name: "查看此帳戶現金與期初" }).click();
  const reversedWallet = page.getByRole("listitem", { name: "USD 錢包" });
  await expect(reversedWallet).toContainText("USD 0.000000"); await expect(reversedWallet).toContainText("HKD 0.000000");
  await expect(reversedWallet).toContainText("未知，不是零"); expect(snapshot(event.id, receipt.id)).toEqual(afterVoid);

  stage("REVISION_FENCE");
  const blocked = await page.request.patch(`/api/v1/dividends/events/${event.id}`, { headers: await headers(page, String(event.version)), data: {
    security_id: security.id, event_type: "REGULAR", ex_date: "2026-01-05", dps: "2", currency: "USD", adjustment_basis: "AS_DECLARED",
    citation: "Synthetic revised source", reason: "Synthetic attempted revision after retained direct cash.", revision_id: event.current_revision_id,
  } });
  expect(blocked.status()).toBe(409); expect((await blocked.json() as { code: string }).code).toBe("DIVIDEND_EVENT_PROJECTION_REQUIRED");
  expect(snapshot(event.id, receipt.id)).toEqual(afterVoid);
  const retained = await page.request.get(`/api/v1/dividends/events/${event.id}`);
  expect(retained.status()).toBe(200); expect((await retained.json() as Schemas["DividendEventRecord"]).current_revision_id).toBe(event.current_revision_id);
  expect(urls.every(url => new URL(url).origin === origin)).toBe(true);
  expect(await page.evaluate(() => localStorage.length + sessionStorage.length)).toBe(0);
  expect(await page.evaluate(() => caches.keys())).toEqual([]);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  stage("LOGOUT"); await page.getByRole("button", { name: "登出" }).click();
  await expect(page.getByRole("button", { name: "登入" })).toBeVisible();
  const denied = await page.request.get(`/api/v1/dividends/events/${event.id}/accounts/${account.id}/recorded-receipts`);
  expect(denied.status()).toBe(401); expect(denied.headers()["cache-control"]).toBe("no-store");
  expect((await page.request.get(`/api/v1/accounts/${account.id}/cash-balances`)).status()).toBe(401);
});
