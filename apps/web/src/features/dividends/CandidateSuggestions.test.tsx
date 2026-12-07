import { onlineManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { api } from "@spm/contracts";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CandidateSuggestions } from "./CandidateSuggestions";

const security = "11111111-1111-4111-8111-111111111111";
const pins = [
  { observation_id: "22222222-2222-4222-8222-222222222222", source_sha256: "a".repeat(64) },
  { observation_id: "33333333-3333-4333-8333-333333333333", source_sha256: "b".repeat(64) },
];
const result = { security_id: security, sources: [
  { ...pins[0], provider_id: "eodhd", origin_group: "EODHD", source_currency: "EUR" },
  { ...pins[1], provider_id: "manual", origin_group: "USER_VERIFIED", source_currency: null },
], hints: [{ left_observation_id: pins[0]!.observation_id, right_observation_id: pins[1]!.observation_id,
  reasons: ["DIFFERENT_REPORTED_DPS", "SAME_EX_DATE"] }], scope: "SOURCE_SUGGESTIONS_ONLY", history_completeness: "UNVERIFIED",
current_use_scope: "REVALIDATION_REQUIRED", event_match_scope: "NOT_ESTABLISHED", document_verification: "NOT_ESTABLISHED", eligibility_scope: "NOT_ESTABLISHED" };
const reply = <T,>(data: T) => ({ data, response: new Response() });
function mount() {
  const get = vi.spyOn(api, "GET").mockImplementation(async path => {
    if (path === "/api/v1/auth/csrf") return reply({ csrf_token: "synthetic-csrf-token", expires_at: "2099-01-01T00:00:00Z" });
    throw new Error("Unexpected private read");
  });
  const post = vi.spyOn(api, "POST").mockResolvedValue(reply(result));
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(<QueryClientProvider client={cache}><CandidateSuggestions securityId={security} sources={pins} /></QueryClientProvider>);
  return { get, post, cache, ...view };
}
afterEach(() => { onlineManager.setOnline(true); });

describe("explicit source comparison", () => {
  it("requests only after a choice and displays review hints without saving or caching", async () => {
    const { get, post, cache } = mount();
    expect(get).not.toHaveBeenCalled(); expect(post).not.toHaveBeenCalled();
    const opener = screen.getByRole("button", { name: "比較已列來源" });
    opener.focus(); fireEvent.click(opener);
    const panel = await screen.findByRole("region", { name: "來源比較提示" });
    expect(opener).toHaveFocus(); expect(opener).toHaveAttribute("aria-expanded", "true");
    expect(panel).toHaveTextContent("不會自動合併或建立事件");
    expect(panel).toHaveTextContent("不代表同一事件");
    expect(panel).toHaveTextContent("來源幣別 EUR");
    expect(panel).toHaveTextContent("每股金額不同");
    expect(post).toHaveBeenCalledWith("/api/v1/dividends/observations/suggestions", expect.objectContaining({
      body: { security_id: security, sources: pins }, signal: expect.any(AbortSignal),
      params: { header: expect.objectContaining({ "X-CSRF-Token": "synthetic-csrf-token", "Idempotency-Key": expect.any(String) }) },
    }));
    expect(cache.getQueryCache().getAll()).toHaveLength(0);
    expect(cache.getMutationCache().getAll()).toHaveLength(0);
    expect(localStorage.length + sessionStorage.length).toBe(0);
  });

  it("aborts and hides an obsolete request when a source pin changes", async () => {
    const { post, cache, rerender } = mount();
    let signal: AbortSignal | undefined;
    let resolveOld: ((value: ReturnType<typeof reply<typeof result>>) => void) | undefined;
    post.mockImplementationOnce(async (_path, options) => new Promise(resolve => {
      signal = (options as { signal: AbortSignal }).signal; resolveOld = resolve;
    }));
    fireEvent.click(screen.getByRole("button", { name: "比較已列來源" }));
    await waitFor(() => expect(signal).toBeDefined());
    const changed = [{ ...pins[0]!, source_sha256: "c".repeat(64) }, pins[1]!];
    rerender(<QueryClientProvider client={cache}><CandidateSuggestions securityId={security} sources={changed} /></QueryClientProvider>);
    expect(signal?.aborted).toBe(true);
    expect(screen.queryByRole("region", { name: "來源比較提示" })).not.toBeInTheDocument();
    await act(async () => { resolveOld?.(reply(result)); });
    expect(screen.queryByText("來源幣別 EUR")).not.toBeInTheDocument();
    expect(post).toHaveBeenCalledTimes(1);
  });

  it("hides retained data offline and refuses malformed or private error content", async () => {
    const { post } = mount();
    fireEvent.click(screen.getByRole("button", { name: "比較已列來源" }));
    expect(await screen.findByText(/來源幣別 EUR/)).toBeVisible();
    act(() => onlineManager.setOnline(false));
    expect(await screen.findByText(/連線已暫停/)).toBeVisible();
    expect(screen.queryByText(/來源幣別 EUR/)).not.toBeInTheDocument();
    post.mockRejectedValue(new Error("SYNTHETIC PRIVATE DIAGNOSTIC"));
    act(() => onlineManager.setOnline(true));
    expect(await screen.findByRole("alert")).toHaveTextContent("無法安全核對");
    expect(screen.queryByText(/SYNTHETIC PRIVATE DIAGNOSTIC/)).not.toBeInTheDocument();
  });

  it("rejects a forged response instead of displaying its hint", async () => {
    const { post } = mount();
    post.mockResolvedValueOnce(reply({ ...result, event_match_scope: "ESTABLISHED" }));
    fireEvent.click(screen.getByRole("button", { name: "比較已列來源" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("無法安全核對");
    expect(screen.queryByText(/每股金額不同/)).not.toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "來源比較提示" })).getByRole("button", { name: "重試來源比較" })).toBeVisible();
  });

  it("does not send an obsolete selection after a delayed CSRF read", async () => {
    const { get, post, cache, rerender } = mount();
    let signal: AbortSignal | undefined;
    let resolveCsrf: ((value: ReturnType<typeof reply<{ csrf_token: string; expires_at: string }>>) => void) | undefined;
    get.mockImplementationOnce(async (_path, options) => new Promise(resolve => {
      signal = (options as { signal: AbortSignal }).signal; resolveCsrf = resolve;
    }));
    fireEvent.click(screen.getByRole("button", { name: "比較已列來源" }));
    await waitFor(() => expect(signal).toBeDefined());
    rerender(<QueryClientProvider client={cache}><CandidateSuggestions securityId={security} sources={[pins[0]!]} /></QueryClientProvider>);
    expect(signal?.aborted).toBe(true);
    await act(async () => { resolveCsrf?.(reply({ csrf_token: "synthetic-csrf-token", expires_at: "2099-01-01T00:00:00Z" })); });
    expect(post).not.toHaveBeenCalled();
  });

  it("pages a bounded set of pair hints without claiming completeness", async () => {
    const selected = Array.from({ length: 8 }, (_, i) => ({ observation_id: `aaaaaaaa-aaaa-4aaa-8aaa-${String(i).padStart(12, "0")}`, source_sha256: i.toString().repeat(64) }));
    const allHints = selected.flatMap((left, i) => selected.slice(i + 1).map(right => ({
      left_observation_id: left.observation_id, right_observation_id: right.observation_id, reasons: ["SAME_EX_DATE"],
    })));
    const many = { ...result, sources: selected.map(source => ({ ...source, provider_id: "eodhd", origin_group: "EODHD", source_currency: "USD" })), hints: allHints };
    vi.spyOn(api, "GET").mockResolvedValue(reply({ csrf_token: "synthetic-csrf-token", expires_at: "2099-01-01T00:00:00Z" }));
    vi.spyOn(api, "POST").mockResolvedValue(reply(many));
    render(<CandidateSuggestions securityId={security} sources={selected} />);
    fireEvent.click(screen.getByRole("button", { name: "比較已列來源" }));
    expect(await screen.findByText(/第 1 \/ 2 頁/)).toBeVisible();
    expect(screen.getByRole("list", { name: "來源配對提示" }).children).toHaveLength(25);
    fireEvent.click(screen.getByRole("button", { name: "下一頁提示" }));
    expect(screen.getByText(/第 2 \/ 2 頁/)).toBeVisible();
    expect(screen.getByRole("list", { name: "來源配對提示" }).children).toHaveLength(3);
    fireEvent.click(screen.getByRole("button", { name: "上一頁提示" }));
    expect(screen.getByText(/第 1 \/ 2 頁/)).toBeVisible();
  });

  it("describes an empty hint set without inferring no events", async () => {
    const { post } = mount();
    post.mockResolvedValueOnce(reply({ ...result, hints: [] }));
    fireEvent.click(screen.getByRole("button", { name: "比較已列來源" }));
    expect(await screen.findByText(/沒有可顯示的提示；不代表/)).toBeVisible();
  });

  it.each([
    ["SOURCE_SUGGESTION_SCOPE_CHANGED", "來源與所選證券或原始雜湊不符"],
    ["SOURCE_SUGGESTIONS_UNAVAILABLE", "來源比較無法安全核對"],
  ])("shows a safe recovery message for %s", async (code, message) => {
    const { post } = mount();
    post.mockResolvedValueOnce({ error: { code, message: "synthetic private detail", request_id: "synthetic", details: {} }, response: new Response(null, { status: 409 }) });
    fireEvent.click(screen.getByRole("button", { name: "比較已列來源" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(screen.queryByText(/synthetic private detail/)).not.toBeInTheDocument();
  });

  it("does not compare an incomplete or duplicate selection", () => {
    const { post, cache, rerender } = mount();
    rerender(<QueryClientProvider client={cache}><CandidateSuggestions securityId={security} sources={[pins[0]!]} /></QueryClientProvider>);
    expect(screen.getByRole("button", { name: "比較已列來源" })).toBeDisabled();
    rerender(<QueryClientProvider client={cache}><CandidateSuggestions securityId={security} sources={[pins[0]!, pins[0]!]} /></QueryClientProvider>);
    expect(screen.getByRole("button", { name: "比較已列來源" })).toBeDisabled();
    expect(post).not.toHaveBeenCalled();
  });
});
