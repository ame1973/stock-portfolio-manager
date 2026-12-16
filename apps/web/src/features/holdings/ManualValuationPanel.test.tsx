import { useState } from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { api, type components } from "@spm/contracts";
import { MemoryRouter } from "react-router";
import { describe, expect, it, vi } from "vitest";
import { ManualValuationPanel } from "./ManualValuationPanel";
import { emptyManualDraft } from "./manual-valuation-draft";

type Schemas = components["schemas"];
const portfolio = "11111111-1111-4111-8111-111111111111";
const security = "22222222-2222-4222-8222-222222222222";
const account = "33333333-3333-4333-8333-333333333333";
const token = "a".repeat(64);
const holdings: Schemas["PortfolioSecurityHoldings"] = { portfolio_id: portfolio, security_id: security, as_of: "2026-01-05", quote_currency: "USD", exchange_code: "NASDAQ", data_revision: "3", snapshot_token: token, quality: "RECORDED", reason: null, next_after_account_id: null, scope: "CURRENT_CORRECTED_RECORDED_LEDGER", history_completeness: "UNVERIFIED", items: [{ account_id: account, quantity: "6.00000000", cost_hkd: "4684.680000", average_cost_hkd: "780.780000", realized_hkd: "605.280000", quality: "RECORDED", reason: null }] };
const result: Schemas["ManualValuationResult"] = { portfolio_id: portfolio, security_id: security, as_of: holdings.as_of, quote_currency: "USD", holdings_revision: "3", holdings_snapshot_token: token, after_account_id: null, quote: { price: "120.00000000", as_of: "2026-01-05", source: "Synthetic quote" }, fx: { rate: "7.900000000000", as_of: "2026-01-05", source: "Synthetic FX" }, quote_quality: "ON_DATE", fx_quality: "ON_DATE", calculated_at: "2026-01-05T01:02:03.000000Z", holdings_quality: "RECORDED", items: [{ account_id: account, market_value_hkd: "5688.000000", unrealized_hkd: "1003.320000", quality: "MANUAL_ON_DATE", reason: null }], input_origin: "MANUAL", scope: "EPHEMERAL_MANUAL_VALUATION_ONLY", history_completeness: "UNVERIFIED", source_verification: "NOT_ESTABLISHED", aggregation: "NOT_PROVIDED" };
const reply = <T,>(data: T) => ({ data, response: new Response() });
const rejected = (code: string, status = 409) => ({ error: { code, message: "Synthetic failure", request_id: "test", details: {} }, response: new Response(null, { status }) });
function Harness({ book = holdings, onReload = vi.fn() }: { book?: Schemas["PortfolioSecurityHoldings"]; onReload?: () => void }) {
  const [draft, setDraft] = useState(emptyManualDraft);
  return <ManualValuationPanel holdings={book} afterAccountId={null} draft={draft} setDraft={setDraft} onReload={onReload} />;
}
function renderUI(book = holdings, onReload?: () => void) {
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={cache}><MemoryRouter><Harness book={book} onReload={onReload} /></MemoryRouter></QueryClientProvider>);
}
function reads() {
  return vi.spyOn(api, "GET").mockImplementation(async path => {
    if (path === "/api/v1/auth/csrf") return reply({ csrf_token: "synthetic-csrf-token-1234", expires_at: "2099-01-01T00:00:00Z" });
    if (path === "/api/v1/accounts/{id}") return reply({ id: account, portfolio_id: portfolio, broker_id: security, name: "Synthetic account", default_currency: "USD", opening_cash: null, opening_cash_date: null, cash_completeness: "UNKNOWN", status: "ACTIVE", version: 1 });
    throw new Error(`Unexpected read: ${path}`);
  });
}
function fillQuote() {
  fireEvent.change(screen.getByLabelText("手動每股報價"), { target: { value: "120" } });
  fireEvent.change(screen.getByLabelText("報價日期"), { target: { value: "2026-01-05" } });
  fireEvent.change(screen.getByLabelText("報價來源"), { target: { value: "Synthetic quote" } });
}
function fillFx() {
  fireEvent.change(screen.getByLabelText("手動 USD/HKD 匯率"), { target: { value: "7.9" } });
  fireEvent.change(screen.getByLabelText("匯率日期"), { target: { value: "2026-01-05" } });
  fireEvent.change(screen.getByLabelText("匯率來源"), { target: { value: "Synthetic FX" } });
}

describe("ephemeral manual valuation", () => {
  it("submits exact quote and FX strings for the pinned page, then displays only server values", async () => {
    reads(); const post = vi.spyOn(api, "POST").mockResolvedValue(reply(result));
    renderUI();
    expect(screen.getByLabelText("手動每股報價")).toHaveValue("");
    expect(screen.getByLabelText("手動 USD/HKD 匯率")).toHaveValue("");
    fillQuote(); fillFx(); fireEvent.click(screen.getByRole("button", { name: "計算手動估值" }));
    expect(await screen.findByText("HKD 5688.000000")).toBeVisible();
    expect(screen.getByText("HKD 1003.320000")).toBeVisible();
    expect(screen.getByText(/來源未經驗證；這不是 NAV/)).toBeVisible();
    expect(screen.getByText(/2026-01-05T01:02:03.000000Z/)).toBeVisible();
    const calls = post.mock.calls as unknown as [string, { params: { path: Record<string, string>; header: Record<string, string> }; body: Schemas["ManualValuationInput"] }][];
    expect(calls[0]?.[0]).toBe("/api/v1/portfolios/{portfolio_id}/securities/{security_id}/valuation-preview");
    expect(calls[0]?.[1].params.path).toEqual({ portfolio_id: portfolio, security_id: security });
    expect(calls[0]?.[1].params.header["X-CSRF-Token"]).toBe("synthetic-csrf-token-1234");
    expect(calls[0]?.[1].params.header["Idempotency-Key"]).toBeTruthy();
    expect(calls[0]?.[1].body).toMatchObject({ holdings_revision: "3", holdings_snapshot_token: token, quote: { price: "120", as_of: "2026-01-05", source: "Synthetic quote" }, fx: { rate: "7.9", as_of: "2026-01-05", source: "Synthetic FX" } });
    expect(localStorage.length + sessionStorage.length).toBe(0);
  });

  it("reports missing FX without inventing a rate or zero valuation", async () => {
    reads(); const noFx = { ...result, fx: null, fx_quality: "MISSING" as const, items: [{ ...result.items[0]!, market_value_hkd: null, unrealized_hkd: null, quality: "MISSING_FX" as const, reason: "MISSING_FX" }] };
    vi.spyOn(api, "POST").mockResolvedValue(reply(noFx));
    renderUI(); fillQuote(); fireEvent.click(screen.getByRole("button", { name: "計算手動估值" }));
    expect(await screen.findByText(/缺少 USD\/HKD 匯率/)).toBeVisible();
    expect(screen.getAllByText("未知，不是零")).toHaveLength(2);
    expect(screen.queryByText(/HKD 0\.000000/)).not.toBeInTheDocument();
  });

  it("uses HKD identity and does not fabricate a missing quote for a closed position", async () => {
    reads(); const local = { ...holdings, quote_currency: "HKD" as const, exchange_code: "HKG", items: [{ ...holdings.items[0]!, quantity: "0.00000000", cost_hkd: "0.000000", average_cost_hkd: null }] };
    const missing = { ...result, quote_currency: "HKD" as const, quote: null, fx: null, quote_quality: "MISSING" as const, fx_quality: "IDENTITY" as const, items: [{ ...result.items[0]!, market_value_hkd: null, unrealized_hkd: null, quality: "MISSING_QUOTE" as const, reason: "MISSING_QUOTE" }] };
    const post = vi.spyOn(api, "POST").mockResolvedValue(reply(missing));
    renderUI(local); expect(screen.queryByLabelText("手動 USD/HKD 匯率")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "計算手動估值" }));
    expect(await screen.findByText(/缺少報價，估值未知/)).toBeVisible();
    const calls = post.mock.calls as unknown as [string, { body: Schemas["ManualValuationInput"] }][];
    expect(calls[0]?.[1].body).toMatchObject({ quote_currency: "HKD", quote: null, fx: null });
    expect(screen.getByText(/HKD\/HKD 恆等 1/)).toBeVisible();
  });

  it("labels stale input and removes the previous result when an input changes", async () => {
    reads(); const stale = { ...result, quote: { ...result.quote!, as_of: "2026-01-04" }, quote_quality: "STALE" as const, items: [{ ...result.items[0]!, quality: "STALE" as const, reason: "INPUT_BEFORE_VALUATION_DATE" }] };
    vi.spyOn(api, "POST").mockResolvedValue(reply(stale));
    renderUI(); fillQuote(); fillFx();
    fireEvent.change(screen.getByLabelText("報價日期"), { target: { value: "2026-01-04" } });
    fireEvent.click(screen.getByRole("button", { name: "計算手動估值" }));
    expect(await screen.findByText(/資料早於生效日，已過期/)).toBeVisible();
    expect(screen.getByText("HKD 5688.000000")).toBeVisible();
    fireEvent.change(screen.getByLabelText("手動每股報價"), { target: { value: "121" } });
    expect(screen.queryByText("HKD 5688.000000")).not.toBeInTheDocument();
  });

  it.each(["0", "-1", "1e3", "1.000000001"])("rejects invalid positive quote %s before sending", async value => {
    reads(); const post = vi.spyOn(api, "POST"); renderUI(); fillQuote(); fillFx();
    fireEvent.change(screen.getByLabelText("手動每股報價"), { target: { value } });
    fireEvent.click(screen.getByRole("button", { name: "計算手動估值" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("報價金額必須為正數");
    expect(post).not.toHaveBeenCalled();
    expect(screen.getByLabelText("手動每股報價")).toHaveValue(value);
  });

  it("does not send incomplete source metadata or future-dated input", async () => {
    reads(); const post = vi.spyOn(api, "POST"); renderUI(); fillQuote(); fillFx();
    fireEvent.change(screen.getByLabelText("報價來源"), { target: { value: "" } });
    fireEvent.click(screen.getByRole("button", { name: "計算手動估值" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("須提供不晚於持倉生效日");
    expect(post).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText("報價來源"), { target: { value: "Synthetic quote" } });
    fireEvent.change(screen.getByLabelText("匯率日期"), { target: { value: "2026-01-06" } });
    fireEvent.click(screen.getByRole("button", { name: "計算手動估值" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("匯率金額必須為正數");
    expect(post).not.toHaveBeenCalled();
  });

  it("rejects a preview for another snapshot instead of showing mismatched values", async () => {
    reads(); vi.spyOn(api, "POST").mockResolvedValue(reply({ ...result, holdings_snapshot_token: "b".repeat(64) }));
    renderUI(); fillQuote(); fillFx(); fireEvent.click(screen.getByRole("button", { name: "計算手動估值" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("估值回覆與已選持倉或輸入不符");
    expect(screen.queryByText("HKD 5688.000000")).not.toBeInTheDocument();
  });

  it("preserves entered data after an error and permits an explicit retry", async () => {
    reads(); const post = vi.spyOn(api, "POST").mockResolvedValueOnce(rejected("HOLDINGS_CHANGED")).mockResolvedValueOnce(reply(result));
    const onReload = vi.fn();
    renderUI(holdings, onReload); fillQuote(); fillFx(); fireEvent.click(screen.getByRole("button", { name: "計算手動估值" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("持倉或相關依據已變更");
    expect(screen.getByLabelText("手動每股報價")).toHaveValue("120");
    expect(screen.queryByText("HKD 5688.000000")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "重新讀取持倉" }));
    expect(onReload).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "計算手動估值" }));
    expect(await screen.findByText("HKD 5688.000000")).toBeVisible();
    expect(post).toHaveBeenCalledTimes(2);
  });

  it("does not submit after unmount while the CSRF request is pending", async () => {
    let resolveCsrf: ((value: ReturnType<typeof reply<{ csrf_token: string; expires_at: string }>>) => void) | undefined;
    vi.spyOn(api, "GET").mockImplementation(async path => path === "/api/v1/auth/csrf" ? new Promise(resolve => { resolveCsrf = resolve; }) : reply({}));
    const post = vi.spyOn(api, "POST");
    const view = renderUI(); fillQuote(); fillFx(); fireEvent.click(screen.getByRole("button", { name: "計算手動估值" }));
    await waitFor(() => expect(resolveCsrf).toBeDefined());
    view.unmount();
    await act(async () => { resolveCsrf?.(reply({ csrf_token: "synthetic-csrf-token-1234", expires_at: "2099-01-01T00:00:00Z" })); });
    expect(post).not.toHaveBeenCalled();
  });

  it("aborts an in-flight valuation when the page unmounts", async () => {
    reads();
    let signal: AbortSignal | undefined;
    let finish: ((value: ReturnType<typeof reply<Schemas["ManualValuationResult"]>>) => void) | undefined;
    vi.spyOn(api, "POST").mockImplementation(async (_path, options) => {
      signal = (options as { signal: AbortSignal }).signal;
      return new Promise(resolve => { finish = resolve; });
    });
    const view = renderUI(); fillQuote(); fillFx(); fireEvent.click(screen.getByRole("button", { name: "計算手動估值" }));
    await waitFor(() => expect(signal).toBeDefined());
    view.unmount();
    expect(signal?.aborted).toBe(true);
    await act(async () => { finish?.(reply(result)); });
    expect(screen.queryByText("HKD 5688.000000")).not.toBeInTheDocument();
  });

  it("never shows a value when the recorded position needs review", async () => {
    reads(); const reviewBook = { ...holdings, quality: "NEEDS_REVIEW" as const, reason: "UNALLOCATED_ACTION", items: [{ ...holdings.items[0]!, quantity: null, cost_hkd: null, average_cost_hkd: null, realized_hkd: null, quality: "NEEDS_REVIEW" as const, reason: "UNALLOCATED_ACTION" }] };
    const review = { ...result, holdings_quality: "NEEDS_REVIEW" as const, items: [{ ...result.items[0]!, market_value_hkd: null, unrealized_hkd: null, quality: "NEEDS_REVIEW" as const, reason: "UNALLOCATED_ACTION" }] };
    vi.spyOn(api, "POST").mockResolvedValue(reply(review));
    renderUI(reviewBook); fillQuote(); fillFx(); fireEvent.click(screen.getByRole("button", { name: "計算手動估值" }));
    const region = await screen.findByLabelText("本頁手動估值結果");
    expect(within(region).getByText("持倉需要覆核，沒有可用估值")).toBeVisible();
    expect(within(region).getAllByText("未知，不是零")).toHaveLength(2);
  });
});


it("rejects values for all accounts when one holding requires review", async () => {
  reads();
  const mixed = { ...holdings, items: [holdings.items[0]!, { ...holdings.items[0]!, account_id: portfolio, quality: "NEEDS_REVIEW" as const }] };
  const unsafe = { ...result, items: [result.items[0]!, { ...result.items[0]!, account_id: portfolio, quality: "NEEDS_REVIEW" as const, market_value_hkd: null, unrealized_hkd: null }] };
  vi.spyOn(api, "POST").mockResolvedValue(reply(unsafe));
  renderUI(mixed); fillQuote(); fillFx(); fireEvent.click(screen.getByRole("button", { name: "計算手動估值" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("估值回覆與已選持倉或輸入不符");
  expect(screen.queryByText("HKD 5688.000000")).not.toBeInTheDocument();
});
