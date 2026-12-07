import { onlineManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { api } from "@spm/contracts";
import { afterEach, describe, expect, it, vi } from "vitest";
import { DividendDeclarationPreview } from "./DividendDeclarationPreview";
import { event } from "./projection-test-data";

const path = "/api/v1/dividends/events/{event_id}/declaration-preview";
const reply = <T,>(data: T) => ({ data, response: new Response() });
function mount() {
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const get = vi.spyOn(api, "GET").mockImplementation(async request => {
    if (request === "/api/v1/auth/csrf") return reply({ csrf_token: "synthetic-csrf-token", expires_at: "2099-01-01T00:00:00Z" });
    throw new Error("Unexpected private read");
  });
  const post = vi.spyOn(api, "POST").mockImplementation(async (_path, options) => {
    const body = (options as { body: { event_id: string; revision_id: string; revision_no: number; claims: Array<{ kind: string; citation: { id: string; citation: string; reason: string; url: string | null }; source: unknown }> } }).body;
    return reply({ ...body, security_id: event.security_id, state: body.claims.length ? "OWNER_REPORTED_DECLARED" : "UNKNOWN",
      claims: body.claims.map(item => ({ ...item, citation: { ...item.citation, url: null, url_withheld: !!item.citation.url } })),
      scope: "CITED_INPUT_ONLY", history_completeness: "UNVERIFIED", source_visibility_scope: "OWNER_VISIBLE_V1_WHEN_PINNED",
      source_link_scope: "NOT_ESTABLISHED", current_use_scope: "REVALIDATION_REQUIRED", document_verification: "NOT_ESTABLISHED",
      eligibility_scope: "NOT_ESTABLISHED", payment_scope: "NOT_ESTABLISHED" });
  });
  const view = render(<QueryClientProvider client={cache}><MemoryRouter><DividendDeclarationPreview event={event} disabled={false} /></MemoryRouter></QueryClientProvider>);
  return { cache, get, post, ...view };
}
function fillClaim() {
  fireEvent.click(screen.getByRole("button", { name: "新增引用解讀" }));
  fireEvent.change(screen.getByLabelText("引用 1 類型"), { target: { value: "DECLARED" } });
  fireEvent.change(screen.getByLabelText("引用 1 參考"), { target: { value: "Synthetic declaration reference" } });
  fireEvent.change(screen.getByLabelText("引用 1 解讀依據"), { target: { value: "Synthetic reviewed declaration." } });
  fireEvent.change(screen.getByLabelText("引用 1 網址（選填）"), { target: { value: "https://example.test/document?private=synthetic-secret" } });
}
afterEach(() => { onlineManager.setOnline(true); });

describe("temporary declaration comparison", () => {
  it("only sends explicit claims and keeps private inputs and results out of caches", async () => {
    const { cache, get, post } = mount();
    expect(get).not.toHaveBeenCalled(); expect(post).not.toHaveBeenCalled();
    fillClaim();
    fireEvent.click(screen.getByRole("button", { name: "比較已輸入解讀" }));
    const result = await screen.findByRole("region", { name: "暫時宣告比較結果" });
    expect(await within(result).findByText(/使用者記為宣告/)).toBeVisible();
    expect(result).toHaveTextContent("沒有儲存");
    expect(post).toHaveBeenCalledWith(path, expect.objectContaining({ params: expect.objectContaining({
      path: { event_id: event.id }, header: expect.objectContaining({ "If-Match": `"${event.version}"`, "X-CSRF-Token": "synthetic-csrf-token" }),
    }), body: expect.objectContaining({ event_id: event.id, revision_id: event.current_revision_id, revision_no: event.version }), signal: expect.any(AbortSignal) }));
    expect(cache.getQueryCache().getAll()).toHaveLength(0);
    expect(cache.getMutationCache().getAll()).toHaveLength(0);
    expect(localStorage.length + sessionStorage.length).toBe(0);
    expect(screen.getByLabelText("引用 1 網址（選填）")).toHaveValue("https://example.test/document?private=synthetic-secret");
  });

  it("requires an explicit choice when comparing an empty claim selection", async () => {
    const { post } = mount();
    fireEvent.click(screen.getByRole("button", { name: "比較已輸入解讀" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("請確認不列引用");
    expect(post).not.toHaveBeenCalled();
    fireEvent.click(screen.getByLabelText("我確認本次不列引用；不代表沒有其他來源。"));
    fireEvent.click(screen.getByRole("button", { name: "比較已輸入解讀" }));
    expect(await screen.findByText(/未知；所選引用/)).toBeVisible();
    expect(post).toHaveBeenCalledWith(path, expect.objectContaining({ body: expect.objectContaining({ claims: [] }) }));
  });

  it("aborts an obsolete comparison when a form input changes", async () => {
    const { post } = mount(); let signal: AbortSignal | undefined;
    post.mockImplementationOnce(async (_path, options) => new Promise(() => { signal = (options as { signal: AbortSignal }).signal; }));
    fillClaim(); fireEvent.click(screen.getByRole("button", { name: "比較已輸入解讀" }));
    await waitFor(() => expect(signal).toBeDefined());
    fireEvent.change(screen.getByLabelText("引用 1 解讀依據"), { target: { value: "Updated synthetic review." } });
    expect(signal?.aborted).toBe(true);
    expect(screen.queryByRole("region", { name: "暫時宣告比較結果" })).not.toBeInTheDocument();
    expect(screen.getByLabelText("引用 1 解讀依據")).toHaveValue("Updated synthetic review.");
  });

  it("keeps the form but hides old results when the event scope changes", async () => {
    const { cache, rerender, post } = mount(); fillClaim();
    fireEvent.click(screen.getByRole("button", { name: "比較已輸入解讀" }));
    expect(await screen.findByRole("region", { name: "暫時宣告比較結果" })).toBeVisible();
    rerender(<QueryClientProvider client={cache}><MemoryRouter><DividendDeclarationPreview event={{ ...event, version: event.version + 1 }} disabled={false} /></MemoryRouter></QueryClientProvider>);
    expect(screen.getByRole("alert")).toHaveTextContent("事件版本已變更");
    expect(screen.getByLabelText("引用 1 參考")).toHaveValue("Synthetic declaration reference");
    expect(screen.getByRole("button", { name: "比較已輸入解讀" })).toBeDisabled();
    expect(screen.queryByRole("region", { name: "暫時宣告比較結果" })).not.toBeInTheDocument();
    expect(post).toHaveBeenCalledTimes(1);
  });

  it("hides stale results offline and displays only safe error text", async () => {
    const { post } = mount(); fillClaim();
    fireEvent.click(screen.getByRole("button", { name: "比較已輸入解讀" }));
    await screen.findByText(/使用者記為宣告/);
    act(() => onlineManager.setOnline(false));
    expect(await screen.findByText(/連線已暫停/)).toBeVisible();
    expect(screen.queryByText(/使用者記為宣告/)).not.toBeInTheDocument();
    post.mockRejectedValue(new Error("SYNTHETIC PRIVATE DIAGNOSTIC"));
    act(() => onlineManager.setOnline(true));
    expect(await screen.findByRole("alert")).toHaveTextContent("無法安全核對");
    expect(screen.queryByText(/SYNTHETIC PRIVATE DIAGNOSTIC/)).not.toBeInTheDocument();
  });

  it("does not display a forged response or change the entered claims", async () => {
    const { post } = mount();
    post.mockResolvedValueOnce(reply({ scope: "VERIFIED", message: "synthetic-private" }));
    fillClaim(); fireEvent.click(screen.getByRole("button", { name: "比較已輸入解讀" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("無法安全核對");
    expect(screen.queryByText(/synthetic-private/)).not.toBeInTheDocument();
    expect(within(screen.getByRole("form", { name: "宣告與估算比較" })).getByLabelText("引用 1 參考")).toHaveValue("Synthetic declaration reference");
  });
});
