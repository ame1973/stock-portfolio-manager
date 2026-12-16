import { onlineManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { api, type components } from "@spm/contracts";
import { describe, expect, it, vi } from "vitest";
import { DividendReceiptPanel } from "./DividendReceiptPanel";
import { account, event } from "./projection-test-data";

type Schemas = components["schemas"];
const path = "/api/v1/dividends/events/{event_id}/accounts/{account_id}/recorded-receipts";
const receipt: Schemas["CombinedRecordedReceipt"] = {
  receipt_basis: "LEGACY_ENTITLEMENT", current_revision_no: event.version, payment_scope: "OWNER_RECORDED_NOT_VERIFIED",
  id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa", event_id: event.id, account_id: account.id,
  entitlement_id: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", revision_id: "cccccccc-cccc-4ccc-8ccc-cccccccccccc", revision_no: 2,
  current_revision_id: event.current_revision_id, received_date: "2026-11-05", recorded_amount: "6.000000", currency: "USD",
  recorded_tax: "0.000000", recorded_fee: "0.000000", fx_rate_hkd: "7.800000000000", received_hkd: "46.800000",
  source: "MANUAL", status: "ACTIVE", version: "9007199254740993", created_at: "2026-11-06T00:00:00Z", voided_at: null,
  cash_scope: "MATCHING_CASH_RECORDED_UNVERIFIED", audit_scope: "RECEIPT_AUDIT_NOT_VERIFIED", history_completeness: "UNVERIFIED",
  scope: "UNVERIFIED_COMBINED_RECEIPT_HISTORY_ONLY", current_use_scope: "REVALIDATION_REQUIRED", eligibility_scope: "NOT_ESTABLISHED",
};
const reply = <T,>(data: T) => ({ data, response: new Response() });
function reads(value: unknown = { items: [receipt], next_cursor: null }) {
  return vi.spyOn(api, "GET").mockImplementation(async request => {
    if (request === "/api/v1/accounts") return reply({ items: [account], next_cursor: null });
    if (request === path) return reply(value);
    throw new Error(`Unexpected read: ${request}`);
  });
}
function renderPanel() {
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={cache}><MemoryRouter><DividendReceiptPanel event={event} /></MemoryRouter></QueryClientProvider>);
  return cache;
}
async function selectAccount() { fireEvent.click(await screen.findByRole("button", { name: `選擇收款紀錄帳戶 ${account.name}` })); }

describe("recorded dividend receipt history", () => {
  it("displays both bases and audit scopes without sending direct IDs to legacy void inputs", async () => {
    const direct: Schemas["CombinedRecordedReceipt"] = { ...receipt, id: "ffffffff-ffff-4fff-8fff-ffffffffffff", receipt_basis: "DIRECT_EVENT_ACCOUNT",
      entitlement_id: null, revision_id: event.current_revision_id, revision_no: event.version, version: "1", audit_scope: "RECORDED_AUDIT_MATCHED_ONLY",
      recorded_amount: "9223372036854.775807", fx_rate_hkd: null, received_hkd: null, recorded_tax: null };
    const get = reads({ items: [direct, receipt], next_cursor: null }); const post = vi.spyOn(api, "POST"); const onVoid = vi.fn();
    render(<MemoryRouter><DividendReceiptPanel event={event} onVoid={onVoid} /></MemoryRouter>); await selectAccount();
    const panel = await screen.findByRole("region", { name: "帳戶收款紀錄歷史" });
    expect(await within(panel).findByText(/直接關聯事件與帳戶/)).toBeVisible(); expect(panel).toHaveTextContent("9223372036854.775807");
    expect(panel).toHaveTextContent("保留稽核記錄相符，付款仍未驗證"); expect(panel).toHaveTextContent("歷史稽核及付款均未驗證");
    expect(panel).toHaveTextContent("本頁包含直接收款"); expect(within(panel).getAllByRole("listitem")).toHaveLength(2);
    expect(within(panel).getAllByText(/原應收識別碼/)).toHaveLength(1);
    expect(screen.queryByRole("button", { name: `核對作廢收款 ${direct.id}` })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: `核對作廢收款 ${receipt.id}` })).toBeDisabled();
    expect(get).not.toHaveBeenCalledWith("/api/v1/dividends/events/{event_id}/accounts/{account_id}/receipts/{receipt_id}/void-inputs", expect.anything());
    expect(onVoid).not.toHaveBeenCalled(); expect(post).not.toHaveBeenCalled();
  });

  it("does not fall back to partial legacy history when the combined read fails", async () => {
    const get = reads(); get.mockImplementation(async request => request === "/api/v1/accounts" ? reply({ items: [account] })
      : { error: { code: "COMBINED_RECEIPT_HISTORY_UNAVAILABLE", message: "synthetic-private-diagnostic" }, response: new Response() });
    renderPanel(); await selectAccount(); expect(await screen.findByRole("alert")).toHaveTextContent("不會省略其中一種紀錄");
    expect(get).not.toHaveBeenCalledWith("/api/v1/dividends/events/{event_id}/accounts/{account_id}/receipts", expect.anything());
    expect(screen.queryByText(/synthetic-private-diagnostic/)).not.toBeInTheDocument();
  });
  it("requires an explicit account and shows original unverified receipt values without writes", async () => {
    const get = reads(); const post = vi.spyOn(api, "POST"); const cache = renderPanel();
    expect(get).not.toHaveBeenCalledWith(path, expect.anything());
    await selectAccount(); const panel = await screen.findByRole("region", { name: "帳戶收款紀錄歷史" });
    expect(await within(panel).findByText(/原事件修訂 2/)).toBeVisible();
    expect(panel).toHaveTextContent("6.000000"); expect(panel).toHaveTextContent("46.800000");
    expect(panel).toHaveTextContent("7.800000000000"); expect(panel).toHaveTextContent("9007199254740993");
    expect(panel).toHaveTextContent("已記錄現金關聯，尚未驗證");
    expect(panel).toHaveTextContent("歷史稽核及付款均未驗證");
    expect(panel).toHaveTextContent("稅費欄位僅為已記錄數值，不代表已確認扣款");
    expect(post).not.toHaveBeenCalled(); expect(cache.getQueryCache().getAll()).toHaveLength(0);
    expect(localStorage.length + sessionStorage.length).toBe(0);
  });

  it("links only the explicitly selected account to its separately read cash view", async () => {
    const other = { ...account, id: "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee", name: "Synthetic other account" };
    const get = reads({ items: [], next_cursor: null });
    get.mockImplementation(async request => request === "/api/v1/accounts" ? reply({ items: [account, other], next_cursor: null }) : reply({ items: [], next_cursor: null }));
    const post = vi.spyOn(api, "POST"); renderPanel();
    expect(screen.queryByRole("link", { name: "查看此帳戶現金與期初" })).not.toBeInTheDocument();
    await selectAccount();
    expect(screen.getByRole("link", { name: "查看此帳戶現金與期初" })).toHaveAttribute("href", `/cash/accounts/${account.id}`);
    expect(screen.getByText(/已記錄原幣淨額不代表已確認的實際餘額/)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: `選擇收款紀錄帳戶 ${other.name}` }));
    expect(screen.getByRole("link", { name: "查看此帳戶現金與期初" })).toHaveAttribute("href", `/cash/accounts/${other.id}`);
    expect(post).not.toHaveBeenCalled(); expect(localStorage.length + sessionStorage.length).toBe(0);
  });

  it("keeps unknown tax distinct from an explicitly recorded zero fee", async () => {
    reads({ items: [{ ...receipt, recorded_tax: null, recorded_fee: "0.000000" }], next_cursor: null });
    renderPanel(); await selectAccount(); const panel = await screen.findByRole("region", { name: "帳戶收款紀錄歷史" });
    expect(await within(panel).findByText(/記錄稅額未知/)).toBeVisible();
    expect(panel).toHaveTextContent("記錄費用 USD 0.000000");
    expect(panel).not.toHaveTextContent("記錄稅額 USD 0.000000");
  });

  it("does not interpret an empty page as confirmed zero or complete history", async () => {
    reads({ items: [], next_cursor: null }); renderPanel(); await selectAccount();
    expect(await screen.findByText(/此頁沒有已記錄的收款；不代表實收為零或歷史完整/)).toBeVisible();
  });

  it("shows a void, absent reversal and negative recorded value without rewriting them", async () => {
    reads({ items: [{ ...receipt, status: "VOID", version: "2", voided_at: "2026-11-07T00:00:00Z",
      cash_scope: "CASH_REVERSAL_NOT_RECORDED", recorded_amount: "-1.250000", fx_rate_hkd: null, received_hkd: null }], next_cursor: null });
    renderPanel(); await selectAccount(); const panel = await screen.findByRole("region", { name: "帳戶收款紀錄歷史" });
    expect(await within(panel).findByText(/已作廢/)).toBeVisible();
    expect(panel).toHaveTextContent("未記錄現金沖銷"); expect(panel).toHaveTextContent("-1.250000");
    expect(panel).toHaveTextContent("港幣金額未知"); expect(panel).toHaveTextContent("記錄匯率未提供");
  });

  it("keeps different currencies as separate records and accepts exact timestamp offsets", async () => {
    const later = { ...receipt, status: "VOID", version: "2", created_at: "2026-11-06T00:00:00.000001Z",
      voided_at: "2026-11-06T08:00:00.000002+08:00", cash_scope: "MATCHING_CASH_REVERSAL_RECORDED_UNVERIFIED" };
    const other = { ...receipt, id: "99999999-9999-4999-8999-999999999999", received_date: "2026-11-04", currency: "HKD",
      recorded_amount: "46.800000", fx_rate_hkd: null, received_hkd: null, cash_scope: "CASH_NOT_RECORDED" };
    reads({ items: [later, other], next_cursor: null }); renderPanel(); await selectAccount();
    const panel = await screen.findByRole("region", { name: "帳戶收款紀錄歷史" });
    expect(await within(panel).findByText(/USD 6.000000/)).toBeVisible();
    expect(within(panel).getByText(/HKD 46.800000/)).toBeVisible();
    expect(panel).toHaveTextContent("已記錄現金沖銷關聯，尚未驗證");
    expect(panel).toHaveTextContent("不同幣別及歷史版本不在此相加");
  });

  it("visibly distinguishes an independently changed event head", async () => {
    reads({ items: [{ ...receipt, current_revision_id: "dddddddd-dddd-4ddd-8ddd-dddddddddddd", current_revision_no: event.version + 1 }], next_cursor: null });
    renderPanel(); await selectAccount();
    expect(await screen.findByText(/收款讀取與事件清單的目前版本不同/)).toBeVisible();
    expect(screen.getByText(/原事件修訂 2/)).toBeVisible();
  });

  it.each([
    { ...receipt, event_id: account.id }, { ...receipt, account_id: event.id },
    { ...receipt, recorded_amount: 0.1 }, { ...receipt, recorded_amount: "0.0000001" },
    { ...receipt, recorded_amount: "9223372036854.775808" }, { ...receipt, recorded_tax: "-1" },
    { ...receipt, currency: "CNY" }, { ...receipt, version: "01" }, { ...receipt, version: "9223372036854775808" },
    { ...receipt, audit_scope: "VERIFIED" }, { ...receipt, history_completeness: "COMPLETE" },
    { ...receipt, current_use_scope: "GRANTED" }, { ...receipt, eligibility_scope: "ESTABLISHED" },
    { ...receipt, status: "VOID", version: "1", voided_at: "2026-11-07T00:00:00Z", cash_scope: "CASH_REVERSAL_NOT_RECORDED" },
    { ...receipt, status: "VOID", voided_at: null }, { ...receipt, status: "ACTIVE", voided_at: "2026-11-07T00:00:00Z" },
    { ...receipt, status: "ACTIVE", cash_scope: "CASH_REVERSAL_NOT_RECORDED" },
    { ...receipt, status: "VOID", voided_at: "2026-11-07T00:00:00Z", cash_scope: "MATCHING_CASH_RECORDED_UNVERIFIED" },
    { ...receipt, status: "VOID", version: "2", created_at: "2026-11-07T00:00:00.000002Z", voided_at: "2026-11-07T08:00:00.000001+08:00", cash_scope: "CASH_REVERSAL_NOT_RECORDED" },
    { ...receipt, revision_id: event.current_revision_id, revision_no: 2 },
    { ...receipt, revision_no: event.version, revision_id: "cccccccc-cccc-4ccc-8ccc-cccccccccccc" },
  ])("rejects unsafe or inconsistent receipt fields", async broken => {
    reads({ items: [broken], next_cursor: null }); renderPanel(); await selectAccount();
    expect(await screen.findByRole("alert")).toHaveTextContent("收款紀錄範圍無法安全核對");
    expect(screen.queryByText(/原事件修訂 2/)).not.toBeInTheDocument();
  });

  it.each([
    [receipt, { ...receipt, id: receipt.id.toUpperCase() }],
    [{ ...receipt, received_date: "2026-11-04" }, { ...receipt, id: "99999999-9999-4999-8999-999999999999" }],
    [receipt, { ...receipt, id: "99999999-9999-4999-8999-999999999999", current_revision_id: "dddddddd-dddd-4ddd-8ddd-dddddddddddd", current_revision_no: event.version + 1 }],
    [receipt, { ...receipt, id: "99999999-9999-4999-8999-999999999999", entitlement_id: "dddddddd-dddd-4ddd-8ddd-dddddddddddd" }],
  ])("rejects duplicate, unordered or mismatched page records", async (...items) => {
    reads({ items, next_cursor: null }); renderPanel(); await selectAccount();
    expect(await screen.findByRole("alert")).toHaveTextContent("收款紀錄範圍無法安全核對");
  });

  it("pages without adding receipt versions or converting decimal strings", async () => {
    const get = reads(); const older = { ...receipt, id: "99999999-9999-4999-8999-999999999999", received_date: "2026-11-04",
      recorded_amount: "9223372036854.775807", fx_rate_hkd: null, received_hkd: null, cash_scope: "CASH_NOT_RECORDED" };
    get.mockImplementation(async (request, options) => {
      if (request === "/api/v1/accounts") return reply({ items: [account], next_cursor: null });
      const query = options as { params: { query: { cursor?: string } } };
      if (request === path) return reply(query.params.query.cursor ? { items: [older], next_cursor: null } : { items: [receipt], next_cursor: "next" });
      throw new Error("Unexpected read");
    });
    renderPanel(); await selectAccount(); expect(await screen.findByText(/原事件修訂 2/)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "下一頁收款紀錄" }));
    expect(await screen.findByText(/9223372036854.775807/)).toBeVisible();
    expect(screen.getByText(/未記錄現金關聯/)).toBeVisible();
    expect(screen.queryByText(/6.000000/)).not.toBeInTheDocument();
  });

  it("discards a late receipt response after another account is selected", async () => {
    const other = { ...account, id: "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee", name: "Synthetic other account" };
    let deliver!: () => void; let signal!: AbortSignal;
    vi.spyOn(api, "GET").mockImplementation(async (request, options) => {
      if (request === "/api/v1/accounts") return reply({ items: [account, other], next_cursor: null });
      const read = options as { signal: AbortSignal; params: { path: { account_id: string } } };
      if (request === path && read.params.path.account_id === account.id) return new Promise(resolve => { signal = read.signal; deliver = () => resolve(reply({ items: [receipt], next_cursor: null })); });
      if (request === path) return reply({ items: [], next_cursor: null });
      throw new Error("Unexpected read");
    });
    renderPanel(); await selectAccount(); await waitFor(() => expect(deliver).toBeTypeOf("function"));
    fireEvent.click(screen.getByRole("button", { name: `選擇收款紀錄帳戶 ${other.name}` }));
    await waitFor(() => expect(signal.aborted).toBe(true)); await act(async () => deliver());
    expect(await screen.findByText(/此頁沒有已記錄的收款/)).toBeVisible();
    expect(screen.queryByText(/原事件修訂 2/)).not.toBeInTheDocument();
  });

  it.each(["account", "legacy", "collapse"] as const)("aborts direct preparation on %s selection without implicitly reading another scope", async change => {
    const other = { ...account, id: "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee", name: "Synthetic other account" };
    const inputPath = "/api/v1/dividends/events/{event_id}/accounts/{account_id}/recorded-receipts/inputs";
    let signal!: AbortSignal; let deliver!: () => void;
    const get = vi.spyOn(api, "GET").mockImplementation(async (request, options) => {
      if (request === "/api/v1/accounts") return reply({ items: [account, other], next_cursor: null });
      if (request === path) return reply({ items: [], next_cursor: null });
      if (request === inputPath) return new Promise(resolve => {
        signal = (options as { signal: AbortSignal }).signal; deliver = () => resolve(reply({}));
      });
      return reply({ items: [], next_cursor: null });
    });
    const onWrite = vi.fn(); render(<MemoryRouter><DividendReceiptPanel event={event} onWrite={onWrite} /></MemoryRouter>);
    await selectAccount(); fireEvent.click(screen.getByRole("button", { name: "準備直接記錄收款" }));
    await waitFor(() => expect(deliver).toBeTypeOf("function"));
    const name = change === "account" ? `選擇收款紀錄帳戶 ${other.name}` : change === "legacy" ? "準備記錄收款" : "收合直接收款準備";
    fireEvent.click(screen.getByRole("button", { name }));
    await waitFor(() => expect(signal.aborted).toBe(true)); await act(async () => deliver());
    expect(screen.queryByRole("region", { name: "核對直接收款輸入" })).not.toBeInTheDocument();
    expect((get.mock.calls as [string, unknown][]).filter(([request]) => request === inputPath)).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "核對後記錄直接收款" })).not.toBeInTheDocument();
    expect(onWrite).not.toHaveBeenCalled();
  });

  it("keeps an earlier page visibly stale when refresh fails", async () => {
    const get = reads({ items: [receipt], next_cursor: "next" }); renderPanel(); await selectAccount();
    expect(await screen.findByText(/原事件修訂 2/)).toBeVisible();
    get.mockImplementation(async request => request === path
      ? { error: { code: "COMBINED_RECEIPT_HISTORY_UNAVAILABLE", message: "synthetic-private-diagnostic" }, response: new Response() }
      : reply({ items: [account], next_cursor: null }));
    fireEvent.click(screen.getByRole("button", { name: "重新載入收款紀錄" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("收款歷史無法安全核對");
    expect(screen.getByText(/以下是上次讀取，尚未重新核對/)).toBeVisible();
    expect(screen.getByRole("button", { name: "下一頁收款紀錄" })).toBeDisabled();
    expect(screen.queryByText(/synthetic-private-diagnostic/)).not.toBeInTheDocument();
  });

  it("labels offline results as stale and disables pagination", async () => {
    reads({ items: [receipt], next_cursor: "next" }); renderPanel(); await selectAccount();
    expect(await screen.findByText(/原事件修訂 2/)).toBeVisible();
    act(() => onlineManager.setOnline(false));
    expect(await screen.findByText(/連線已暫停；顯示的是上次讀取/)).toBeVisible();
    expect(screen.getByRole("button", { name: "下一頁收款紀錄" })).toBeDisabled();
    act(() => onlineManager.setOnline(true));
  });
});
