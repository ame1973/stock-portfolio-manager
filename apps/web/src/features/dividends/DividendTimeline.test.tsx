import { onlineManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { api } from "@spm/contracts";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DividendTimeline } from "./DividendTimeline";
import { event } from "./projection-test-data";

const path = "/api/v1/dividends/events/timeline";
const recorded = { ...event, pay_date: "2026-11-18" };
const reply = <T,>(data: T) => ({ data, response: new Response() });
const cursor = (day: string, id: string) => btoa(JSON.stringify([day, id])).replace(/\+/g, "-").replace(/\//g, "_");
function mount(value: unknown = { items: [recorded], next_cursor: null }, disabled = false) {
  const get = vi.spyOn(api, "GET").mockImplementation(async request => {
    if (request === path) return reply(value);
    if (request === "/api/v1/securities/{id}") return reply({ id: recorded.security_id, display_ticker: "SYN", exchange_code: "NASDAQ" });
    throw new Error("Unexpected private read");
  });
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const onOpenEvent = vi.fn();
  const view = render(<QueryClientProvider client={cache}><DividendTimeline onOpenEvent={onOpenEvent} disabled={disabled} /></QueryClientProvider>);
  return { get, cache, onOpenEvent, ...view };
}
afterEach(() => { vi.useRealTimers(); onlineManager.setOnline(true); });

describe("recorded dividend calendar", () => {
  it("shows the current page by recorded ex-date and opens the selected event without caching the timeline", async () => {
    vi.setSystemTime(new Date("2026-11-10T12:00:00"));
    const { cache, get, onOpenEvent } = mount();
    const panel = screen.getByRole("region", { name: "股息時間線" });
    expect(await within(panel).findByText("SYN / NASDAQ")).toBeVisible();
    expect(within(panel).getByRole("table", { name: "2026-11 已記錄除淨日" })).toBeVisible();
    expect(within(panel).getByLabelText("2026-11-03，本頁 1 筆")).toBeVisible();
    expect(panel).toHaveTextContent("未知日期不列入");
    expect(panel).toHaveTextContent("不代表付款、收入或持倉資格");
    expect(get).toHaveBeenCalledWith(path, expect.objectContaining({ params: { query: expect.objectContaining({
      date_basis: "EX_DATE", from_date: "2026-11-01", to_date: "2026-11-30", limit: 25,
    }) }, signal: expect.any(AbortSignal) }));
    fireEvent.click(within(panel).getByRole("button", { name: "查看此時間線事件" }));
    expect(onOpenEvent).toHaveBeenCalledWith(recorded.id);
    expect(cache.getQueryCache().getAll().some(query => JSON.stringify(query.queryKey).includes("timeline"))).toBe(false);
    expect(localStorage.length + sessionStorage.length).toBe(0);
  });

  it("selects an exact day without inferring other days are empty and preserves focus", async () => {
    vi.setSystemTime(new Date("2026-11-10T12:00:00"));
    const { get } = mount();
    await screen.findByText("SYN / NASDAQ");
    const day = screen.getByRole("button", { name: "2026-11-03，本頁 1 筆" });
    day.focus(); fireEvent.click(day);
    expect(day).toHaveFocus(); expect(day).toHaveAttribute("aria-pressed", "true");
    await waitFor(() => expect(get).toHaveBeenCalledWith(path, expect.objectContaining({ params: { query: expect.objectContaining({
      date_basis: "EX_DATE", from_date: "2026-11-03", to_date: "2026-11-03", cursor: undefined,
    }) } })));
    expect(await screen.findByLabelText("2026-11-04，本頁未查詢")).toBeVisible();
    expect(screen.getByText(/已選 2026-11-03/)).toBeVisible();
    fireEvent.click(day);
    await waitFor(() => expect(get).toHaveBeenLastCalledWith(path, expect.objectContaining({ params: { query: expect.objectContaining({
      from_date: "2026-11-01", to_date: "2026-11-30", cursor: undefined,
    }) } })));
    expect(day).toHaveAttribute("aria-pressed", "false");
  });

  it("aborts an obsolete day read and hides its page while selecting another day", async () => {
    vi.setSystemTime(new Date("2026-11-10T12:00:00"));
    const { get } = mount(); await screen.findByText("SYN / NASDAQ");
    let signal: AbortSignal | undefined;
    let finish: ((value: ReturnType<typeof reply<{ items: (typeof recorded)[]; next_cursor: null }>>) => void) | undefined;
    get.mockImplementation(async (request, options) => {
      if (request !== path) return reply({ id: recorded.security_id, display_ticker: "SYN", exchange_code: "NASDAQ" });
      const input = options as { signal: AbortSignal; params: { query: { from_date: string } } };
      if (input.params.query.from_date === "2026-11-03") return new Promise(resolve => { signal = input.signal; finish = resolve; });
      return reply({ items: [], next_cursor: null });
    });
    fireEvent.click(screen.getByRole("button", { name: "2026-11-03，本頁 1 筆" }));
    await waitFor(() => expect(signal).toBeDefined());
    expect(screen.queryByText("SYN / NASDAQ")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "2026-11-04，本頁數量尚未核對" }));
    expect(signal?.aborted).toBe(true);
    expect(await screen.findByText(/此頁沒有已記錄的事件日期/)).toBeVisible();
    await act(async () => { finish?.(reply({ items: [recorded], next_cursor: null })); });
    expect(screen.queryByText("SYN / NASDAQ")).not.toBeInTheDocument();
    expect(get).toHaveBeenLastCalledWith(path, expect.objectContaining({ params: { query: expect.objectContaining({
      from_date: "2026-11-04", to_date: "2026-11-04", cursor: undefined,
    }) } }));
  });

  it("clears the selected day when the date basis or month changes", async () => {
    vi.setSystemTime(new Date("2026-11-10T12:00:00"));
    const { get } = mount(); await screen.findByText("SYN / NASDAQ");
    fireEvent.click(screen.getByRole("button", { name: "2026-11-03，本頁 1 筆" }));
    await screen.findByLabelText("2026-11-04，本頁未查詢");
    fireEvent.change(screen.getByLabelText("時間線日期依據"), { target: { value: "PAY_DATE" } });
    expect(await screen.findByLabelText("2026-11-18，本頁 1 筆")).toBeVisible();
    expect(screen.queryByText(/已選 2026-11-03/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "2026-11-18，本頁 1 筆" }));
    await screen.findByLabelText("2026-11-03，本頁未查詢");
    get.mockImplementation(async request => request === path ? reply({ items: [], next_cursor: null })
      : reply({ id: recorded.security_id, display_ticker: "SYN", exchange_code: "NASDAQ" }));
    fireEvent.change(screen.getByLabelText("時間線月份"), { target: { value: "2026-12" } });
    expect(await screen.findByText(/此頁沒有已記錄的事件日期/)).toBeVisible();
    expect(screen.queryByText(/已選 2026-11-18/)).not.toBeInTheDocument();
    expect(get).toHaveBeenLastCalledWith(path, expect.objectContaining({ params: { query: expect.objectContaining({
      date_basis: "PAY_DATE", from_date: "2026-12-01", to_date: "2026-12-31", cursor: undefined,
    }) } }));
  });

  it("switches basis and month, hides the old page, and aborts superseded reads", async () => {
    vi.setSystemTime(new Date("2026-11-10T12:00:00"));
    const { get } = mount();
    await screen.findByText("SYN / NASDAQ");
    let signal: AbortSignal | undefined;
    get.mockImplementation(async (request, options) => {
      if (request !== path) return reply({ id: recorded.security_id, display_ticker: "SYN", exchange_code: "NASDAQ" });
      const input = options as { signal: AbortSignal; params: { query: { date_basis: string; from_date: string } } };
      if (input.params.query.date_basis === "PAY_DATE" && input.params.query.from_date === "2026-11-01") return new Promise(() => { signal = input.signal; });
      return reply({ items: [], next_cursor: null });
    });
    fireEvent.change(screen.getByLabelText("時間線日期依據"), { target: { value: "PAY_DATE" } });
    await waitFor(() => expect(signal).toBeDefined());
    expect(screen.queryByText("SYN / NASDAQ")).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("時間線月份"), { target: { value: "2026-12" } });
    expect(signal?.aborted).toBe(true);
    expect(await screen.findByText(/此頁沒有已記錄的事件日期/)).toBeVisible();
    expect(get).toHaveBeenLastCalledWith(path, expect.objectContaining({ params: { query: expect.objectContaining({
      date_basis: "PAY_DATE", from_date: "2026-12-01", to_date: "2026-12-31", cursor: undefined,
    }) }, signal: expect.any(AbortSignal) }));
  });

  it("places events at the recorded payment date without calling it payment or an estimate", async () => {
    vi.setSystemTime(new Date("2026-11-10T12:00:00"));
    mount(); await screen.findByText("SYN / NASDAQ");
    fireEvent.change(screen.getByLabelText("時間線日期依據"), { target: { value: "PAY_DATE" } });
    expect(await screen.findByRole("table", { name: "2026-11 已記錄付款日" })).toBeVisible();
    expect(screen.getByLabelText("2026-11-18，本頁 1 筆")).toBeVisible();
    expect(screen.getByLabelText("2026-11-03，本頁 0 筆")).toBeVisible();
    expect(screen.getByRole("listitem")).toHaveTextContent("付款日 2026-11-18；特別股息");
    expect(screen.getByText(/目前未區分已宣告與估算/)).toBeVisible();
  });

  it("keeps page counts partial and resets pagination when the basis changes", async () => {
    vi.setSystemTime(new Date("2026-11-10T12:00:00"));
    const many = Array.from({ length: 25 }, (_, index) => ({ ...recorded,
      id: `a1111111-1111-4111-8111-${String(25 - index).padStart(12, "0")}`,
      current_revision_id: `b2222222-2222-4222-8222-${String(25 - index).padStart(12, "0")}` }));
    const first = { items: many, next_cursor: cursor(recorded.ex_date, many.at(-1)!.id) };
    const { get } = mount(first);
    expect(await screen.findByText(/第 1 頁/)).toBeVisible();
    expect(screen.getByLabelText("2026-11-03，本頁 25 筆")).toBeVisible();
    expect(screen.getByText(/還有下一頁/)).toBeVisible();
    get.mockImplementation(async (request, options) => {
      if (request !== path) return reply({ id: recorded.security_id, display_ticker: "SYN", exchange_code: "NASDAQ" });
      const query = (options as { params: { query: { cursor?: string; date_basis: string } } }).params.query;
      return reply(query.cursor ? { items: [], next_cursor: null } : query.date_basis === "PAY_DATE" ? { items: [], next_cursor: null } : first);
    });
    fireEvent.click(screen.getByRole("button", { name: "下一頁時間線" }));
    expect(await screen.findByText(/第 2 頁/)).toBeVisible();
    fireEvent.change(screen.getByLabelText("時間線日期依據"), { target: { value: "PAY_DATE" } });
    expect(await screen.findByText(/第 1 頁/)).toBeVisible();
    expect(get).toHaveBeenLastCalledWith(path, expect.objectContaining({ params: { query: expect.objectContaining({ date_basis: "PAY_DATE", cursor: undefined }) } }));
  });

  it("restarts pagination when selecting a day from a later page", async () => {
    vi.setSystemTime(new Date("2026-11-10T12:00:00"));
    const many = Array.from({ length: 25 }, (_, index) => ({ ...recorded,
      id: `a1111111-1111-4111-8111-${String(25 - index).padStart(12, "0")}`,
      current_revision_id: `b2222222-2222-4222-8222-${String(25 - index).padStart(12, "0")}` }));
    const first = { items: many, next_cursor: cursor(recorded.ex_date, many.at(-1)!.id) };
    const { get } = mount(first); await screen.findByText(/第 1 頁/);
    get.mockImplementation(async (request, options) => {
      if (request !== path) return reply({ id: recorded.security_id, display_ticker: "SYN", exchange_code: "NASDAQ" });
      const query = (options as { params: { query: { cursor?: string; from_date: string } } }).params.query;
      if (query.cursor) return reply({ items: [], next_cursor: null });
      return reply(query.from_date === "2026-11-03" ? { items: [recorded], next_cursor: null } : first);
    });
    fireEvent.click(screen.getByRole("button", { name: "下一頁時間線" }));
    expect(await screen.findByText(/第 2 頁/)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "2026-11-03，本頁 0 筆" }));
    expect(await screen.findByText(/第 1 頁/)).toBeVisible();
    expect(get).toHaveBeenCalledWith(path, expect.objectContaining({ params: { query: expect.objectContaining({
      from_date: "2026-11-03", to_date: "2026-11-03", cursor: undefined,
    }) } }));
  });

  it("keeps a selected day bounded across server continuation pages", async () => {
    vi.setSystemTime(new Date("2026-11-10T12:00:00"));
    const many = Array.from({ length: 25 }, (_, index) => ({ ...recorded,
      id: `a1111111-1111-4111-8111-${String(25 - index).padStart(12, "0")}`,
      current_revision_id: `b2222222-2222-4222-8222-${String(25 - index).padStart(12, "0")}` }));
    const nextCursor = cursor(recorded.ex_date, many.at(-1)!.id);
    const first = { items: many, next_cursor: nextCursor };
    const last = { ...recorded, id: "a1111111-1111-4111-8111-000000000000", current_revision_id: "b2222222-2222-4222-8222-000000000000" };
    const { get } = mount(first); await screen.findByText(/第 1 頁/);
    get.mockImplementation(async (request, options) => {
      if (request !== path) return reply({ id: recorded.security_id, display_ticker: "SYN", exchange_code: "NASDAQ" });
      const query = (options as { params: { query: { cursor?: string } } }).params.query;
      return reply(query.cursor ? { items: [last], next_cursor: null } : first);
    });
    fireEvent.click(screen.getByRole("button", { name: "2026-11-03，本頁 25 筆" }));
    await screen.findByLabelText("2026-11-04，本頁未查詢");
    fireEvent.click(screen.getByRole("button", { name: "下一頁時間線" }));
    expect(await screen.findByText(/第 2 頁/)).toBeVisible();
    expect(screen.getByLabelText("2026-11-03，本頁 1 筆")).toBeVisible();
    expect(get).toHaveBeenCalledWith(path, expect.objectContaining({ params: { query: expect.objectContaining({
      from_date: "2026-11-03", to_date: "2026-11-03", cursor: nextCursor,
    }) } }));
  });

  it("can return to the first page after an invalid continuation", async () => {
    vi.setSystemTime(new Date("2026-11-10T12:00:00"));
    const many = Array.from({ length: 25 }, (_, index) => ({ ...recorded,
      id: `a1111111-1111-4111-8111-${String(25 - index).padStart(12, "0")}`,
      current_revision_id: `b2222222-2222-4222-8222-${String(25 - index).padStart(12, "0")}` }));
    const first = { items: many, next_cursor: cursor(recorded.ex_date, many.at(-1)!.id) };
    const { get } = mount(first); await screen.findByText(/第 1 頁/);
    get.mockImplementation(async (request, options) => {
      if (request !== path) return reply({ id: recorded.security_id, display_ticker: "SYN", exchange_code: "NASDAQ" });
      const query = (options as { params: { query: { cursor?: string } } }).params.query;
      return reply(query.cursor ? { items: [many[0]], next_cursor: null } : first);
    });
    fireEvent.click(screen.getByRole("button", { name: "下一頁時間線" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("無法安全核對");
    fireEvent.click(screen.getByRole("button", { name: "回到時間線第一頁" }));
    expect(await screen.findByText(/第 1 頁/)).toBeVisible();
  });

  it("does not fetch an invalid month or expose a forged response", async () => {
    vi.setSystemTime(new Date("2026-11-10T12:00:00"));
    const { get } = mount(); await screen.findByText("SYN / NASDAQ");
    const count = get.mock.calls.length;
    fireEvent.change(screen.getByLabelText("時間線月份"), { target: { value: "" } });
    expect(await screen.findByRole("alert")).toHaveTextContent("請選擇有效月份");
    expect(screen.queryByText("SYN / NASDAQ")).not.toBeInTheDocument();
    expect(get.mock.calls.length).toBe(count);
    get.mockImplementation(async () => reply({ items: [{ ...recorded, eligibility_scope: "ESTABLISHED" }], next_cursor: null }));
    fireEvent.change(screen.getByLabelText("時間線月份"), { target: { value: "2026-12" } });
    expect(await screen.findByRole("alert")).toHaveTextContent("無法安全核對");
    expect(get.mock.calls.length).toBe(count + 1);
    expect(screen.queryByText(recorded.id)).not.toBeInTheDocument();
  });

  it("preserves decimal text and aborts its private read on unmount", async () => {
    vi.setSystemTime(new Date("2026-11-10T12:00:00"));
    const { get, unmount } = mount({ items: [{ ...recorded, dps: "92233720368.54775807" }], next_cursor: null });
    expect(await screen.findByText(/92233720368\.54775807/)).toBeVisible();
    let signal: AbortSignal | undefined;
    get.mockImplementation(async (_request, options) => new Promise(() => { signal = (options as { signal: AbortSignal }).signal; }));
    fireEvent.click(screen.getByRole("button", { name: "重新載入時間線" }));
    await waitFor(() => expect(signal).toBeDefined());
    expect(screen.queryByText(/92233720368\.54775807/)).not.toBeInTheDocument();
    unmount(); expect(signal?.aborted).toBe(true);
  });

  it("hides stale data offline and on error; navigation is disabled while editing", async () => {
    vi.setSystemTime(new Date("2026-11-10T12:00:00"));
    const { get } = mount(undefined, true);
    expect((await screen.findByRole("button", { name: "查看此時間線事件" }))).toBeDisabled();
    act(() => onlineManager.setOnline(false));
    expect(await screen.findByText(/連線已暫停/)).toBeVisible();
    expect(screen.queryByText("SYN / NASDAQ")).not.toBeInTheDocument();
    get.mockRejectedValue(new Error("SYNTHETIC PRIVATE DIAGNOSTIC"));
    act(() => onlineManager.setOnline(true));
    expect(await screen.findByRole("alert")).toHaveTextContent("無法安全核對");
    expect(screen.queryByText(/SYNTHETIC PRIVATE DIAGNOSTIC/)).not.toBeInTheDocument();
    expect(screen.queryByText("SYN / NASDAQ")).not.toBeInTheDocument();
  });
});
