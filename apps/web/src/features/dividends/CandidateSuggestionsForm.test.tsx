import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router";
import { api } from "@spm/contracts";
import { expect, it, vi } from "vitest";
import { CandidateCreateForm } from "./CandidateForm";

const security = { id: "11111111-1111-4111-8111-111111111111", name: "Synthetic selected security", display_ticker: "SYN", exchange_code: "NASDAQ", quote_currency: "USD" };
const first = { observation_id: "22222222-2222-4222-8222-222222222222", source_sha256: "a".repeat(64) };
const second = { observation_id: "33333333-3333-4333-8333-333333333333", source_sha256: "b".repeat(64) };
const result = { security_id: security.id, sources: [
  { ...first, provider_id: "eodhd", origin_group: "EODHD", source_currency: "EUR" },
  { ...second, provider_id: "manual", origin_group: "USER_VERIFIED", source_currency: null },
], hints: [{ left_observation_id: first.observation_id, right_observation_id: second.observation_id, reasons: ["SAME_EX_DATE"] }],
scope: "SOURCE_SUGGESTIONS_ONLY", history_completeness: "UNVERIFIED", current_use_scope: "REVALIDATION_REQUIRED",
event_match_scope: "NOT_ESTABLISHED", document_verification: "NOT_ESTABLISHED", eligibility_scope: "NOT_ESTABLISHED" };
const reply = <T,>(data: T) => ({ data, response: new Response() });

it("compares explicitly entered source pins without changing form terms or association reasons", async () => {
  vi.spyOn(api, "GET").mockImplementation(async path => {
    if (path === "/api/v1/auth/csrf") return reply({ csrf_token: "synthetic-csrf-token", expires_at: "2099-01-01T00:00:00Z" });
    if (path === "/api/v1/securities") return reply({ items: [security], next_cursor: null });
    if (path === "/api/v1/securities/{id}") return reply(security);
    throw new Error("Unexpected private read");
  });
  const post = vi.spyOn(api, "POST").mockResolvedValue(reply(result));
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={cache}><MemoryRouter><CandidateCreateForm onSaved={vi.fn()} onCancel={vi.fn()} /></MemoryRouter></QueryClientProvider>);
  await screen.findByRole("option", { name: "SYN / NASDAQ — Synthetic selected security" });
  fireEvent.change(screen.getByLabelText("候選證券", { exact: true }), { target: { value: security.id } });
  for (const [index, pin] of [first, second].entries()) {
    fireEvent.click(screen.getByRole("button", { name: "新增來源關聯" }));
    fireEvent.change(screen.getByLabelText(`來源 ${index + 1} 觀測識別碼`), { target: { value: pin.observation_id } });
    fireEvent.change(screen.getByLabelText(`來源 ${index + 1} 原始雜湊`), { target: { value: pin.source_sha256 } });
    fireEvent.change(screen.getByLabelText(`來源 ${index + 1} 關聯依據`), { target: { value: `Synthetic reason ${index + 1}` } });
  }
  expect(post).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "比較已列來源" }));
  expect(await screen.findByText(/來源幣別 EUR/)).toBeVisible();
  expect(screen.getByLabelText("來源 1 關聯依據")).toHaveValue("Synthetic reason 1");
  expect(screen.getByLabelText("來源 2 關聯依據")).toHaveValue("Synthetic reason 2");
  expect(screen.getByLabelText("候選每股金額（選填）")).toHaveValue("");
  expect(screen.getByLabelText("候選股息幣別")).toHaveValue("");
  expect(screen.getByLabelText("候選除淨日（選填）")).toHaveValue("");
  expect(cache.getMutationCache().getAll()).toHaveLength(0);
  expect(JSON.stringify(cache.getQueryCache().getAll().map(query => query.state.data))).not.toContain(first.source_sha256);
  expect(localStorage.length + sessionStorage.length).toBe(0);
  fireEvent.change(screen.getByLabelText("來源 1 關聯依據"), { target: { value: "Updated synthetic reason" } });
  expect(screen.getByRole("region", { name: "來源比較提示" })).toBeVisible();
  expect(post).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole("button", { name: "移除來源 2 關聯" }));
  expect(screen.queryByRole("region", { name: "來源比較提示" })).not.toBeInTheDocument();
  expect(screen.getByLabelText("來源 1 關聯依據")).toHaveValue("Updated synthetic reason");
});
