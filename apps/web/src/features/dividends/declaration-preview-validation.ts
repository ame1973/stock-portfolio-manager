import { z } from "zod";
import type { components } from "@spm/contracts";
import { evidenceUrl } from "../ledger/inputs";
import { validDecisionText } from "./event-validation";
import { validEstimateEvent } from "./estimate-validation";
import { sameId } from "./receipt-validation";

type Schemas = components["schemas"];
type Event = Schemas["DividendEventRecord"];
type Request = Schemas["DeclarationInput"];
type Claim = Schemas["DeclarationClaim"];
type ReadonlyRequest = Omit<Request, "claims"> & { readonly claims: readonly Claim[] };

type ClaimKind = Claim["kind"];
export type DeclarationDraft = { citation_id: string; kind: "" | ClaimKind; citation: string; reason: string; url: string; observation_id: string; source_sha256: string };
const id = z.uuid();
const hash = z.string().length(64).regex(/^[a-f0-9]{64}$/);
const citation = z.string().refine(value => {
  const trimmed = value.trim();
  return validDecisionText(trimmed, 1, 300) && Array.from(trimmed).every(character => character.charCodeAt(0) >= 32 && character.charCodeAt(0) !== 127);
}, "請提供最多 300 字元的引用參考，不含控制字元。");
const reason = z.string().refine(value => validDecisionText(value.trim(), 10, 1000), "請提供 10 至 1000 字元的解讀依據，不含空字元。");
const kind = z.enum(["", "DECLARED", "ESTIMATED", "UNKNOWN"]).refine((value): boolean => value !== "", "請明確選擇引用類型。");
const sourceId = z.string().refine(value => value.trim() === "" || id.safeParse(value.trim()).success, "請填寫有效的來源識別碼。");
const sourceHash = z.string().refine(value => value === "" || hash.safeParse(value).success, "請填寫 64 位小寫來源雜湊。");
const url = z.string().refine(value => value === "" || evidenceUrl.safeParse(value).success, "請填寫不含帳密或空白的 HTTP(S) 網址。");
const draft = z.strictObject({ citation_id: id, kind, citation, reason, url, observation_id: sourceId, source_sha256: sourceHash }).superRefine((value, context) => {
  if ((value.observation_id.trim() === "") !== (value.source_sha256 === "")) {
    context.addIssue({ code: "custom", path: ["source_sha256"], message: "來源識別碼與原始雜湊須同時填寫。" });
  }
});
export const declarationFormSchema = z.object({ claims: z.array(draft).max(100), confirmEmpty: z.boolean() }).superRefine((value, context) => {
  if (!value.claims.length && !value.confirmEmpty) context.addIssue({ code: "custom", path: ["confirmEmpty"], message: "請確認不列引用；不代表沒有其他來源。" });
  const ids = new Set<string>(); const sources = new Map<string, string>();
  value.claims.forEach((item, index) => {
    const citationId = item.citation_id.toLowerCase(); const source = item.observation_id.trim().toLowerCase();
    if (ids.has(citationId)) context.addIssue({ code: "custom", path: ["claims", index, "citation"], message: "引用識別碼重複；請移除此項並重新加入。" });
    ids.add(citationId);
    if (source && sources.has(source) && sources.get(source) !== item.source_sha256) context.addIssue({ code: "custom", path: ["claims", index, "source_sha256"], message: "同一來源的原始雜湊必須一致。" });
    if (source) sources.set(source, item.source_sha256);
  });
});

export function declarationRequest(event: Event, claims: readonly DeclarationDraft[], confirmEmpty: boolean): Request | null {
  const parsed = declarationFormSchema.safeParse({ claims, confirmEmpty });
  if (!validEstimateEvent(event) || !parsed.success) return null;
  const selected: Claim[] = [];
  for (const item of parsed.data.claims) {
    if (!item.kind) return null;
    const observation = item.observation_id.trim().toLowerCase();
    selected.push({ kind: item.kind, citation: { id: item.citation_id.toLowerCase(), citation: item.citation.trim(), reason: item.reason.trim(), url: item.url || null },
      source: observation ? { observation_id: observation, source_sha256: item.source_sha256 } : null });
  }
  selected.sort((a, b) => a.citation.id < b.citation.id ? -1 : a.citation.id > b.citation.id ? 1 : 0);
  return { event_id: event.id.toLowerCase(), revision_id: event.current_revision_id.toLowerCase(), revision_no: event.version, claims: selected };
}

const canonicalCitation = z.strictObject({ id, citation, reason, url: z.union([evidenceUrl, z.null()]) });
const pin = z.strictObject({ observation_id: id, source_sha256: hash });
const requestClaim = z.strictObject({ kind: z.enum(["DECLARED", "ESTIMATED", "UNKNOWN"]), citation: canonicalCitation, source: pin.nullable() });
const requestSchema = z.strictObject({ event_id: id, revision_id: id, revision_no: z.int().min(1).max(2_147_483_647), claims: z.array(requestClaim).max(100) });
const publicCitation = canonicalCitation.extend({ url_withheld: z.boolean() });
const publicClaim = z.strictObject({ kind: z.enum(["DECLARED", "ESTIMATED", "UNKNOWN"]), citation: publicCitation, source: pin.nullable() });
const responseSchema = z.strictObject({ event_id: id, revision_id: id, revision_no: z.int().min(1).max(2_147_483_647), security_id: id,
  state: z.enum(["OWNER_REPORTED_DECLARED", "OWNER_REPORTED_ESTIMATED", "CONFLICT", "UNKNOWN"]), claims: z.array(publicClaim).max(100),
  scope: z.literal("CITED_INPUT_ONLY"), history_completeness: z.literal("UNVERIFIED"), source_visibility_scope: z.literal("OWNER_VISIBLE_V1_WHEN_PINNED"),
  source_link_scope: z.literal("NOT_ESTABLISHED"), current_use_scope: z.literal("REVALIDATION_REQUIRED"), document_verification: z.literal("NOT_ESTABLISHED"),
  eligibility_scope: z.literal("NOT_ESTABLISHED"), payment_scope: z.literal("NOT_ESTABLISHED") });

export function checkedDeclarationPreview(value: unknown, request: ReadonlyRequest, event: Event): Schemas["DeclarationPreviewResult"] {
  try {
    const input = requestSchema.safeParse(request); const response = responseSchema.safeParse(value);
    if (!validEstimateEvent(event) || !input.success || !response.success) throw new Error();
    const expected = input.data; const actual = response.data;
    if (!sameId(expected.event_id, event.id) || !sameId(expected.revision_id, event.current_revision_id) || expected.revision_no !== event.version
      || !sameId(actual.event_id, event.id) || !sameId(actual.revision_id, event.current_revision_id) || actual.revision_no !== event.version
      || !sameId(actual.security_id, event.security_id) || actual.claims.length !== expected.claims.length) throw new Error();
    const selected = [...expected.claims].sort((a, b) => a.citation.id < b.citation.id ? -1 : a.citation.id > b.citation.id ? 1 : 0);
    const seen = new Set<string>(); const sources = new Map<string, string>();
    for (const [index, item] of actual.claims.entries()) {
      const chosen = selected[index]!; const citationId = chosen.citation.id.toLowerCase();
      if (seen.has(citationId)) throw new Error();
      seen.add(citationId);
      if (chosen.source) {
        const sourceId = chosen.source.observation_id.toLowerCase();
        if (sources.has(sourceId) && sources.get(sourceId) !== chosen.source.source_sha256) throw new Error();
        sources.set(sourceId, chosen.source.source_sha256);
      }
      const link = chosen.citation.url === null ? null : new URL(chosen.citation.url);
      const withheld = !!link && (!!link.search || !!link.hash);
      if (item.kind !== chosen.kind || !sameId(item.citation.id, chosen.citation.id)
        || item.citation.citation !== chosen.citation.citation || item.citation.reason !== chosen.citation.reason
        || item.citation.url_withheld !== withheld || item.citation.url !== (withheld ? null : chosen.citation.url)
        || (item.source === null) !== (chosen.source === null)
        || (item.source !== null && chosen.source !== null && (!sameId(item.source.observation_id, chosen.source.observation_id) || item.source.source_sha256 !== chosen.source.source_sha256))) throw new Error();
    }
    const kinds = new Set(selected.map(item => item.kind));
    const state = kinds.has("DECLARED") && kinds.has("ESTIMATED") ? "CONFLICT" : !kinds.size || kinds.has("UNKNOWN") ? "UNKNOWN"
      : kinds.has("DECLARED") ? "OWNER_REPORTED_DECLARED" : "OWNER_REPORTED_ESTIMATED";
    if (actual.state !== state) throw new Error();
    return actual;
  } catch { throw new Error("宣告比較結果無法安全核對；請重新比較或檢查有效備份。"); }
}
