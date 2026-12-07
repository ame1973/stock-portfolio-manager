import { describe, expect, it } from "vitest";
import { event } from "./projection-test-data";
import { checkedDeclarationPreview, declarationRequest, type DeclarationDraft } from "./declaration-preview-validation";

const drafts: DeclarationDraft[] = [
  { citation_id: "11111111-1111-4111-8111-111111111111", kind: "DECLARED", citation: " Synthetic declaration ",
    reason: " Synthetic reviewed reference. ", url: "https://example.test/document?private=synthetic-secret#page",
    observation_id: "33333333-3333-4333-8333-333333333333", source_sha256: "a".repeat(64) },
  { citation_id: "22222222-2222-4222-8222-222222222222", kind: "ESTIMATED", citation: "Synthetic estimate",
    reason: "Another explicitly reviewed reference.", url: "", observation_id: "", source_sha256: "" },
];
const request = {
  event_id: event.id, revision_id: event.current_revision_id, revision_no: event.version,
  claims: [
    { kind: "DECLARED", citation: { id: drafts[0]!.citation_id, citation: "Synthetic declaration", reason: "Synthetic reviewed reference.", url: drafts[0]!.url },
      source: { observation_id: drafts[0]!.observation_id, source_sha256: drafts[0]!.source_sha256 } },
    { kind: "ESTIMATED", citation: { id: drafts[1]!.citation_id, citation: "Synthetic estimate", reason: drafts[1]!.reason, url: null }, source: null },
  ],
} as const;
const result = { event_id: event.id, revision_id: event.current_revision_id, revision_no: event.version, security_id: event.security_id,
  state: "CONFLICT", claims: [
    { ...request.claims[0], citation: { ...request.claims[0].citation, url: null, url_withheld: true } },
    { ...request.claims[1], citation: { ...request.claims[1].citation, url_withheld: false } },
  ], scope: "CITED_INPUT_ONLY", history_completeness: "UNVERIFIED", source_visibility_scope: "OWNER_VISIBLE_V1_WHEN_PINNED",
  source_link_scope: "NOT_ESTABLISHED", current_use_scope: "REVALIDATION_REQUIRED", document_verification: "NOT_ESTABLISHED",
  eligibility_scope: "NOT_ESTABLISHED", payment_scope: "NOT_ESTABLISHED" };

describe("declaration preview validation", () => {
  it("builds only explicit valid claims and sorts citation identities", () => {
    expect(declarationRequest(event, [...drafts].reverse(), false)).toEqual(request);
    expect(declarationRequest(event, [], false)).toBeNull();
    expect(declarationRequest(event, [], true)).toEqual({ ...request, claims: [] });
    const hundred = Array.from({ length: 100 }, (_, i) => ({ ...drafts[1]!, citation_id: `aaaaaaaa-aaaa-4aaa-8aaa-${i.toString(16).padStart(12, "0")}` }));
    expect(declarationRequest(event, hundred, false)?.claims).toHaveLength(100);
    expect(declarationRequest(event, [...hundred, drafts[0]!], false)).toBeNull();
  });

  it.each([
    [{ ...drafts[0]!, kind: "" as const }], [{ ...drafts[0]!, citation: "" }],
    [{ ...drafts[0]!, reason: "short" }], [{ ...drafts[0]!, reason: "Synthetic\u0000private reason" }],
    [{ ...drafts[0]!, url: "https://user:password@example.test/" }],
    [{ ...drafts[0]!, source_sha256: "" }], [{ ...drafts[0]!, observation_id: "" }],
    [{ ...drafts[0]!, source_sha256: "A".repeat(64) }], [drafts[0]!, drafts[0]!],
    [drafts[0]!, { ...drafts[1]!, observation_id: drafts[0]!.observation_id, source_sha256: "b".repeat(64) }],
  ])("refuses invalid, duplicate or mismatched explicit pins", (...input) => {
    expect(declarationRequest(event, input, false)).toBeNull();
  });

  it("counts Unicode code points and rejects malformed text at the server bounds", () => {
    const citation = "🧾".repeat(300); const reason = "📄".repeat(1000);
    const input = { ...drafts[1]!, citation, reason };
    const selected = declarationRequest(event, [input], false)!;
    expect(selected.claims[0]?.citation).toMatchObject({ citation, reason });
    const response = { ...result, state: "OWNER_REPORTED_ESTIMATED", claims: [{ ...selected.claims[0]!,
      citation: { ...selected.claims[0]!.citation, url_withheld: false } }] };
    expect(checkedDeclarationPreview(response, selected, event)).toEqual(response);
    expect(declarationRequest(event, [{ ...input, citation: citation + "🧾" }], false)).toBeNull();
    expect(declarationRequest(event, [{ ...input, reason: reason + "📄" }], false)).toBeNull();
    expect(declarationRequest(event, [{ ...input, citation: "Bad\u007ftext" }], false)).toBeNull();
    expect(declarationRequest(event, [{ ...input, reason: "Invalid surrogate \ud800 here" }], false)).toBeNull();
  });

  it("checks exact source, event, claim, citation and withheld URL scopes", () => {
    expect(checkedDeclarationPreview(result, request, event)).toEqual(result);
    const empty = { ...result, state: "UNKNOWN", claims: [] };
    expect(checkedDeclarationPreview(empty, { ...request, claims: [] }, event)).toEqual(empty);
  });

  it.each([
    { ...result, event_id: drafts[0]!.citation_id }, { ...result, revision_id: drafts[0]!.citation_id }, { ...result, revision_no: 2 },
    { ...result, security_id: drafts[0]!.citation_id }, { ...result, state: "OWNER_REPORTED_DECLARED" },
    { ...result, scope: "VERIFIED" }, { ...result, history_completeness: "COMPLETE" },
    { ...result, source_visibility_scope: "VERIFIED" }, { ...result, source_link_scope: "ESTABLISHED" },
    { ...result, current_use_scope: "CURRENT" }, { ...result, document_verification: "VERIFIED" },
    { ...result, eligibility_scope: "ESTABLISHED" }, { ...result, payment_scope: "ESTABLISHED" },
    { ...result, unexpected: "synthetic-private" }, { ...result, claims: [...result.claims].reverse() },
    { ...result, claims: [result.claims[0], result.claims[0]] }, { ...result, claims: result.claims.slice(0, 1) },
    { ...result, claims: [{ ...result.claims[0], kind: "ESTIMATED" }, result.claims[1]] },
    { ...result, claims: [{ ...result.claims[0], source: { ...result.claims[0]!.source, source_sha256: "b".repeat(64) } }, result.claims[1]] },
    { ...result, claims: [{ ...result.claims[0], citation: { ...result.claims[0]!.citation, citation: "Changed" } }, result.claims[1]] },
    { ...result, claims: [{ ...result.claims[0], citation: { ...result.claims[0]!.citation, url_withheld: false } }, result.claims[1]] },
    { ...result, claims: [{ ...result.claims[0], citation: { ...result.claims[0]!.citation, url: drafts[0]!.url } }, result.claims[1]] },
  ])("rejects a substituted response without displaying its contents", forged => {
    expect(() => checkedDeclarationPreview(forged, request, event)).toThrow(/無法安全核對/);
  });
});
