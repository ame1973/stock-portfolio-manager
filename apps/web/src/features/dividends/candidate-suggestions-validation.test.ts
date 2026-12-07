import { describe, expect, it } from "vitest";
import { checkedSourceSuggestions, sourceSuggestionRequest } from "./candidate-suggestions-validation";

const security = "11111111-1111-4111-8111-111111111111";
const pins = [
  { observation_id: "22222222-2222-4222-8222-222222222222", source_sha256: "a".repeat(64) },
  { observation_id: "33333333-3333-4333-8333-333333333333", source_sha256: "b".repeat(64) },
  { observation_id: "44444444-4444-4444-8444-444444444444", source_sha256: "c".repeat(64) },
];
const request = { security_id: security, sources: pins };
const sources = [
  { ...pins[0]!, provider_id: "eodhd", origin_group: "EODHD", source_currency: "EUR" },
  { ...pins[1]!, provider_id: "manual", origin_group: "USER_VERIFIED", source_currency: null },
  { ...pins[2]!, provider_id: "yfinance", origin_group: "YAHOO", source_currency: "USD" },
];
const hints = [
  { left_observation_id: pins[0]!.observation_id, right_observation_id: pins[1]!.observation_id, reasons: ["DIFFERENT_REPORTED_DPS", "SAME_EX_DATE"] },
  { left_observation_id: pins[1]!.observation_id, right_observation_id: pins[2]!.observation_id, reasons: ["POSSIBLE_DATE_MISMATCH"] },
];
const result = { security_id: security, sources, hints, scope: "SOURCE_SUGGESTIONS_ONLY", history_completeness: "UNVERIFIED",
  current_use_scope: "REVALIDATION_REQUIRED", event_match_scope: "NOT_ESTABLISHED", document_verification: "NOT_ESTABLISHED", eligibility_scope: "NOT_ESTABLISHED" };

describe("selected-source suggestion validation", () => {
  it("normalizes and sorts only valid distinct explicit pins", () => {
    expect(sourceSuggestionRequest(security.toUpperCase(), [pins[2]!, { ...pins[0]!, observation_id: ` ${pins[0]!.observation_id.toUpperCase()} ` }, pins[1]!])).toEqual(request);
    expect(sourceSuggestionRequest(security, pins.slice(0, 1))).toBeNull();
    expect(sourceSuggestionRequest("invalid", pins)).toBeNull();
    expect(sourceSuggestionRequest(security, [pins[0]!, { ...pins[0]!, observation_id: pins[0]!.observation_id.toUpperCase() }])).toBeNull();
    expect(sourceSuggestionRequest(security, [pins[0]!, { ...pins[1]!, source_sha256: "b".repeat(64) + "\n" }])).toBeNull();
    expect(sourceSuggestionRequest(security, [pins[0]!, { ...pins[1]!, source_sha256: "B".repeat(64) }])).toBeNull();
    const many = Array.from({ length: 101 }, (_, i) => ({ observation_id: `aaaaaaaa-aaaa-4aaa-8aaa-${i.toString(16).padStart(12, "0")}`, source_sha256: "d".repeat(64) }));
    expect(sourceSuggestionRequest(security, many.slice(0, 100))?.sources).toHaveLength(100);
    expect(sourceSuggestionRequest(security, many)).toBeNull();
  });

  it("accepts exactly the pinned sources, supported lineage and review-only scope", () => {
    expect(checkedSourceSuggestions(result, request)).toEqual(result);
    expect(checkedSourceSuggestions({ ...result, hints: [] }, request).hints).toEqual([]);
  });

  it.each([
    { ...result, security_id: pins[0]!.observation_id }, { ...result, scope: "MATCHED" },
    { ...result, history_completeness: "COMPLETE" }, { ...result, current_use_scope: "CURRENT" },
    { ...result, event_match_scope: "ESTABLISHED" }, { ...result, document_verification: "VERIFIED" },
    { ...result, eligibility_scope: "ESTABLISHED" }, { ...result, extra: "synthetic private detail" },
    { ...result, sources: [sources[1], sources[0], sources[2]] },
    { ...result, sources: [sources[0], sources[0], sources[2]] },
    { ...result, sources: sources.slice(0, 2) },
    { ...result, sources: [{ ...sources[0], source_sha256: "f".repeat(64) }, ...sources.slice(1)] },
    { ...result, sources: [{ ...sources[0], provider_id: "manual" }, ...sources.slice(1)] },
    { ...result, sources: [{ ...sources[0], source_currency: "INVALID" }, ...sources.slice(1)] },
    { ...result, sources: [{ ...sources[0], secret: "not displayed" }, ...sources.slice(1)] },
    { ...result, hints: [hints[1], hints[0]] }, { ...result, hints: [hints[0], hints[0]] },
    { ...result, hints: [{ ...hints[0], left_observation_id: pins[2]!.observation_id }] },
    { ...result, hints: [{ ...hints[0], right_observation_id: pins[0]!.observation_id }] },
    { ...result, hints: [{ ...hints[0], left_observation_id: "99999999-9999-4999-8999-999999999999" }] },
    { ...result, hints: [{ ...hints[0], reasons: [] }] },
    { ...result, hints: [{ ...hints[0], reasons: ["SAME_EX_DATE", "SAME_EX_DATE"] }] },
    { ...result, hints: [{ ...hints[0], reasons: ["SAME_EX_DATE", "DIFFERENT_REPORTED_DPS"] }] },
    { ...result, hints: [{ ...hints[0], reasons: ["CONFIRMED_MATCH"] }] },
  ])("refuses a substituted scope, source or hint graph", forged => {
    expect(() => checkedSourceSuggestions(forged, request)).toThrow(/無法安全核對/);
  });
});
