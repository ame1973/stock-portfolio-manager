import { useCallback, useState } from "react";
import { api } from "@spm/contracts";
import { Field, SelectField } from "../../components/forms/fields";
import { Button } from "../../components/ui/button";
import { ApiRequestError, checked } from "../../lib/api";
import { SecurityName } from "../ledger/ReferenceName";
import { usePageState } from "../settings/data";
import { eventTypeLabels, statuses } from "./event-labels";
import { checkedTimelinePage, monthBounds, timelineDay, type DateBasis } from "./timeline-validation";
import { usePrivatePage } from "./use-private-page";

const weekdays = ["日", "一", "二", "三", "四", "五", "六"];
const limit = 25;

function currentMonth() {
  const now = new Date();
  return `${String(now.getFullYear()).padStart(4, "0")}-${String(now.getMonth() + 1).padStart(2, "0")}`;
}

function TimelineMonth({ month, basis, selectedDay, onSelectedDayChange, disabled, onOpenEvent }: {
  month: string; basis: DateBasis; selectedDay: string | undefined; onSelectedDayChange: (day: string | undefined) => void;
  disabled: boolean; onOpenEvent: (eventId: string) => void;
}) {
  const bounds = monthBounds(month)!;
  const from = selectedDay ?? bounds.from; const to = selectedDay ?? bounds.to;
  const page = usePageState();
  const load = useCallback(async (cursor: string | undefined, signal: AbortSignal) => checkedTimelinePage(checked(await api.GET(
    "/api/v1/dividends/events/timeline", { params: { query: { date_basis: basis, from_date: from, to_date: to, cursor, limit } }, signal }
  )), basis, month, limit, cursor, selectedDay), [basis, month, from, to, selectedDay]);
  const result = usePrivatePage(`timeline:${basis}:${month}:${selectedDay ?? "all"}`, page.cursor, load);
  const ready = !!result.data && !result.isFetching && !result.isPaused && !result.isError;
  const error = result.error instanceof ApiRequestError ? result.error.message : result.error instanceof TypeError
    ? "網絡連線中斷，請檢查連線後重試。" : "股息時間線無法安全核對；請重新載入或檢查有效備份。";
  const label = basis === "EX_DATE" ? "除淨日" : "付款日";
  const counts = new Map<string, number>();
  if (ready && result.data) for (const item of result.data.items) {
    const day = timelineDay(item, basis); counts.set(day, (counts.get(day) ?? 0) + 1);
  }
  const weeks = Math.ceil((bounds.offset + bounds.days) / 7);

  return <>
    <div><Button type="button" variant="outline" disabled={result.isFetching || result.isPaused} onClick={() => result.refetch()}>重新載入時間線</Button></div>
    {result.isPaused ? <p role="status" className="text-sm text-secondary">連線已暫停；重新連線後再核對，不顯示舊資料。</p>
      : result.isFetching ? <p role="status" className="text-sm text-secondary">正在讀取已記錄日期…</p> : null}
    {result.isError && !result.isPaused && <div role="alert" className="grid gap-3 text-sm text-danger"><p>{error}</p>
      <div className="flex flex-wrap gap-3"><Button type="button" variant="outline" onClick={() => result.refetch()}>重試時間線</Button>
        {page.number > 1 && <Button type="button" variant="outline" onClick={() => page.reset()}>回到時間線第一頁</Button>}</div></div>}
    {selectedDay && <p aria-live="polite" className="text-sm text-secondary">已選 {selectedDay}；再次選擇可返回整月，其他日期未查詢。</p>}
    <div className="min-w-0 overflow-x-auto">
      <table aria-label={`${month} 已記錄${label}`} className="w-full min-w-[320px] table-fixed border-collapse text-center text-sm">
        <caption className="sr-only">{month} 已記錄{label}；數字僅代表本頁。</caption>
        <thead><tr>{weekdays.map(day => <th key={day} scope="col" className="pb-2 font-medium"><span className="sr-only">星期</span>{day}</th>)}</tr></thead>
        <tbody>{Array.from({ length: weeks }, (_, week) => <tr key={week}>{weekdays.map((weekday, column) => {
          const day = week * 7 + column - bounds.offset + 1;
          if (day < 1 || day > bounds.days) return <td key={weekday} aria-hidden="true" className="border border-border bg-muted/30" />;
          const iso = `${month}-${String(day).padStart(2, "0")}`; const count = counts.get(iso) ?? 0;
          const covered = ready && (!selectedDay || selectedDay === iso);
          const description = !ready ? "本頁數量尚未核對" : covered ? `本頁 ${count} 筆` : "本頁未查詢";
          return <td key={weekday} className="border border-border p-0 align-top">
            <Button type="button" variant="outline" aria-label={`${iso}，${description}`} aria-pressed={selectedDay === iso}
              className={`h-14 w-full flex-col gap-0 rounded-none border-0 p-1 font-normal focus-visible:outline-offset-[-2px] sm:h-16 ${selectedDay === iso ? "bg-primary text-primary-foreground hover:bg-primary" : ""}`}
              onClick={() => { page.reset(); onSelectedDayChange(selectedDay === iso ? undefined : iso); }}>
              <time dateTime={iso} className="font-medium tabular-nums">{day}</time>
              <span className="text-xs">{covered ? (count ? `${count} 筆` : "—") : "…"}</span>
            </Button>
          </td>;
        })}</tr>)}</tbody>
      </table>
    </div>
    {ready && result.data && <>
      {result.data.items.length === 0 ? <p className="text-sm text-secondary">此頁沒有已記錄的事件日期；不代表該月份沒有事件。</p>
        : <ul aria-label="本頁時間線事件" className="divide-y divide-border">{result.data.items.map(item => <li key={item.id} className="grid min-w-0 gap-2 py-4 text-sm leading-7">
          <div className="flex flex-wrap items-start justify-between gap-2"><p><time dateTime={timelineDay(item, basis)}>{label} {timelineDay(item, basis)}</time>；{eventTypeLabels[item.event_type]}</p>
            <span className="rounded-md border border-border px-2">{statuses[item.workflow_status]}</span></div>
          <p className="font-medium"><SecurityName id={item.security_id} /></p>
          <p className="break-words">每股事件金額（非收入）：{item.currency} {item.dps}</p>
          <div><Button type="button" variant="outline" disabled={disabled} onClick={() => onOpenEvent(item.id)}>查看此時間線事件</Button></div>
        </li>)}</ul>}
      <div className="flex flex-wrap items-center gap-3"><Button type="button" variant="outline" disabled={page.number === 1} onClick={() => page.previous()}>上一頁時間線</Button>
        <p className="text-sm text-secondary">第 {page.number} 頁；本頁 {result.data.items.length} 筆。{result.data.next_cursor ? "還有下一頁；日曆數字只計本頁。" : "每頁各自讀取，不能推定歷史完整。"}</p>
        <Button type="button" variant="outline" disabled={!result.data.next_cursor} onClick={() => { if (result.data?.next_cursor) page.next(result.data.next_cursor); }}>下一頁時間線</Button></div>
    </>}
  </>;
}

export function DividendTimeline({ onOpenEvent, disabled = false, refresh = 0 }: {
  onOpenEvent: (eventId: string) => void; disabled?: boolean; refresh?: number;
}) {
  const [month, setMonth] = useState(currentMonth);
  const [basis, setBasis] = useState<DateBasis>("EX_DATE");
  const [selectedDay, setSelectedDay] = useState<string | undefined>();
  const valid = !!monthBounds(month);
  return <section aria-label="股息時間線" className="grid min-w-0 gap-4 rounded-lg border border-border bg-surface p-4">
    <h2 className="text-lg font-semibold">股息時間線</h2>
    <p className="text-sm leading-7 text-secondary">只顯示已記錄日期；未知日期不列入。每頁獨立讀取，日曆數字只計本頁，歷史完整性未驗證。選擇日期可查看當日，重按可返回整月。事件不代表付款、收入或持倉資格；目前未區分已宣告與估算。</p>
    <div className="grid gap-4 sm:grid-cols-2">
      <Field label="時間線月份" type="month" min="0001-01" max="9999-12" value={month} onChange={event => { setMonth(event.target.value); setSelectedDay(undefined); }} error={valid ? undefined : "請選擇有效月份（0001-01 至 9999-12）。"} />
      <SelectField label="時間線日期依據" value={basis} onChange={event => { setBasis(event.target.value as DateBasis); setSelectedDay(undefined); }}>
        <option value="EX_DATE">除淨日</option><option value="PAY_DATE">付款日</option>
      </SelectField>
    </div>
    {valid && <TimelineMonth key={`${basis}:${month}:${refresh}`} month={month} basis={basis} selectedDay={selectedDay} onSelectedDayChange={setSelectedDay} disabled={disabled} onOpenEvent={onOpenEvent} />}
  </section>;
}
