import { z } from "zod";
import type { components } from "@spm/contracts";

type Pin = components["schemas"]["SuggestedSourcePin"];
type Request = components["schemas"]["SourceSuggestionRequest"];
type Result = components["schemas"]["SourceSuggestionResult"];

export const suggestionReasons = ["SAME_EX_DATE", "POSSIBLE_DATE_MISMATCH", "POSSIBLE_SOURCE_REVISION",
  "DIFFERENT_EVENT_TYPES", "DIFFERENT_REPORTED_DPS", "DIFFERENT_CURRENCIES", "AMBIGUOUS_MULTIPLE"] as const;
export type SuggestionReason = typeof suggestionReasons[number];

const origins = { eodhd: "EODHD", alphavantage: "ALPHAVANTAGE", massive: "MASSIVE", yahoo: "YAHOO", yfinance: "YAHOO",
  hkex_evidence: "HKEX_OFFICIAL", sec_evidence: "SEC_OFFICIAL", manual: "USER_VERIFIED" } as const;
const provider = z.enum(["eodhd", "alphavantage", "massive", "yahoo", "yfinance", "hkex_evidence", "sec_evidence", "manual"]);
const pin = z.strictObject({ observation_id: z.uuid(), source_sha256: z.string().length(64).regex(/^[a-f0-9]{64}$/) });
const source = pin.extend({ provider_id: provider, origin_group: z.enum(["EODHD", "ALPHAVANTAGE", "MASSIVE", "YAHOO", "HKEX_OFFICIAL", "SEC_OFFICIAL", "USER_VERIFIED"]),
  source_currency: z.string().length(3).regex(/^[A-Z]{3}$/).nullable() });
const hint = z.strictObject({ left_observation_id: z.uuid(), right_observation_id: z.uuid(), reasons: z.array(z.enum(suggestionReasons)).min(1).max(7) });
const response = z.strictObject({ security_id: z.uuid(), sources: z.array(source).min(2).max(100), hints: z.array(hint).max(4950),
  scope: z.literal("SOURCE_SUGGESTIONS_ONLY"), history_completeness: z.literal("UNVERIFIED"), current_use_scope: z.literal("REVALIDATION_REQUIRED"),
  event_match_scope: z.literal("NOT_ESTABLISHED"), document_verification: z.literal("NOT_ESTABLISHED"), eligibility_scope: z.literal("NOT_ESTABLISHED") });
const compare = (a: string, b: string) => a < b ? -1 : a > b ? 1 : 0;

export function sourceSuggestionRequest(securityId: string, sources: readonly Pin[]): Request | null {
  if (!z.uuid().safeParse(securityId).success || sources.length < 2 || sources.length > 100) return null;
  const normalized = sources.map(item => ({ observation_id: item.observation_id.trim().toLowerCase(), source_sha256: item.source_sha256 }));
  if (normalized.some(item => !pin.safeParse(item).success) || new Set(normalized.map(item => item.observation_id)).size !== normalized.length) return null;
  normalized.sort((a, b) => compare(a.observation_id, b.observation_id));
  return { security_id: securityId.toLowerCase(), sources: normalized };
}

export function checkedSourceSuggestions(value: unknown, request: Request): Result {
  try {
    const expected = sourceSuggestionRequest(request.security_id, request.sources);
    const parsed = response.safeParse(value);
    if (!expected || !parsed.success) throw new Error();
    const result = parsed.data;
    if (result.security_id !== expected.security_id || result.sources.length !== expected.sources.length) throw new Error();
    for (const [index, item] of result.sources.entries()) {
      const observed = expected.sources[index]!;
      if (item.observation_id !== observed.observation_id || item.source_sha256 !== observed.source_sha256
        || origins[item.provider_id] !== item.origin_group) throw new Error();
    }
    const ids = new Set(expected.sources.map(item => item.observation_id));
    let previous = "";
    for (const item of result.hints) {
      const left = item.left_observation_id; const right = item.right_observation_id;
      const key = `${left}:${right}`;
      if (!ids.has(left) || !ids.has(right) || left >= right || (previous && key <= previous)
        || item.reasons.some((reason, index) => index > 0 && reason <= item.reasons[index - 1]!)) throw new Error();
      previous = key;
    }
    return result;
  } catch { throw new Error("來源比較結果無法安全核對；請重新比較或檢查有效備份。"); }
}
