import { useEffect, useRef, useState, type Dispatch, type FormEvent, type SetStateAction } from "react";
import { api, type components } from "@spm/contracts";
import { Field } from "../../components/forms/fields";
import { Button } from "../../components/ui/button";
import { checked, failureMessage, mutationHeaders } from "../../lib/api";
import { date, fx, quantity } from "../ledger/inputs";
import { AccountName } from "../ledger/ReferenceName";
import type { ManualDraft } from "./manual-valuation-draft";

type Schemas = components["schemas"];
type Holdings = Schemas["PortfolioSecurityHoldings"];
type Input = Schemas["ManualValuationInput"];
type Result = Schemas["ManualValuationResult"];
const qualities: Record<Result["items"][number]["quality"], string> = {
  MANUAL_ON_DATE: "人工資料與生效日相同；來源未核實，不代表即時",
  STALE: "資料早於生效日，已過期；不得當作即時價格",
  MISSING_QUOTE: "缺少報價，估值未知，不是零",
  MISSING_FX: "缺少 USD/HKD 匯率，估值未知，不是零",
  NEEDS_REVIEW: "持倉需要覆核，沒有可用估值",
};

function normalizedDecimal(value: string) {
  const [whole = "", fraction = ""] = value.split(".");
  return `${whole.replace(/^0+(?=\d)/, "")}.${fraction.replace(/0+$/, "")}`;
}

function checkedResult(result: Result, request: Input, holdings: Holdings): Result {
  const quoteQuality = !request.quote ? "MISSING" : request.quote.as_of < request.as_of ? "STALE" : "ON_DATE";
  const fxQuality = request.quote_currency === "HKD" ? "IDENTITY" : !request.fx ? "MISSING" : request.fx.as_of < request.as_of ? "STALE" : "ON_DATE";
  const sameQuote = result.quote === null && request.quote === null || !!result.quote && !!request.quote
    && normalizedDecimal(result.quote.price) === normalizedDecimal(request.quote.price)
    && result.quote.as_of === request.quote.as_of && result.quote.source === request.quote.source;
  const sameFx = result.fx === null && request.fx === null || !!result.fx && !!request.fx
    && normalizedDecimal(result.fx.rate) === normalizedDecimal(request.fx.rate)
    && result.fx.as_of === request.fx.as_of && result.fx.source === request.fx.source;
  const withheld = holdings.quality !== "RECORDED" || holdings.items.some(item => item.quality !== "RECORDED");
  const invalidItems = result.items.length !== holdings.items.length || result.items.some((item, index) => {
    const record = holdings.items[index];
    if (!record || item.account_id !== record.account_id) return true;
    const expected = withheld ? "NEEDS_REVIEW"
      : !request.quote ? "MISSING_QUOTE" : request.quote_currency === "USD" && !request.fx ? "MISSING_FX"
        : quoteQuality === "STALE" || fxQuality === "STALE" ? "STALE" : "MANUAL_ON_DATE";
    if (item.quality !== expected) return true;
    if (expected === "MANUAL_ON_DATE" || expected === "STALE") {
      return typeof item.market_value_hkd !== "string" || !/^[0-9]+\.[0-9]{6}$/.test(item.market_value_hkd)
        || typeof item.unrealized_hkd !== "string" || !/^-?[0-9]+\.[0-9]{6}$/.test(item.unrealized_hkd);
    }
    return item.market_value_hkd !== null || item.unrealized_hkd !== null;
  });
  if (result.portfolio_id !== holdings.portfolio_id || result.security_id !== holdings.security_id
    || result.as_of !== request.as_of || result.quote_currency !== request.quote_currency
    || result.holdings_revision !== request.holdings_revision || result.holdings_snapshot_token !== request.holdings_snapshot_token
    || result.after_account_id !== request.after_account_id || result.holdings_quality !== holdings.quality
    || result.input_origin !== "MANUAL" || result.scope !== "EPHEMERAL_MANUAL_VALUATION_ONLY"
    || result.history_completeness !== "UNVERIFIED" || result.source_verification !== "NOT_ESTABLISHED"
    || result.aggregation !== "NOT_PROVIDED" || result.quote_quality !== quoteQuality || result.fx_quality !== fxQuality
    || !sameQuote || !sameFx || invalidItems || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z$/.test(result.calculated_at)) {
    throw new Error("估值回覆與已選持倉或輸入不符，沒有顯示數值；請重新讀取持倉。");
  }
  return result;
}

function validatedInput(draft: ManualDraft, holdings: Holdings, afterAccountId: string | null): Input {
  const input = (amount: string, day: string, source: string, kind: "quote" | "fx") => {
    if (!amount && !day && !source) return null;
    const number = kind === "quote" ? quantity : fx;
    const label = kind === "quote" ? "報價" : "匯率";
    if (amount.length > 50 || !number.safeParse(amount).success || !date.safeParse(day).success
      || day > holdings.as_of || !source.trim() || Array.from(source.trim()).length > 100
      || Array.from(source).some(character => character.charCodeAt(0) < 32 || character.charCodeAt(0) === 127)) {
      throw new Error(`${label}金額必須為正數，並須提供不晚於持倉生效日的有效日期及來源；或將三項全部留空。`);
    }
    return { amount, as_of: day, source: source.trim() };
  };
  const quote = input(draft.price, draft.quoteDate, draft.quoteSource, "quote");
  const rate = holdings.quote_currency === "USD" ? input(draft.fx, draft.fxDate, draft.fxSource, "fx") : null;
  return {
    as_of: holdings.as_of, quote_currency: holdings.quote_currency,
    holdings_revision: holdings.data_revision, holdings_snapshot_token: holdings.snapshot_token,
    after_account_id: afterAccountId, limit: 25,
    quote: quote ? { price: quote.amount, as_of: quote.as_of, source: quote.source } : null,
    fx: rate ? { rate: rate.amount, as_of: rate.as_of, source: rate.source } : null,
  };
}

export function ManualValuationPanel({ holdings, afterAccountId, draft, setDraft, onReload }: {
  holdings: Holdings; afterAccountId: string | null; draft: ManualDraft;
  setDraft: Dispatch<SetStateAction<ManualDraft>>; onReload: () => void;
}) {
  const [result, setResult] = useState<Result | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const active = useRef<AbortController | null>(null);
  useEffect(() => () => { active.current?.abort(); }, []);
  function edit(key: keyof ManualDraft, value: string) { setDraft(previous => ({ ...previous, [key]: value })); setResult(null); setError(null); }
  async function calculate(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (active.current) return;
    let body: Input;
    try { body = validatedInput(draft, holdings, afterAccountId); }
    catch (cause) { setResult(null); setError(failureMessage(cause)); return; }
    const controller = new AbortController();
    active.current = controller; setPending(true); setError(null); setResult(null);
    try {
      const header = await mutationHeaders();
      if (controller.signal.aborted) return;
      const data = checked(await api.POST("/api/v1/portfolios/{portfolio_id}/securities/{security_id}/valuation-preview", {
        params: { path: { portfolio_id: holdings.portfolio_id, security_id: holdings.security_id }, header }, body, signal: controller.signal,
      }));
      if (controller.signal.aborted) return;
      setResult(checkedResult(data, body, holdings));
    } catch (cause) {
      if (!controller.signal.aborted) setError(failureMessage(cause));
    } finally {
      if (active.current === controller) { active.current = null; if (!controller.signal.aborted) setPending(false); }
    }
  }
  const visible = result?.holdings_snapshot_token === holdings.snapshot_token ? result : null;
  return <section aria-label="手動估值" className="panel grid min-w-0 gap-5">
    <div><h2 className="text-lg font-semibold">手動估值</h2>
      <p className="mt-2 text-sm leading-7 text-secondary">只計算本頁已記錄的帳戶持倉；請自行提供有日期及來源的價格。輸入與結果不會儲存或送往資料供應商，也不會改寫歷史成本。</p>
      <p className="mt-2 text-sm leading-7 text-secondary">日期早於持倉生效日會標為過期；同日不代表即時或已核實。沒有報價／匯率時可留空，未知不會變成零。</p></div>
    <form className="grid gap-5" onSubmit={event => void calculate(event)}>
      <fieldset disabled={pending} className="grid min-w-0 gap-5">
        <legend className="text-sm font-semibold">人工報價（{holdings.quote_currency}／股）</legend>
        <div className="grid min-w-0 gap-4 md:grid-cols-3">
          <Field label="手動每股報價" inputMode="decimal" maxLength={50} value={draft.price} onChange={event => edit("price", event.target.value)} />
          <Field label="報價日期" type="date" value={draft.quoteDate} onChange={event => edit("quoteDate", event.target.value)} />
          <Field label="報價來源" maxLength={100} value={draft.quoteSource} onChange={event => edit("quoteSource", event.target.value)} />
        </div>
        {holdings.quote_currency === "USD" ? <><h3 className="text-sm font-semibold">人工換算（1 USD = HKD）</h3>
          <div className="grid min-w-0 gap-4 md:grid-cols-3">
            <Field label="手動 USD/HKD 匯率" inputMode="decimal" maxLength={50} value={draft.fx} onChange={event => edit("fx", event.target.value)} />
            <Field label="匯率日期" type="date" value={draft.fxDate} onChange={event => edit("fxDate", event.target.value)} />
            <Field label="匯率來源" maxLength={100} value={draft.fxSource} onChange={event => edit("fxSource", event.target.value)} />
          </div></> : <p className="text-sm leading-7 text-secondary">HKD 對 HKD 使用數學恆等 1，不使用外幣匯率。</p>}
      </fieldset>
      {error && <div role="alert" className="grid gap-3 text-sm leading-7 text-danger"><p>{error}</p><div><Button variant="outline" type="button" onClick={onReload}>重新讀取持倉</Button></div></div>}
      <div><Button type="submit" disabled={pending}>{pending ? "正在計算…" : "計算手動估值"}</Button></div>
      <p className="text-xs leading-6 text-secondary">金額僅在伺服器以 Decimal 計算，顯示至六位小數；不會合計組合、現金或股息。切換證券、日期或帳戶分頁會清除本次輸入。</p>
    </form>
    {visible && <div className="grid gap-4" aria-label="本頁手動估值結果">
      <div className="border-t border-border pt-4 text-sm leading-7"><h3 className="font-semibold">本頁帳戶手動估值</h3>
        <p>有效日：{visible.as_of}；伺服器計算時間：{visible.calculated_at}。</p>
        <p>報價：{visible.quote ? `${visible.quote.price} ${visible.quote_currency}／股，${visible.quote.as_of}，${visible.quote.source}` : "未提供"}；{visible.quote_quality === "STALE" ? "早於有效日，已過期" : visible.quote_quality === "ON_DATE" ? "同日，非即時保證" : "未知"}。</p>
        <p>匯率：{visible.fx_quality === "IDENTITY" ? "HKD/HKD 恆等 1" : visible.fx ? `1 USD = ${visible.fx.rate} HKD，${visible.fx.as_of}，${visible.fx.source}` : "未提供"}；{visible.fx_quality === "STALE" ? "早於有效日，已過期" : visible.fx_quality === "ON_DATE" ? "同日，非即時保證" : visible.fx_quality === "IDENTITY" ? "數學恆等" : "未知"}。</p>
        <p className="text-secondary">來源未經驗證；這不是 NAV、投資報酬率或完整帳簿證明。</p></div>
      <ul className="divide-y divide-border rounded-md border border-border">
        {visible.items.map(item => <li key={item.account_id} className="grid gap-3 p-4 text-sm">
          <h4 className="font-semibold"><AccountName id={item.account_id} /></h4>
          <p className="leading-7 text-secondary">{qualities[item.quality]}</p>
          <dl className="grid gap-4 sm:grid-cols-2">
            <div><dt className="text-secondary">手動價格估算市值（HKD）</dt><dd className="mt-1 break-all font-medium">{item.market_value_hkd === null ? "未知，不是零" : `HKD ${item.market_value_hkd}`}</dd></div>
            <div><dt className="text-secondary">估算未實現損益（HKD）</dt><dd className="mt-1 break-all font-medium">{item.unrealized_hkd === null ? "未知，不是零" : `HKD ${item.unrealized_hkd}`}</dd></div>
          </dl>
        </li>)}
      </ul>
    </div>}
  </section>;
}
