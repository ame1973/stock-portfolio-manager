import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router";
import { api, type components } from "@spm/contracts";
import { Button } from "../../components/ui/button";
import { ApiRequestError, checked, failureMessage } from "../../lib/api";

type Page = components["schemas"]["PortfolioSecurityReferences"];
type Snapshot = { revision: string; token: string };
type Pin = Snapshot & { after: string };

class InvalidReferences extends Error {
  constructor() { super("證券清單回覆與所選組合不符，請從第一頁重新載入。"); }
}

function verifyPage(page: Page, portfolio: string, pin: Snapshot | null | undefined) {
  const ids = page.items.map(item => item.security_id);
  if (page.portfolio_id !== portfolio || page.scope !== "RECORDED_SECURITY_REFERENCES_ONLY"
    || page.history_completeness !== "UNVERIFIED" || page.current_position !== "NOT_ESTABLISHED"
    || new Set(ids).size !== ids.length
    || (pin && (page.data_revision !== pin.revision || page.snapshot_token !== pin.token))
    || (page.next_after_security_id && page.next_after_security_id !== ids.at(-1))) {
    throw new InvalidReferences();
  }
  return page;
}

const statuses = { ACTIVE: "", SUSPENDED: "暫停交易", DELISTED: "已除牌", UNKNOWN: "狀態未知" };

export function RecordedSecurityList({ portfolio, selected, onSelect }: {
  portfolio: string; selected: string; onSelect: (security: string) => void;
}) {
  const [pages, setPages] = useState<Pin[]>([]);
  const [anchor, setAnchor] = useState<Snapshot | null>(null);
  const [generation, setGeneration] = useState(0);
  const pin = pages.at(-1);
  const snapshot = pin ?? anchor;
  const result = useQuery({
    queryKey: ["ledger", "recorded-securities", portfolio, pin, snapshot, generation],
    staleTime: 0,
    retry: false,
    queryFn: async ({ signal }) => verifyPage(checked(await api.GET(
      "/api/v1/portfolios/{portfolio_id}/recorded-securities", {
        params: {
          path: { portfolio_id: portfolio },
          query: { limit: 25, after_security_id: pin?.after, expected_data_revision: snapshot?.revision },
          header: snapshot ? { "X-Holdings-Snapshot": snapshot.token } : undefined,
        }, signal,
      },
    )), portfolio, snapshot),
  });
  function restart() { setPages([]); setAnchor(null); setGeneration(value => value + 1); }
  const visible = !result.isPaused && !result.isFetching && !result.isError ? result.data : undefined;
  const changed = result.error instanceof InvalidReferences || (result.error instanceof ApiRequestError
    && ["RECORDED_SECURITIES_CHANGED", "INVALID_CURSOR"].includes(result.error.code));
  return <section aria-label="組合涉及的證券" className="grid min-w-0 gap-4">
    <div className="flex flex-wrap items-center justify-between gap-3"><h2 className="text-lg font-semibold">組合涉及的證券</h2>
      <Button variant="outline" onClick={restart} disabled={result.isFetching}>重新讀取證券清單</Button></div>
    <p className="text-sm leading-7 text-secondary">根據已記錄的交易與股票轉倉尋找證券，可能包括已作廢、舊修訂及未來草稿。清單不是目前持倉，也不代表歷史完整；代號使用目前主檔，選擇後才會讀取持倉。</p>
    {result.isPaused ? <p role="status" className="panel text-sm text-secondary">目前離線或連線暫停；不顯示未重新確認的清單。</p>
      : result.isPending || result.isFetching ? <p role="status" className="panel text-sm text-secondary">正在讀取組合涉及的證券…</p>
        : result.isError ? <div role="alert" className="panel grid gap-3 text-sm leading-7 text-danger"><p>{failureMessage(result.error)}</p>
          <p>仍可使用上方搜尋手動選擇證券，或先核對交易及其稽核來源。</p><div className="flex flex-wrap items-center gap-4"><Button variant="outline" onClick={changed ? restart : () => void result.refetch()}>{changed ? "重新載入證券第一頁" : "重試讀取證券清單"}</Button><Link to="/transactions" className="inline-flex min-h-11 items-center text-primary underline">核對交易紀錄</Link></div></div>
          : null}
    {visible && <>
      {visible.items.length === 0 ? <div className="panel text-sm leading-7 text-secondary">此組合沒有已記錄的交易或股票轉倉證券；這不代表實際持股為零。</div>
        : <ul className="divide-y divide-border rounded-lg border border-border bg-surface">
          {visible.items.map(item => <li key={item.security_id}>
            <button type="button" aria-pressed={selected === item.security_id}
              aria-label={`查看 ${item.display_ticker} / ${item.exchange_code} 的已記錄持倉`}
              className="flex min-h-14 w-full flex-wrap items-center justify-between gap-x-4 gap-y-1 px-4 py-3 text-left text-sm aria-pressed:bg-muted"
              onClick={() => onSelect(item.security_id)}>
              <span className="min-w-0 break-words"><strong>{item.display_ticker} / {item.exchange_code}</strong><span className="ml-2 text-secondary">{item.name}</span></span>
              <span className="text-secondary">{item.quote_currency}{statuses[item.status] ? `；${statuses[item.status]}` : ""} · {selected === item.security_id ? "已選擇" : "查看已記錄持倉"}</span>
            </button>
          </li>)}
        </ul>}
      <div className="flex flex-wrap items-center gap-3">
        <Button variant="outline" disabled={pages.length === 0} onClick={() => setPages(current => current.slice(0, -1))}>上一頁證券</Button>
        <p className="text-sm text-secondary">第 {pages.length + 1} 頁；本頁 {visible.items.length} 個證券引用。</p>
        <Button variant="outline" disabled={!visible.next_after_security_id} onClick={() => {
          if (visible.next_after_security_id) {
            const next = { after: visible.next_after_security_id, revision: visible.data_revision, token: visible.snapshot_token };
            setAnchor(current => current ?? { revision: next.revision, token: next.token });
            setPages(current => [...current, next]);
          }
        }}>下一頁證券</Button>
      </div>
    </>}
  </section>;
}
