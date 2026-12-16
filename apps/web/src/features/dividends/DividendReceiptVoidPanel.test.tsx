import { onlineManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { api } from "@spm/contracts";
import { describe, expect, it, vi } from "vitest";
import { DividendReceiptPanel } from "./DividendReceiptPanel";
import { account, event } from "./projection-test-data";
import { combinedReceipt as receipt, inputs, voided } from "./receipt-void-test-data";
import { receipt as direct, inputs as directInputs } from "./direct-receipt-void-test-data";

const historyPath = "/api/v1/dividends/events/{event_id}/accounts/{account_id}/recorded-receipts";
const inputPath = "/api/v1/dividends/events/{event_id}/accounts/{account_id}/receipts/{receipt_id}/void-inputs";
const reply = <T,>(data: T) => ({ data, response: new Response() });
function reads() {
  return vi.spyOn(api, "GET").mockImplementation(async request => {
    if (request === "/api/v1/accounts") return reply({ items: [account], next_cursor: null });
    if (request === historyPath) return reply({ items: [receipt], next_cursor: null });
    if (request === inputPath) return reply(inputs);
    throw new Error("Unexpected read");
  });
}
function show() {
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false } } }); const onVoid = vi.fn();
  render(<QueryClientProvider client={cache}><MemoryRouter><DividendReceiptPanel event={event} onVoid={onVoid} /></MemoryRouter></QueryClientProvider>);
  return { cache, onVoid };
}
async function chooseAccount() { fireEvent.click(await screen.findByRole("button", { name: `選擇收款紀錄帳戶 ${account.name}` })); }
async function chooseReceipt() {
  const select = await screen.findByRole("button", { name: `核對作廢收款 ${receipt.id}` }); await waitFor(() => expect(select).toBeEnabled()); fireEvent.click(select);
}

describe("selecting a recorded receipt for void", () => {
  const directPath = "/api/v1/dividends/events/{event_id}/accounts/{account_id}/recorded-receipts/{receipt_id}/void-inputs";
  it("allows only the direct correction path on mixed history without relaxing the legacy fence", async () => {
    const selected = { ...direct, id: "ffffffff-ffff-4fff-8fff-ffffffffffff" }; const observed = { ...directInputs, receipt: selected };
    const get = vi.spyOn(api, "GET").mockImplementation(async request => request === "/api/v1/accounts" ? reply({ items: [account], next_cursor: null })
      : request === historyPath ? reply({ items: [selected, receipt], next_cursor: null }) : request === directPath ? reply(observed) : Promise.reject(new Error("Unexpected read")));
    const { onVoid, cache } = show(); await chooseAccount();
    const select = await screen.findByRole("button", { name: `核對作廢直接收款 ${selected.id}` }); await waitFor(() => expect(select).toBeEnabled());
    expect(screen.getByRole("button", { name: `核對作廢收款 ${receipt.id}` })).toBeDisabled(); expect(get).not.toHaveBeenCalledWith(directPath, expect.anything());
    fireEvent.click(select); const open = await screen.findByRole("button", { name: "繼續核對並作廢直接收款" }); await waitFor(() => expect(open).toBeEnabled()); fireEvent.click(open);
    expect(onVoid).toHaveBeenCalledWith({ event, account, receipt: selected, inputs: observed }); expect(get).not.toHaveBeenCalledWith(inputPath, expect.anything());
    expect(cache.getQueryCache().getAll()).toHaveLength(0);
  });
  it.each(["changed", "offline", "head", "error"])("disables direct preparation when its history becomes %s", async state => {
    const get = vi.spyOn(api, "GET").mockImplementation(async request => request === "/api/v1/accounts" ? reply({ items: [account], next_cursor: null })
      : request === historyPath ? reply({ items: [direct], next_cursor: null }) : reply(directInputs));
    const { onVoid } = show(); await chooseAccount(); fireEvent.click(await screen.findByRole("button", { name: `核對作廢直接收款 ${direct.id}` }));
    const open = await screen.findByRole("button", { name: "繼續核對並作廢直接收款" }); await waitFor(() => expect(open).toBeEnabled());
    if (state === "offline") {
      try { act(() => onlineManager.setOnline(false)); expect(open).toBeDisabled(); }
      finally { act(() => onlineManager.setOnline(true)); }
    } else {
      get.mockImplementation(async request => request === historyPath ? state === "error"
        ? { error: { code: "COMBINED_RECEIPT_HISTORY_UNAVAILABLE" }, response: new Response() }
        : reply({ items: [{ ...direct, ...(state === "changed" ? { recorded_amount: "6.126000" }
          : { current_revision_id: "77777777-7777-4777-8777-777777777777", current_revision_no: event.version + 1 }) }], next_cursor: null })
        : request === directPath ? reply(directInputs) : reply({ items: [account], next_cursor: null }));
      fireEvent.click(screen.getByRole("button", { name: "重新載入收款紀錄" })); await waitFor(() => expect(open).toBeDisabled());
    }
    expect(onVoid).not.toHaveBeenCalled();
  });
  it("aborts a pending selected direct-void input when the account changes", async () => {
    const other = { ...account, id: "77777777-7777-4777-8777-777777777777", name: "Synthetic other void account" };
    let signal!: AbortSignal; let deliver!: () => void;
    vi.spyOn(api, "GET").mockImplementation(async (request, options) => {
      if (request === "/api/v1/accounts") return reply({ items: [account, other], next_cursor: null });
      if (request === directPath) return new Promise(resolve => { signal = (options as { signal: AbortSignal }).signal; deliver = () => resolve(reply(directInputs)); });
      const selected = (options as { params: { path: { account_id: string } } }).params.path.account_id;
      return reply({ items: selected === account.id ? [direct] : [], next_cursor: null });
    });
    const { onVoid } = show(); await chooseAccount(); fireEvent.click(await screen.findByRole("button", { name: `核對作廢直接收款 ${direct.id}` }));
    await waitFor(() => expect(deliver).toBeTypeOf("function")); fireEvent.click(screen.getByRole("button", { name: `選擇收款紀錄帳戶 ${other.name}` }));
    expect(signal.aborted).toBe(true); await act(async () => deliver());
    expect(screen.queryByRole("region", { name: "核對直接收款作廢輸入" })).not.toBeInTheDocument(); expect(onVoid).not.toHaveBeenCalled();
  });
  it("requires explicit account and receipt selection before reading void inputs", async () => {
    const get = reads(); const post = vi.spyOn(api, "POST"); const { cache, onVoid } = show();
    expect(get).not.toHaveBeenCalledWith(historyPath, expect.anything()); expect(get).not.toHaveBeenCalledWith(inputPath, expect.anything());
    await chooseAccount(); await screen.findByText(/原事件修訂/); expect(get).not.toHaveBeenCalledWith(inputPath, expect.anything());
    await chooseReceipt(); const preparation = await screen.findByRole("region", { name: "核對收款作廢輸入" });
    const open = within(preparation).getByRole("button", { name: "繼續核對並作廢收款" }); await waitFor(() => expect(open).toBeEnabled()); fireEvent.click(open);
    expect(onVoid).toHaveBeenCalledWith({ event, account, receipt, inputs }); expect(post).not.toHaveBeenCalled();
    expect(cache.getQueryCache().getAll()).toHaveLength(0); expect(localStorage.length + sessionStorage.length).toBe(0);
  });

  it("disables a selected scope if refreshed history changes without changing its ID", async () => {
    const get = reads(); const { onVoid } = show(); await chooseAccount(); await chooseReceipt();
    const open = await screen.findByRole("button", { name: "繼續核對並作廢收款" }); await waitFor(() => expect(open).toBeEnabled());
    get.mockImplementation(async request => {
      if (request === "/api/v1/accounts") return reply({ items: [account], next_cursor: null });
      if (request === historyPath) return reply({ items: [{ ...receipt, recorded_amount: "6.126000" }], next_cursor: null });
      if (request === inputPath) return reply(inputs);
      throw new Error("Unexpected read");
    });
    fireEvent.click(screen.getByRole("button", { name: "重新載入收款紀錄" }));
    expect(await screen.findByText(/所選收款與目前歷史不同/)).toBeVisible(); expect(open).toBeDisabled();
    expect(onVoid).not.toHaveBeenCalled();
  });

  it("disables actions while history is offline or independently reports another event head", async () => {
    const get = reads(); show(); await chooseAccount(); await chooseReceipt();
    const open = await screen.findByRole("button", { name: "繼續核對並作廢收款" }); await waitFor(() => expect(open).toBeEnabled());
    act(() => onlineManager.setOnline(false)); await waitFor(() => expect(open).toBeDisabled()); act(() => onlineManager.setOnline(true));
    await waitFor(() => expect(open).toBeEnabled());
    get.mockImplementation(async request => request === historyPath
      ? reply({ items: [{ ...receipt, current_revision_id: "77777777-7777-4777-8777-777777777777", current_revision_no: event.version + 1 }], next_cursor: null })
      : request === inputPath ? reply(inputs) : reply({ items: [account], next_cursor: null }));
    fireEvent.click(screen.getByRole("button", { name: "重新載入收款紀錄" }));
    expect(await screen.findByText(/收款讀取與事件清單的目前版本不同/)).toBeVisible(); expect(open).toBeDisabled();
  });

  it("does not allow selecting an already-voided record", async () => {
    const get = reads(); get.mockImplementation(async request => request === historyPath
      ? reply({ items: [{ ...receipt, status: "VOID", version: "2", voided_at: voided.voided_at,
        cash_scope: "MATCHING_CASH_REVERSAL_RECORDED_UNVERIFIED" }], next_cursor: null })
      : reply({ items: [account], next_cursor: null }));
    show(); await chooseAccount(); expect(await screen.findByRole("button", { name: `核對作廢收款 ${receipt.id}` })).toBeDisabled();
    expect(get).not.toHaveBeenCalledWith(inputPath, expect.anything());
  });
});
