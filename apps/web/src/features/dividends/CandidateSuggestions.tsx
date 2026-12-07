import { useCallback, useState } from "react";
import { api, type components } from "@spm/contracts";
import { Button } from "../../components/ui/button";
import { ApiRequestError, checked } from "../../lib/api";
import { checkedSourceSuggestions, sourceSuggestionRequest, type SuggestionReason } from "./candidate-suggestions-validation";
import { usePrivatePage } from "./use-private-page";

type Pin = components["schemas"]["SuggestedSourcePin"];
type Request = components["schemas"]["SourceSuggestionRequest"];
const labels: Record<SuggestionReason, string> = {
  SAME_EX_DATE: "記錄相同除淨日，不代表同一事件",
  POSSIBLE_DATE_MISMATCH: "除淨日相差不超過三天，請核對",
  POSSIBLE_SOURCE_REVISION: "同一來源重用事件代碼，未確認為修訂",
  DIFFERENT_EVENT_TYPES: "已知事件類型不同",
  DIFFERENT_REPORTED_DPS: "來源記錄的每股金額不同",
  DIFFERENT_CURRENCIES: "已知事件幣別不同",
  AMBIGUOUS_MULTIPLE: "同日不同金額且類型未知，可能是多個分派",
};
const pageSize = 25;

function SuggestionResults({ request, scope }: { request: Request; scope: string }) {
  const [page, setPage] = useState(0);
  const load = useCallback(async (_cursor: string | undefined, signal: AbortSignal) => {
    const csrf = checked(await api.GET("/api/v1/auth/csrf", { signal }));
    if (signal.aborted) throw new DOMException("Aborted", "AbortError");
    const header = { "X-CSRF-Token": csrf.csrf_token, "Idempotency-Key": crypto.randomUUID() };
    const result = checked(await api.POST("/api/v1/dividends/observations/suggestions", { params: { header }, body: request, signal }));
    return checkedSourceSuggestions(result, request);
  }, [request]);
  const result = usePrivatePage(scope, undefined, load);
  const ready = !!result.data && !result.isFetching && !result.isPaused && !result.isError;
  const error = result.error instanceof ApiRequestError ? result.error.message : result.error instanceof TypeError
    ? "網絡連線中斷，請檢查連線後重試。" : "來源比較結果無法安全核對；請重新比較或檢查有效備份。";
  const data = ready ? result.data : undefined;
  const pages = data ? Math.max(1, Math.ceil(data.hints.length / pageSize)) : 1;
  const currentPage = Math.min(page, pages - 1);
  return <section aria-label="來源比較提示" className="grid min-w-0 gap-4 rounded-md border border-border bg-muted/20 p-4">
    <h4 className="font-medium">來源比較提示</h4>
    <p className="text-sm leading-7 text-secondary">只比較你已明確列出的來源；提示不會自動合併或建立事件，也不證明文件、事件關聯、持倉資格或收入。未列出的來源和歷史完整性未知。</p>
    {result.isPaused ? <p role="status" className="text-sm text-secondary">連線已暫停；不顯示上次比較，重新連線後再核對。</p>
      : result.isFetching ? <p role="status" className="text-sm text-secondary">正在比較已選來源…</p> : null}
    {result.isError && !result.isPaused && <div role="alert" className="grid gap-3 text-sm text-danger"><p>{error}</p>
      <div><Button type="button" variant="outline" onClick={() => { setPage(0); result.refetch(); }}>重試來源比較</Button></div></div>}
    {data && <>
      <div className="flex flex-wrap items-center justify-between gap-3"><p aria-live="polite" className="text-sm text-secondary">比較 {data.sources.length} 筆來源；顯示 {data.hints.length} 組提示，不代表全部事件。</p>
        <Button type="button" variant="outline" onClick={() => { setPage(0); result.refetch(); }}>重新比較來源</Button></div>
      <details open={data.sources.length <= 4} className="min-w-0 text-sm leading-7"><summary className="cursor-pointer font-medium">查看已比較來源</summary>
        <ul className="mt-2 grid gap-2">{data.sources.map(source => <li key={source.observation_id} className="break-all">
          {source.provider_id}（{source.origin_group}）；來源幣別 {source.source_currency ?? "未知"}；觀測 {source.observation_id}。
        </li>)}</ul></details>
      {data.hints.length === 0 ? <p className="text-sm text-secondary">沒有可顯示的提示；不代表沒有其他來源或事件不同。</p>
        : <ul aria-label="來源配對提示" className="grid min-w-0 gap-3">{data.hints.slice(currentPage * pageSize, (currentPage + 1) * pageSize).map(hint =>
          <li key={`${hint.left_observation_id}:${hint.right_observation_id}`} className="grid min-w-0 gap-2 rounded-md border border-border bg-surface p-3 text-sm leading-7">
            <p className="break-all">來源 {hint.left_observation_id}<br />與來源 {hint.right_observation_id}</p>
            <ul className="list-disc pl-5">{hint.reasons.map(reason => <li key={reason}>{labels[reason]}</li>)}</ul>
          </li>)}</ul>}
      {pages > 1 && <div className="flex flex-wrap items-center gap-3"><Button type="button" variant="outline" disabled={currentPage === 0} onClick={() => setPage(currentPage - 1)}>上一頁提示</Button>
        <p aria-live="polite" className="text-sm text-secondary">第 {currentPage + 1} / {pages} 頁；只顯示本次選定來源的提示。</p>
        <Button type="button" variant="outline" disabled={currentPage + 1 >= pages} onClick={() => setPage(currentPage + 1)}>下一頁提示</Button></div>}
    </>}
  </section>;
}

function SuggestionChoice({ request, scope }: { request: Request | null; scope: string }) {
  const [selected, setSelected] = useState<Request | null>(null);
  return <div className="grid min-w-0 gap-3">
    <p className="text-sm leading-7 text-secondary">至少列出兩筆不同的有效來源識別碼與原始雜湊，才能明確比較；不會自動加入關聯。</p>
    <div><Button type="button" variant="outline" disabled={!request} aria-expanded={!!selected} onClick={() => {
      setSelected(selected ? null : request);
    }}>{selected ? "收合來源比較" : "比較已列來源"}</Button></div>
    {selected && <SuggestionResults request={selected} scope={scope} />}
  </div>;
}

export function CandidateSuggestions({ securityId, sources }: { securityId: string; sources: readonly Pin[] }) {
  const request = sourceSuggestionRequest(securityId, sources);
  const scope = request ? JSON.stringify(request) : "invalid";
  return <SuggestionChoice key={scope} request={request} scope={scope} />;
}
