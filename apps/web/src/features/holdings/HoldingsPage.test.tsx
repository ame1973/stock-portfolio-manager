import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { api, type components } from "@spm/contracts";
import { MemoryRouter } from "react-router";
import { describe, expect, it, vi } from "vitest";
import { HoldingsPage } from "./HoldingsPage";

type Schemas = components["schemas"];
const portfolio: Schemas["Portfolio"] = { id: "11111111-1111-4111-8111-111111111111", name: "Synthetic portfolio", base_currency: "HKD", cash_completeness: "UNKNOWN", active_projection_version: 0, data_revision: 3, version: 1 };
const security: Schemas["Security"] = { id: "22222222-2222-4222-8222-222222222222", name: "Synthetic security", display_ticker: "0005", exchange_code: "HKG", quote_currency: "HKD", security_type: "EQUITY", status: "ACTIVE", isin: null, verified: false, version: 1 };
const account: Schemas["Account"] = { id: "33333333-3333-4333-8333-333333333333", portfolio_id: portfolio.id, broker_id: "44444444-4444-4444-8444-444444444444", name: "Synthetic account", default_currency: "HKD", opening_cash: null, opening_cash_date: null, cash_completeness: "UNKNOWN", status: "ACTIVE", version: 1 };
const secondAccount = { ...account, id: "55555555-5555-4555-8555-555555555555", name: "Second synthetic account" };
const holding: Schemas["RecordedHolding"] = { account_id: account.id, quantity: "6.00000000", cost_hkd: "3123.123456789012345678901234567890", average_cost_hkd: "520.520576131502057613150205761315", realized_hkd: "605.280000", quality: "RECORDED", reason: null };
const base: Schemas["PortfolioSecurityHoldings"] = { portfolio_id: portfolio.id, security_id: security.id, exchange_code: "HKG", quote_currency: "HKD", as_of: "2026-01-05", data_revision: "3", snapshot_token: "a".repeat(64), items: [holding], next_after_account_id: null, quality: "RECORDED", reason: null, scope: "CURRENT_CORRECTED_RECORDED_LEDGER", history_completeness: "UNVERIFIED" };
const refs: Schemas["PortfolioSecurityReferences"] = { portfolio_id: portfolio.id, data_revision: "3", snapshot_token: "b".repeat(64), items: [], next_after_security_id: null, scope: "RECORDED_SECURITY_REFERENCES_ONLY", history_completeness: "UNVERIFIED", current_position: "NOT_ESTABLISHED" };
const reference: Schemas["RecordedSecurityReference"] = { security_id: security.id, display_ticker: security.display_ticker, exchange_code: security.exchange_code, name: security.name, quote_currency: security.quote_currency, status: security.status };
const reply = <T,>(data: T) => ({ data, response: new Response() });
const rejected = (code: string, status = 409) => ({ error: { code, message: "Synthetic failure", request_id: "test", details: {} }, response: new Response(null, { status }) });

function renderUI() {
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={cache}><MemoryRouter><HoldingsPage /></MemoryRouter></QueryClientProvider>);
  return cache;
}

type Options = { params: { path: { portfolio_id: string; security_id: string }; query: { as_of?: string; after_account_id?: string; expected_data_revision?: string }; header?: { "X-Holdings-Snapshot": string } } };
type RefOptions = { params: { path: { portfolio_id: string }; query: { after_security_id?: string; expected_data_revision?: string }; header?: { "X-Holdings-Snapshot": string } } };
function reads(holdings: (options: Options) => Promise<ReturnType<typeof reply<Schemas["PortfolioSecurityHoldings"]>> | ReturnType<typeof rejected>>,
  references: (options: RefOptions) => Promise<ReturnType<typeof reply<Schemas["PortfolioSecurityReferences"]>> | ReturnType<typeof rejected>> = async () => reply(refs),
  detail: () => Promise<ReturnType<typeof reply<Schemas["Security"]>> | ReturnType<typeof rejected>> = async () => reply(security)) {
  return vi.spyOn(api, "GET").mockImplementation(async (path, options) => {
    switch (path) {
      case "/api/v1/portfolios": return reply({ items: [portfolio], next_cursor: null });
      case "/api/v1/securities": return reply({ items: [security], next_cursor: null });
      case "/api/v1/securities/{id}": return detail();
      case "/api/v1/portfolios/{portfolio_id}/recorded-securities": return references(options as RefOptions);
      case "/api/v1/accounts/{id}": {
        const id = (options as { params: { path: { id: string } } }).params.path.id;
        return reply(id === account.id ? account : secondAccount);
      }
      case "/api/v1/portfolios/{portfolio_id}/securities/{security_id}/holdings": return holdings(options as Options);
      default: throw new Error(`Unexpected read: ${path}`);
    }
  });
}
async function choose() {
  await screen.findByRole("option", { name: portfolio.name });
  await screen.findByRole("option", { name: /0005 \/ HKG/ });
  fireEvent.change(screen.getByLabelText("持倉組合", { exact: true }), { target: { value: portfolio.id } });
  fireEvent.change(screen.getByLabelText("持倉證券", { exact: true }), { target: { value: security.id } });
}

describe("recorded holdings browser", () => {
  it("reads the selected scope and displays exact strings without asserting complete holdings or valuation", async () => {
    const get = reads(async () => reply(base));
    renderUI();
    expect(screen.getByText(/請先選擇組合與證券/)).toBeVisible();
    await choose();
    const card = await screen.findByRole("article", { name: "帳戶持倉明細" });
    expect(within(card).getByText(holding.quantity!)).toBeVisible();
    expect(within(card).getByText(`HKD ${holding.cost_hkd}`)).toBeVisible();
    expect(within(card).getByText(`HKD ${holding.average_cost_hkd}`)).toBeVisible();
    expect(within(card).getByText(`HKD ${holding.realized_hkd}`)).toBeVisible();
    expect(await within(card).findByText(account.name)).toBeVisible();
    expect(screen.getByText(/帳簿完整性未驗證；此處不含市價/)).toBeVisible();
    expect(screen.getByText(/有效日期：2026-01-05/)).toBeVisible();
    expect(within(card).getByRole("link", { name: "查看此帳戶現金與期初" })).toHaveAttribute("href", `/cash/accounts/${account.id}`);
    const calls = get.mock.calls as unknown as [string, Options][];
    const options = calls.find(([path]) => path.endsWith("/holdings"))?.[1];
    expect(options).toBeDefined();
    if (!options) throw new Error("Missing holdings request");
    expect(options.params.path).toEqual({ portfolio_id: portfolio.id, security_id: security.id });
    expect(options.params.query).toMatchObject({ limit: 25 });
    expect(options.params.header).toBeUndefined();
    expect(localStorage.length + sessionStorage.length).toBe(0);
    expect(window.location.search).toBe("");
  });

  it("withholds every numeric field when the security scope requires review", async () => {
    reads(async () => reply({ ...base, quality: "NEEDS_REVIEW", reason: "UNALLOCATED_ACTION" }));
    renderUI(); await choose();
    expect(await screen.findByRole("alert")).toHaveTextContent("尚未分配的企業行動");
    expect(screen.queryByText(holding.quantity!)).not.toBeInTheDocument();
    expect(screen.queryByText(`HKD ${holding.cost_hkd}`)).not.toBeInTheDocument();
    const card = screen.getByRole("article", { name: "帳戶持倉明細" });
    expect(within(card).getAllByText("無法確認")).toHaveLength(4);
    expect(screen.getByRole("link", { name: "核對企業行動" })).toHaveAttribute("href", "/corporate-actions");
  });

  it("keeps all pages pinned to the same date, revision and header, including when returning to the first page", async () => {
    const first = { ...base, next_after_account_id: account.id };
    const second = { ...base, items: [{ ...holding, account_id: secondAccount.id, quantity: "2.00000000" }] };
    const get = reads(async options => reply(options.params.query.after_account_id ? second : first));
    renderUI(); await choose();
    await screen.findByText(holding.quantity!);
    fireEvent.click(screen.getByRole("button", { name: "下一頁持倉" }));
    expect(await screen.findByText("2.00000000")).toBeVisible();
    const calls = () => (get.mock.calls as unknown as [string, Options][])
      .filter(([path]) => path.endsWith("/holdings")).map(([, options]) => options);
    expect(calls().at(-1)?.params.query).toMatchObject({ as_of: base.as_of, after_account_id: account.id, expected_data_revision: "3" });
    expect(calls().at(-1)?.params.header).toEqual({ "X-Holdings-Snapshot": base.snapshot_token });
    fireEvent.click(screen.getByRole("button", { name: "上一頁持倉" }));
    await screen.findByText(holding.quantity!);
    await waitFor(() => expect(calls().at(-1)?.params.query).toMatchObject({ as_of: base.as_of, expected_data_revision: "3" }));
    expect(calls().at(-1)?.params.query.after_account_id).toBeUndefined();
    expect(calls().at(-1)?.params.header).toEqual({ "X-Holdings-Snapshot": base.snapshot_token });
  });

  it("hides old values during a failed refresh and permits a clean retry", async () => {
    let count = 0;
    reads(async () => { count++; return count === 2 ? rejected("HOLDINGS_UNAVAILABLE", 503) : reply(base); });
    renderUI(); await choose(); await screen.findByText(holding.quantity!);
    fireEvent.click(screen.getByRole("button", { name: "從第一頁重新讀取" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("無法安全讀取");
    expect(screen.queryByText(holding.quantity!)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "重試讀取持倉" }));
    expect(await screen.findByText(holding.quantity!)).toBeVisible();
  });

  it("forces a restart after a changed snapshot and never keeps the old page", async () => {
    reads(async options => options.params.query.after_account_id ? rejected("HOLDINGS_CHANGED") : reply({ ...base, next_after_account_id: account.id }));
    renderUI(); await choose(); await screen.findByText(holding.quantity!);
    fireEvent.click(screen.getByRole("button", { name: "下一頁持倉" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("持倉或相關依據已變更");
    expect(screen.queryByText(holding.quantity!)).not.toBeInTheDocument();
    const region = screen.getByRole("region", { name: "持倉結果" });
    fireEvent.click(within(within(region).getByRole("alert")).getByRole("button", { name: "重新載入第一頁" }));
    expect(await screen.findByText(holding.quantity!)).toBeVisible();
    expect(within(screen.getByRole("region", { name: "持倉結果" })).getByText(/第 1 頁/)).toBeVisible();
  });

  it("rejects a response for the wrong security instead of showing unrelated financial data", async () => {
    reads(async () => reply({ ...base, security_id: secondAccount.id }));
    renderUI(); await choose();
    expect(await screen.findByRole("alert")).toHaveTextContent("持倉回覆與所選範圍不符");
    expect(screen.queryByText(holding.quantity!)).not.toBeInTheDocument();
  });

  it("states that an empty recorded result does not establish zero real holdings", async () => {
    reads(async () => reply({ ...base, items: [] }));
    renderUI(); await choose();
    expect(await screen.findByText(/沒有已記錄的生效交易或轉倉/)).toHaveTextContent("不代表實際持股為零");
  });
});


it("does not expose other account values when a response contains mixed review quality", async () => {
  reads(async () => reply({ ...base, items: [holding, { ...holding, account_id: secondAccount.id, quality: "NEEDS_REVIEW" }] }));
  renderUI(); await choose();
  expect(await screen.findByRole("alert")).toHaveTextContent("持倉需要覆核");
  expect(screen.queryByText(holding.quantity!)).not.toBeInTheDocument();
  expect(screen.queryByText(`HKD ${holding.cost_hkd}`)).not.toBeInTheDocument();
});

it("rejects malformed recorded financial values rather than converting them to zero", async () => {
  reads(async () => reply({ ...base, items: [{ ...holding, quantity: null }] }));
  renderUI(); await choose();
  expect(await screen.findByRole("alert")).toHaveTextContent("持倉回覆與所選範圍不符");
  expect(screen.queryByText(`HKD ${holding.cost_hkd}`)).not.toBeInTheDocument();
});

it("shows a closed position's average cost as not applicable while retaining realized result", async () => {
  reads(async () => reply({ ...base, items: [{ ...holding, quantity: "0.00000000", cost_hkd: "0", average_cost_hkd: null }] }));
  renderUI(); await choose();
  const card = await screen.findByRole("article", { name: "帳戶持倉明細" });
  expect(within(card).getByText("不適用")).toBeVisible();
  expect(within(card).getByText(`HKD ${holding.realized_hkd}`)).toBeVisible();
  expect(within(card).getByText(/目前股數為零/)).toBeVisible();
});


it("refuses a flat position with nonzero remaining cost", async () => {
  reads(async () => reply({ ...base, items: [{ ...holding, quantity: "0.00000000", average_cost_hkd: null }] }));
  renderUI(); await choose();
  expect(await screen.findByRole("alert")).toHaveTextContent("持倉回覆與所選範圍不符");
  expect(screen.queryByText(`HKD ${holding.cost_hkd}`)).not.toBeInTheDocument();
});


it("clears the previous snapshot when the effective date changes", async () => {
  const get = reads(async options => reply({
    ...base, as_of: options.params.query.as_of ?? base.as_of,
    items: options.params.query.after_account_id ? [{ ...holding, account_id: secondAccount.id, quantity: "2.00000000" }] : [holding],
    next_after_account_id: options.params.query.after_account_id ? null : account.id,
  }));
  renderUI(); await choose(); await screen.findByText(holding.quantity!);
  fireEvent.click(screen.getByRole("button", { name: "下一頁持倉" }));
  await screen.findByText("2.00000000");
  fireEvent.change(screen.getByLabelText("持倉生效日（留空使用市場今日）"), { target: { value: "2026-01-04" } });
  expect(await screen.findByText(holding.quantity!)).toBeVisible();
  const calls = (get.mock.calls as unknown as [string, Options][]).filter(([path]) => path.endsWith("/holdings"));
  const latest = calls.at(-1)?.[1];
  expect(latest?.params.query).toMatchObject({ as_of: "2026-01-04" });
  expect(latest?.params.query.after_account_id).toBeUndefined();
  expect(latest?.params.query.expected_data_revision).toBeUndefined();
  expect(latest?.params.header).toBeUndefined();
  expect(within(screen.getByRole("region", { name: "持倉結果" })).getByText(/第 1 頁/)).toBeVisible();
});


it("finds recorded security references for the selected portfolio without claiming a current position", async () => {
  reads(async () => reply(base), async () => reply({ ...refs, items: [reference] }));
  renderUI();
  await screen.findByRole("option", { name: portfolio.name });
  fireEvent.change(screen.getByLabelText("持倉組合", { exact: true }), { target: { value: portfolio.id } });
  const list = screen.getByRole("region", { name: "組合涉及的證券" });
  expect(await within(list).findByText(/清單不是目前持倉/)).toBeVisible();
  const choice = await within(list).findByRole("button", { name: "查看 0005 / HKG 的已記錄持倉" });
  expect(choice).toHaveAttribute("aria-pressed", "false");
  fireEvent.click(choice);
  expect(await screen.findByText(holding.quantity!)).toBeVisible();
  expect(choice).toHaveAttribute("aria-pressed", "true");
  expect(screen.getByLabelText("持倉證券", { exact: true })).toHaveValue(security.id);
});

it("pins security-reference pages and restarts after a changed snapshot", async () => {
  const second = { ...reference, security_id: secondAccount.id, display_ticker: "OTHER" };
  let changed = false;
  const get = reads(async () => reply(base), async options => {
    if (changed && options.params.query.after_security_id) return rejected("RECORDED_SECURITIES_CHANGED");
    return reply(options.params.query.after_security_id ? { ...refs, items: [second] }
      : { ...refs, items: [reference], next_after_security_id: reference.security_id });
  });
  renderUI(); await screen.findByRole("option", { name: portfolio.name });
  fireEvent.change(screen.getByLabelText("持倉組合", { exact: true }), { target: { value: portfolio.id } });
  const list = screen.getByRole("region", { name: "組合涉及的證券" });
  await within(list).findByRole("button", { name: "查看 0005 / HKG 的已記錄持倉" });
  fireEvent.click(within(list).getByRole("button", { name: "下一頁證券" }));
  await within(list).findByRole("button", { name: "查看 OTHER / HKG 的已記錄持倉" });
  const calls = () => (get.mock.calls as unknown as [string, RefOptions][]).filter(([path]) => path.endsWith("/recorded-securities")).map(([, options]) => options);
  expect(calls().at(-1)?.params.query).toMatchObject({ after_security_id: reference.security_id, expected_data_revision: refs.data_revision });
  expect(calls().at(-1)?.params.header).toEqual({ "X-Holdings-Snapshot": refs.snapshot_token });
  fireEvent.click(within(list).getByRole("button", { name: "上一頁證券" }));
  await within(list).findByRole("button", { name: "查看 0005 / HKG 的已記錄持倉" });
  await waitFor(() => expect(calls().at(-1)?.params.query.expected_data_revision).toBe(refs.data_revision));
  expect(calls().at(-1)?.params.query.after_security_id).toBeUndefined();
  expect(calls().at(-1)?.params.header).toEqual({ "X-Holdings-Snapshot": refs.snapshot_token });
  changed = true;
  fireEvent.click(within(list).getByRole("button", { name: "下一頁證券" }));
  expect(await within(list).findByRole("alert")).toHaveTextContent("證券清單或相關紀錄已變更");
  expect(within(list).queryByRole("button", { name: "查看 OTHER / HKG 的已記錄持倉" })).not.toBeInTheDocument();
  fireEvent.click(within(list).getByRole("button", { name: "重新載入證券第一頁" }));
  await within(list).findByRole("button", { name: "查看 0005 / HKG 的已記錄持倉" });
  expect(localStorage.length + sessionStorage.length).toBe(0);
});

it("keeps manual selection and holdings available when discovery fails", async () => {
  reads(async () => reply(base), async () => rejected("RECORDED_SECURITIES_UNAVAILABLE", 503));
  renderUI(); await choose();
  const list = screen.getByRole("region", { name: "組合涉及的證券" });
  expect(await within(list).findByRole("alert")).toHaveTextContent("證券清單無法安全讀取");
  expect(await screen.findByText(holding.quantity!)).toBeVisible();
  expect(within(list).getByRole("button", { name: "重試讀取證券清單" })).toBeVisible();
  expect(within(list).getByRole("link", { name: "核對交易紀錄" })).toHaveAttribute("href", "/transactions");
});


it("clears the selected security and its financial values when the portfolio changes", async () => {
  reads(async () => reply(base), async () => reply({ ...refs, items: [reference] }));
  renderUI(); await choose(); await screen.findByText(holding.quantity!);
  fireEvent.change(screen.getByLabelText("持倉組合", { exact: true }), { target: { value: "" } });
  expect(screen.getByLabelText("持倉證券", { exact: true })).toHaveValue("");
  expect(screen.queryByText(holding.quantity!)).not.toBeInTheDocument();
  expect(screen.queryByRole("region", { name: "組合涉及的證券" })).not.toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("持倉組合", { exact: true }), { target: { value: portfolio.id } });
  expect(screen.getByLabelText("持倉證券", { exact: true })).toHaveValue("");
  expect(screen.queryByText(holding.quantity!)).not.toBeInTheDocument();
});


it("rejects discovery data from a different portfolio without displaying it", async () => {
  reads(async () => reply(base), async () => reply({ ...refs, portfolio_id: secondAccount.id, items: [reference] }));
  renderUI(); await screen.findByRole("option", { name: portfolio.name });
  fireEvent.change(screen.getByLabelText("持倉組合", { exact: true }), { target: { value: portfolio.id } });
  const list = screen.getByRole("region", { name: "組合涉及的證券" });
  expect(await within(list).findByRole("alert")).toHaveTextContent("證券清單回覆與所選組合不符");
  expect(within(list).queryByRole("button", { name: "查看 0005 / HKG 的已記錄持倉" })).not.toBeInTheDocument();
});

it("hides stale security identity on lookup failure and allows a fresh retry", async () => {
  let attempts = 0;
  reads(async () => reply(base), async () => reply(refs), async () => {
    attempts++; return attempts === 1 ? rejected("NOT_FOUND", 404) : reply(security);
  });
  renderUI(); await choose();
  expect(await screen.findByText(/目前證券代號未能確認/)).toBeVisible();
  expect(await screen.findByText(holding.quantity!)).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "重試確認證券代號" }));
  expect(await screen.findByText("0005 / HKG", { exact: true })).toBeVisible();
});


it("reselecting the same recorded security refreshes its holding instead of showing stale data", async () => {
  let readsCount = 0;
  reads(async () => {
    readsCount++;
    return reply(readsCount === 1 ? base : { ...base, items: [{ ...holding, quantity: "5.00000000" }] });
  }, async () => reply({ ...refs, items: [reference] }));
  renderUI(); await screen.findByRole("option", { name: portfolio.name });
  fireEvent.change(screen.getByLabelText("持倉組合", { exact: true }), { target: { value: portfolio.id } });
  const list = screen.getByRole("region", { name: "組合涉及的證券" });
  const choice = await within(list).findByRole("button", { name: "查看 0005 / HKG 的已記錄持倉" });
  fireEvent.click(choice); await screen.findByText(holding.quantity!);
  fireEvent.click(choice);
  expect(await screen.findByText("5.00000000")).toBeVisible();
  expect(screen.queryByText(holding.quantity!)).not.toBeInTheDocument();
});


it("hides the preview while refreshing, preserves its draft, and clears it on scope change", async () => {
  let count = 0;
  let finishRefresh: ((value: ReturnType<typeof reply<Schemas["PortfolioSecurityHoldings"]>>) => void) | undefined;
  reads(async options => {
    count++;
    if (count === 2) return new Promise(resolve => { finishRefresh = resolve; });
    return reply({ ...base, as_of: options.params.query.as_of ?? base.as_of });
  });
  renderUI(); await choose();
  fireEvent.change(await screen.findByLabelText("手動每股報價"), { target: { value: "121.25" } });
  fireEvent.change(screen.getByLabelText("報價來源"), { target: { value: "Synthetic source" } });
  fireEvent.click(screen.getByRole("button", { name: "從第一頁重新讀取" }));
  await waitFor(() => expect(finishRefresh).toBeDefined());
  expect(screen.queryByLabelText("手動每股報價")).not.toBeInTheDocument();
  finishRefresh?.(reply({ ...base, snapshot_token: "c".repeat(64) }));
  expect(await screen.findByLabelText("手動每股報價")).toHaveValue("121.25");
  expect(screen.getByLabelText("報價來源")).toHaveValue("Synthetic source");
  fireEvent.change(screen.getByLabelText("持倉生效日（留空使用市場今日）"), { target: { value: "2026-01-04" } });
  expect(await screen.findByLabelText("手動每股報價")).toHaveValue("");
  expect(screen.getByLabelText("報價來源")).toHaveValue("");
});


it("clears the valuation draft when restarting from a later account page", async () => {
  const first = { ...base, next_after_account_id: account.id };
  const second = { ...base, items: [{ ...holding, account_id: secondAccount.id, quantity: "2.00000000" }] };
  reads(async options => reply(options.params.query.after_account_id ? second : first));
  renderUI(); await choose(); await screen.findByText(holding.quantity!);
  fireEvent.change(screen.getByLabelText("手動每股報價"), { target: { value: "121" } });
  fireEvent.click(screen.getByRole("button", { name: "下一頁持倉" }));
  expect(await screen.findByText("2.00000000")).toBeVisible();
  expect(screen.getByLabelText("手動每股報價")).toHaveValue("");
  fireEvent.change(screen.getByLabelText("手動每股報價"), { target: { value: "122" } });
  fireEvent.click(screen.getByRole("button", { name: "從第一頁重新讀取" }));
  expect(await screen.findByText(holding.quantity!)).toBeVisible();
  expect(screen.getByLabelText("手動每股報價")).toHaveValue("");
});
