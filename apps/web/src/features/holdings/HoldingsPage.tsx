import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router";
import { api, type components } from "@spm/contracts";
import { Field } from "../../components/forms/fields";
import { Button } from "../../components/ui/button";
import { FinancialTable, type LedgerColumn } from "../../components/ui/financial-table";
import { ApiRequestError, checked, failureMessage } from "../../lib/api";
import { useDesktop } from "../../lib/use-desktop";
import { AccountName } from "../ledger/ReferenceName";
import { ReferenceSelect } from "../settings/ReferenceSelect";
import { RecordedSecurityList } from "./RecordedSecurityList";
import { ManualValuationPanel } from "./ManualValuationPanel";
import { emptyManualDraft } from "./manual-valuation-draft";

type Holdings = components["schemas"]["PortfolioSecurityHoldings"];
type Holding = components["schemas"]["RecordedHolding"] & { id: string };
type Snapshot = { asOf: string; revision: string; token: string };
type Pin = Snapshot & { after: string };

const reviewReasons: Record<string, string> = {
  UNVERIFIED_TRADE_HISTORY: "交易原始依據或修訂歷史未能完整核對。",
  PENDING_TRADE_FX: "有交易仍待補歷史匯率。",
  MISSING_LOCKED_FX: "交易缺少鎖定的歷史港幣入帳額。",
  UNALLOCATED_ACTION: "持股受到尚未分配的企業行動影響。",
  ACTION_REQUIRES_REVIEW: "拆合股結果或零碎股需要覆核。",
  RECORDED_HISTORY_UNAVAILABLE: "已記錄的交易或企業行動歷史無法安全核對。",
};

class InvalidHoldingsResponse extends Error {
  constructor() { super("持倉回覆與所選範圍不符，請從第一頁重新載入。"); }
}

function decimal(value: string | null, signed = false) {
  return typeof value === "string" && (signed ? /^-?[0-9]+(?:\.[0-9]+)?$/ : /^[0-9]+(?:\.[0-9]+)?$/).test(value);
}

function verifyPage(page: Holdings, portfolio: string, security: string, asOf: string, pin?: Snapshot | null) {
  const malformed = page.quality === "RECORDED" && page.items.some(item => item.quality === "RECORDED" && (
    !decimal(item.quantity) || !decimal(item.cost_hkd) || !decimal(item.realized_hkd, true)
    || (item.average_cost_hkd !== null && !decimal(item.average_cost_hkd))
    || (item.quantity !== null && /^0+(?:\.0+)?$/.test(item.quantity) !== (item.average_cost_hkd === null))
    || (item.quantity !== null && /^0+(?:\.0+)?$/.test(item.quantity)
      && item.cost_hkd !== null && !/^0+(?:\.0+)?$/.test(item.cost_hkd))
  ));
  if (malformed || page.portfolio_id !== portfolio || page.security_id !== security
    || page.history_completeness !== "UNVERIFIED" || page.scope !== "CURRENT_CORRECTED_RECORDED_LEDGER"
    || (asOf && page.as_of !== asOf)
    || (pin && (page.as_of !== pin.asOf || page.data_revision !== pin.revision || page.snapshot_token !== pin.token))
    || (page.next_after_account_id && page.next_after_account_id !== page.items.at(-1)?.account_id)) {
    throw new InvalidHoldingsResponse();
  }
  return page;
}

function CurrentSecurityName({ id }: { id: string }) {
  const security = useQuery({
    queryKey: ["securities", "record", id], staleTime: 0, retry: false,
    queryFn: async ({ signal }) => checked(await api.GET("/api/v1/securities/{id}", { params: { path: { id } }, signal })),
  });
  if (security.isPaused || security.isFetching || security.isPending) return <p role="status" className="text-secondary">正在確認目前證券代號…</p>;
  if (security.isError || !security.data || security.data.id !== id) return <div role="status" className="grid gap-2 text-secondary">
    <p className="break-all">目前證券代號未能確認，識別碼：{id}</p>
    <div><Button variant="outline" onClick={() => void security.refetch()}>重試確認證券代號</Button></div>
  </div>;
  return <strong>{security.data.display_ticker} / {security.data.exchange_code}</strong>;
}

function Metric({ label, value, unit = "", nullText = "無法確認" }: { label: string; value: string | null; unit?: string; nullText?: string }) {
  return <div className="min-w-0"><dt className="text-secondary">{label}</dt>
    <dd className="mt-1 break-all font-medium">{value === null ? nullText : `${unit}${value}`}</dd></div>;
}

function AccountHolding({ record, withheld }: { record: Holding; withheld: boolean }) {
  const unavailable = withheld || record.quality !== "RECORDED";
  return <article className="grid min-w-0 gap-4" aria-label="帳戶持倉明細">
    <div className="flex flex-wrap items-start justify-between gap-3">
      <div><h3 className="font-semibold"><AccountName id={record.account_id} /></h3>
        <p className="mt-1 text-sm text-secondary">帳戶識別碼：<span className="break-all">{record.account_id}</span></p></div>
      <span className="rounded-md border border-border px-2 py-1 text-sm">{unavailable ? "需要覆核" : "已記錄，完整性未驗證"}</span>
    </div>
    {unavailable && <p role="status" className="text-sm leading-7 text-danger">{reviewReasons[record.reason ?? ""] ?? "持倉歷史尚未能安全確認。"} 不會以零代替。</p>}
    <dl className="grid gap-x-6 gap-y-4 text-sm sm:grid-cols-2 lg:grid-cols-4">
      <Metric label="已記錄股數" value={unavailable ? null : record.quantity} />
      <Metric label="剩餘歷史成本" value={unavailable ? null : record.cost_hkd} unit="HKD " />
      <Metric label="每股平均歷史成本" value={unavailable ? null : record.average_cost_hkd} unit="HKD " nullText={unavailable ? "無法確認" : "不適用"} />
      <Metric label="已實現買賣損益" value={unavailable ? null : record.realized_hkd} unit="HKD " />
    </dl>
    {!unavailable && record.average_cost_hkd === null && <p className="text-sm text-secondary">目前股數為零，沒有每股平均成本；已實現損益仍保留。</p>}
    <Link to={`/cash/accounts/${record.account_id}`} className="inline-flex min-h-11 w-fit items-center text-sm font-medium text-primary underline underline-offset-4">查看此帳戶現金與期初</Link>
  </article>;
}

export function HoldingsPage() {
  const desktop = useDesktop();
  const [portfolio, setPortfolio] = useState("");
  const [security, setSecurity] = useState("");
  const [asOf, setAsOf] = useState("");
  const [manualDraft, setManualDraft] = useState(emptyManualDraft);
  const [pages, setPages] = useState<Pin[]>([]);
  const [anchor, setAnchor] = useState<Snapshot | null>(null);
  const [generation, setGeneration] = useState(0);
  const pin = pages.at(-1);
  const snapshot = pin ?? anchor;
  const result = useQuery({
    queryKey: ["ledger", "holdings", portfolio, security, asOf, pin, snapshot, generation],
    enabled: !!portfolio && !!security,
    staleTime: 0,
    retry: false,
    queryFn: async ({ signal }) => verifyPage(checked(await api.GET(
      "/api/v1/portfolios/{portfolio_id}/securities/{security_id}/holdings", {
        params: {
          path: { portfolio_id: portfolio, security_id: security },
          query: { as_of: snapshot?.asOf ?? (asOf || undefined), limit: 25,
            after_account_id: pin?.after, expected_data_revision: snapshot?.revision },
          header: snapshot ? { "X-Holdings-Snapshot": snapshot.token } : undefined,
        }, signal,
      },
    )), portfolio, security, snapshot?.asOf ?? asOf, snapshot),
  });
  function clearPages() { setPages([]); setAnchor(null); }
  function restart() { if (pages.length) setManualDraft(emptyManualDraft); clearPages(); setGeneration(value => value + 1); }
  function changePortfolio(value: string) { clearPages(); setPortfolio(value); setSecurity(""); setManualDraft(emptyManualDraft); }
  function changeSecurity(value: string) {
    clearPages();
    if (value && value === security) setGeneration(current => current + 1);
    if (value !== security || pages.length) setManualDraft(emptyManualDraft);
    setSecurity(value);
  }
  function changeDate(value: string) { clearPages(); setAsOf(value); setManualDraft(emptyManualDraft); }
  const selected = !!portfolio && !!security;
  // A background refresh or failed read must never leave an old financial result looking current.
  const visible = selected && !result.isPaused && !result.isFetching && !result.isError ? result.data : undefined;
  const rows: Holding[] = visible?.items.map(item => ({ ...item, id: item.account_id })) ?? [];
  const withheld = visible?.quality !== "RECORDED" || visible.items.some(item => item.quality !== "RECORDED");
  const columns: LedgerColumn<Holding>[] = [
    { id: "account", header: "帳戶（依識別碼）", cell: ({ row }) => <AccountName id={row.original.account_id} /> },
    { id: "quantity", header: "已記錄股數", cell: ({ row }) => withheld || row.original.quality !== "RECORDED" ? "無法確認" : row.original.quantity ?? "無法確認" },
    { id: "cost", header: "剩餘歷史成本（HKD）", cell: ({ row }) => withheld || row.original.quality !== "RECORDED" ? "無法確認" : row.original.cost_hkd ?? "無法確認" },
    { id: "average", header: "每股平均成本（HKD）", cell: ({ row }) => withheld || row.original.quality !== "RECORDED" ? "無法確認" : row.original.average_cost_hkd ?? "不適用" },
    { id: "realized", header: "已實現損益（HKD）", cell: ({ row }) => withheld || row.original.quality !== "RECORDED" ? "無法確認" : row.original.realized_hkd ?? "無法確認" },
    { id: "quality", header: "紀錄狀態", cell: ({ row }) => withheld || row.original.quality !== "RECORDED" ? "需要覆核" : "完整性未驗證" },
  ];
  const changed = result.error instanceof InvalidHoldingsResponse
    || (result.error instanceof ApiRequestError && result.error.code === "HOLDINGS_CHANGED");
  return <div className="grid min-w-0 gap-6">
    <header className="max-w-3xl"><h1 className="text-2xl font-semibold">已記錄持倉</h1>
      <p className="mt-2 text-sm leading-7 text-secondary">選擇投資組合與證券，按帳戶查看已記錄股數、歷史成本及已實現買賣損益。歷史匯率沿用交易入帳時的紀錄。</p>
    </header>
    <section aria-label="選擇持倉範圍" className="panel grid min-w-0 gap-5">
      <h2 className="text-lg font-semibold">選擇範圍</h2>
      <div className="grid min-w-0 gap-5 md:grid-cols-2">
        <ReferenceSelect kind="portfolios" label="持倉組合" value={portfolio} activeOnly={false}
          registration={{ onChange: event => changePortfolio(event.target.value) }} clearSelection={() => changePortfolio("")} />
        <ReferenceSelect kind="securities" label="持倉證券" value={security} activeOnly={false}
          registration={{ onChange: event => changeSecurity(event.target.value) }} clearSelection={() => changeSecurity("")} />
      </div>
      <div className="max-w-md"><Field label="持倉生效日（留空使用市場今日）" type="date" value={asOf}
        onChange={event => changeDate(event.target.value)} help="依目前更正後的紀錄回放，不是當時已知資料的歷史快照。" /></div>
      <p className="text-sm leading-7 text-secondary">每次只查看所選證券，不代表整個組合。可搜尋證券代號；沒有紀錄不代表實際持股為零。</p>
    </section>
    {portfolio && <RecordedSecurityList key={portfolio} portfolio={portfolio} selected={security} onSelect={changeSecurity} />}
    <section aria-label="持倉結果" className="grid min-w-0 gap-4">
      <div className="flex flex-wrap items-center justify-between gap-3"><h2 className="text-lg font-semibold">帳戶持倉</h2>
        <Button variant="outline" onClick={restart} disabled={!selected || result.isFetching}>從第一頁重新讀取</Button>
      </div>
      <p className="text-sm leading-7 text-secondary">帳簿完整性未驗證；此處不含市價、未實現損益或資產淨值。數字原樣顯示伺服器的十進位結果，不在瀏覽器加總或捨入；可另用下方人工輸入估值。</p>
      {!selected ? <div className="panel text-sm leading-7 text-secondary">請先選擇組合與證券。尚未建立紀錄時，可前往 <Link to="/settings" className="text-primary underline">管理設定</Link> 或 <Link to="/transactions" className="text-primary underline">交易紀錄</Link>。</div>
        : result.isPaused ? <p role="status" className="panel text-sm text-secondary">目前離線或連線暫停；不顯示未重新確認的持倉。</p>
          : result.isPending || result.isFetching ? <p role="status" className="panel text-sm text-secondary">正在重新讀取持倉；先前數值暫時隱藏。</p>
            : result.isError ? <div role="alert" className="panel grid gap-3 text-sm leading-7 text-danger"><p>{failureMessage(result.error)}</p>
              <p>沒有顯示未重新確認的持倉。</p><div><Button variant="outline" onClick={changed ? restart : () => void result.refetch()}>{changed ? "重新載入第一頁" : "重試讀取持倉"}</Button></div></div>
              : null}
      {visible && <>
        <div className="rounded-md border border-border bg-surface px-4 py-3 text-sm leading-7"><CurrentSecurityName id={security} />
          <p>市場：{visible.exchange_code}；報價幣別：{visible.quote_currency}</p><p>有效日期：{visible.as_of}；已記錄歷史的完整性未驗證。</p></div>
        {withheld && <div role="alert" className="rounded-md border border-danger bg-surface p-4 text-sm leading-7 text-danger">
          <strong>此證券的持倉需要覆核</strong><p>{reviewReasons[visible.reason ?? ""] ?? "持倉歷史未能安全核對。"} 此範圍的數值已隱藏，不代表零。</p>
          <Link to="/corporate-actions" className="inline-flex min-h-11 items-center underline">核對企業行動</Link>
        </div>}
        {rows.length === 0 ? <div className="panel text-sm leading-7 text-secondary">{withheld ? "此範圍沒有可安全顯示的帳戶數值。" : "此範圍沒有已記錄的生效交易或轉倉；這不代表實際持股為零。"}</div>
          : desktop ? <FinancialTable title="帳戶持倉" data={rows} columns={columns} order={{ description: "帳戶識別碼遞增", direction: "ascending" }}>
            {record => <AccountHolding record={record} withheld={withheld} />}
          </FinancialTable> : <ul className="divide-y divide-border rounded-lg border border-border bg-surface">
            {rows.map(record => <li key={record.id} className="min-w-0 p-4 sm:p-5"><AccountHolding record={record} withheld={withheld} /></li>)}
          </ul>}
        <div className="flex flex-wrap items-center gap-3"><Button variant="outline" disabled={pages.length === 0} onClick={() => { setManualDraft(emptyManualDraft); setPages(current => current.slice(0, -1)); }}>上一頁持倉</Button>
          <p className="text-sm text-secondary">第 {pages.length + 1} 頁；本頁 {rows.length} 個帳戶，非全部證券。</p>
          <Button variant="outline" disabled={!visible.next_after_account_id} onClick={() => {
            if (visible.next_after_account_id) {
              const next = { after: visible.next_after_account_id, asOf: visible.as_of, revision: visible.data_revision, token: visible.snapshot_token };
              setManualDraft(emptyManualDraft);
              setAnchor(current => current ?? { asOf: next.asOf, revision: next.revision, token: next.token });
              setPages(current => [...current, next]);
            }
          }}>下一頁持倉</Button></div>
        <p className="text-xs leading-6 text-secondary">本頁最後讀取：{new Date(result.dataUpdatedAt).toLocaleString("zh-HK", { hour12: false })}。範圍與分頁僅保留在記憶體，不寫入瀏覽器網址列或離線儲存。</p>
      </>}
    </section>
    {visible && visible.items.length > 0 && <ManualValuationPanel
      key={`${portfolio}:${security}:${visible.as_of}:${pin?.after ?? ""}:${visible.snapshot_token}`}
      holdings={visible} afterAccountId={pin?.after ?? null} draft={manualDraft} setDraft={setManualDraft} onReload={restart} />}
    <div className="flex flex-wrap gap-x-5 text-sm"><Link to="/transactions" className="inline-flex min-h-11 items-center text-primary underline">記錄及核對交易</Link><Link to="/transfers" className="inline-flex min-h-11 items-center text-primary underline">記錄股票轉倉</Link></div>
  </div>;
}
