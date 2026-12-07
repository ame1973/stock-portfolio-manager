import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { api } from "@spm/contracts";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DividendEventsPage } from "./DividendEventsPage";
import { event } from "./projection-test-data";

const path = "/api/v1/dividends/events/timeline";
const reply = <T,>(data: T) => ({ data, response: new Response() });
function mount() {
  const get = vi.spyOn(api, "GET").mockImplementation(async request => {
    if (request === path) return reply({ items: [event], next_cursor: null });
    if (request === "/api/v1/securities/{id}") return reply({ id: event.security_id, display_ticker: "SYN", exchange_code: "NASDAQ" });
    if (request === "/api/v1/dividends/events" || request === "/api/v1/securities") return reply({ items: [], next_cursor: null });
    throw new Error("Unexpected private read");
  });
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={cache}><MemoryRouter><DividendEventsPage /></MemoryRouter></QueryClientProvider>);
  return { get, cache };
}
afterEach(() => vi.useRealTimers());

describe("calendar within the event workspace", () => {
  it("loads only on request, resets event filters on navigation and discards the panel", async () => {
    vi.setSystemTime(new Date("2026-11-10T12:00:00"));
    const { get, cache } = mount();
    await screen.findByRole("heading", { name: "股息事件", level: 1 });
    expect(get).not.toHaveBeenCalledWith(path, expect.anything());
    fireEvent.click(screen.getByText("篩選股息事件"));
    fireEvent.change(screen.getByLabelText("事件狀態"), { target: { value: "CONFLICT" } });
    fireEvent.click(screen.getByRole("button", { name: "查看股息時間線" }));
    const panel = await screen.findByRole("region", { name: "股息時間線" });
    fireEvent.click(await within(panel).findByRole("button", { name: "查看此時間線事件" }));
    expect(screen.queryByRole("region", { name: "股息時間線" })).not.toBeInTheDocument();
    expect(screen.getByLabelText("事件狀態")).toHaveValue("");
    await waitFor(() => expect(get).toHaveBeenCalledWith("/api/v1/dividends/events", expect.objectContaining({
      params: expect.objectContaining({ query: expect.objectContaining({ q: event.id }) }),
    })));
    await waitFor(() => expect(screen.getByRole("heading", { name: "股息事件", level: 1 })).toHaveFocus());
    expect(cache.getQueryCache().getAll().some(query => JSON.stringify(query.queryKey).includes("timeline"))).toBe(false);
  });

  it("refreshes an open calendar after the editor closes and keeps its selection", async () => {
    vi.setSystemTime(new Date("2026-11-10T12:00:00"));
    const { get } = mount();
    fireEvent.click(screen.getByRole("button", { name: "查看股息時間線" }));
    await screen.findByRole("button", { name: "查看此時間線事件" });
    fireEvent.click(screen.getByRole("button", { name: "2026-11-03，本頁 1 筆" }));
    await screen.findByLabelText("2026-11-04，本頁未查詢");
    const timelineCalls = () => (get.mock.calls as unknown as [string, unknown][]).filter(([name]) => name === path);
    const calls = timelineCalls().length;
    fireEvent.click(screen.getByRole("button", { name: "新增人工股息事件" }));
    const dialog = await screen.findByRole("dialog", { name: "新增人工股息事件" });
    fireEvent.click(within(dialog).getByRole("button", { name: "關閉編輯" }));
    await waitFor(() => expect(timelineCalls().length).toBeGreaterThan(calls));
    expect(await screen.findByText(/已選 2026-11-03/)).toBeVisible();
    expect(timelineCalls().at(-1)).toEqual([path, expect.objectContaining({ params: { query: expect.objectContaining({
      from_date: "2026-11-03", to_date: "2026-11-03", cursor: undefined,
    }) } })]);
    expect(screen.getByRole("table", { name: "2026-11 已記錄除淨日" })).toBeVisible();
  });
});
