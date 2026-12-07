import { useCallback, useId, useState } from "react";
import { useFieldArray, useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { Link } from "react-router";
import { z } from "zod";
import { api, type components } from "@spm/contracts";
import { Field, SelectField } from "../../components/forms/fields";
import { Button } from "../../components/ui/button";
import { ApiRequestError, checked } from "../../lib/api";
import { checkedDeclarationPreview, declarationFormSchema, declarationRequest } from "./declaration-preview-validation";
import { validEstimateEvent } from "./estimate-validation";
import { sameId } from "./receipt-validation";
import { usePrivatePage } from "./use-private-page";

type Schemas = components["schemas"];
type Event = Schemas["DividendEventRecord"];
type Request = Schemas["DeclarationInput"];
type Values = z.infer<typeof declarationFormSchema>;
const kinds = { DECLARED: "記為宣告", ESTIMATED: "記為估算", UNKNOWN: "無法判定" } as const;
const states: Record<Schemas["DeclarationPreviewResult"]["state"], string> = {
  OWNER_REPORTED_DECLARED: "使用者記為宣告；未核實文件。",
  OWNER_REPORTED_ESTIMATED: "使用者記為估算；不代表實際收入。",
  CONFLICT: "所選解讀互相矛盾；請逐項核對。",
  UNKNOWN: "未知；所選引用不足以判定，不代表沒有其他來源。",
};

function Results({ request, event }: { request: Request; event: Event }) {
  const load = useCallback(async (_cursor: string | undefined, signal: AbortSignal) => {
    const csrf = checked(await api.GET("/api/v1/auth/csrf", { signal }));
    if (signal.aborted) throw new DOMException("Aborted", "AbortError");
    const header = { "X-CSRF-Token": csrf.csrf_token, "Idempotency-Key": crypto.randomUUID(), "If-Match": `"${request.revision_no}"` };
    return checkedDeclarationPreview(checked(await api.POST("/api/v1/dividends/events/{event_id}/declaration-preview", {
      params: { path: { event_id: request.event_id }, header }, body: request, signal,
    })), request, event);
  }, [request, event]);
  const result = usePrivatePage(`declaration:${JSON.stringify(request)}`, undefined, load);
  const ready = !!result.data && !result.isFetching && !result.isPaused && !result.isError;
  const error = result.error instanceof ApiRequestError ? result.error.message : result.error instanceof TypeError
    ? "網絡連線中斷，請檢查連線後重試。" : "宣告比較結果無法安全核對；請重新比較或檢查有效備份。";
  return <section aria-label="暫時宣告比較結果" className="grid min-w-0 gap-3 rounded-md border border-border bg-muted/20 p-4">
    <h4 className="font-medium">暫時宣告比較結果</h4>
    <p className="text-sm leading-7 text-secondary">只比較本次明確輸入的解讀，沒有儲存；不證明文件、事件關聯、持倉資格或付款，亦不代表來源歷史完整。</p>
    {result.isPaused ? <p role="status" className="text-sm text-secondary">連線已暫停；不顯示上次比較，重新連線後再核對。</p>
      : result.isFetching ? <p role="status" className="text-sm text-secondary">正在核對本次解讀…</p> : null}
    {result.isError && !result.isPaused && <div role="alert" className="grid gap-3 text-sm text-danger"><p>{error}</p>
      <div><Button type="button" variant="outline" onClick={() => result.refetch()}>重試宣告比較</Button></div></div>}
    {ready && result.data && <><p className="font-medium" aria-live="polite">{states[result.data.state]}</p>
      <p className="text-sm text-secondary">本次比較 {result.data.claims.length} 項引用解讀；不會將比較結果寫入事件。</p>
      {result.data.claims.length > 0 && <ul className="grid gap-2 text-sm leading-7">{result.data.claims.map(item => <li key={item.citation.id} className="break-words">
        {kinds[item.kind]}：{item.citation.citation}{item.citation.url_withheld ? "；網址含查詢或片段，未回傳。" : "。"}
      </li>)}</ul>}
      <div><Button type="button" variant="outline" onClick={() => result.refetch()}>重新比較解讀</Button></div></>}
  </section>;
}

export function DividendDeclarationPreview({ event, disabled }: { event: Event; disabled: boolean }) {
  const [target] = useState(() => structuredClone(event));
  const [submitted, setSubmitted] = useState<Request | null>(null);
  const confirmationId = useId();
  const { register, control, setValue, setError, handleSubmit, formState: { errors } } = useForm<Values>({
    resolver: zodResolver(declarationFormSchema), defaultValues: { claims: [], confirmEmpty: false },
  });
  const { fields, append, remove } = useFieldArray({ control, name: "claims" });
  const current = validEstimateEvent(target) && validEstimateEvent(event) && sameId(target.id, event.id)
    && sameId(target.current_revision_id, event.current_revision_id) && target.version === event.version && sameId(target.security_id, event.security_id);
  return <form aria-label="宣告與估算比較" className="grid min-w-0 gap-4 rounded-md border border-border p-4"
    onChange={() => setSubmitted(null)} onSubmit={event => void handleSubmit(values => {
      if (!current || disabled) return;
      const request = declarationRequest(target, values.claims, values.confirmEmpty);
      if (!request) { setError("root", { message: "輸入範圍無法安全核對；請重新檢查。" }); return; }
      setSubmitted(request);
    })(event)}>
    <h3 className="font-semibold">暫時比較宣告與估算</h3>
    <p className="text-sm leading-7 text-secondary">請自行輸入引用及解讀；這不會保存分類、修改事件或查證文件，也不代表持倉資格、收入或付款。</p>
    <p className="break-all text-sm text-secondary">固定事件 {target.id}；修訂 {target.current_revision_id}；版本 {target.version}。</p>
    {!current && <p role="alert" className="text-sm text-danger">事件版本已變更；請保留輸入並核對內容，關閉後重新開啟以使用目前版本。</p>}
    <Link to="/data-center/dividends" target="_blank" rel="noopener noreferrer" className="inline-flex min-h-11 items-center text-sm text-primary underline">另開分頁核對來源觀測</Link>
    {fields.map((field, index) => <fieldset key={field.id} className="grid min-w-0 gap-4 rounded-md border border-border p-4 sm:grid-cols-2">
      <legend className="px-1 text-sm font-medium">引用 {index + 1}</legend>
      <SelectField label={`引用 ${index + 1} 類型`} {...register(`claims.${index}.kind`)} error={errors.claims?.[index]?.kind?.message}>
        <option value="">請選擇</option><option value="DECLARED">記為宣告</option><option value="ESTIMATED">記為估算</option><option value="UNKNOWN">無法判定</option>
      </SelectField>
      <Field label={`引用 ${index + 1} 參考`} maxLength={600} {...register(`claims.${index}.citation`)} error={errors.claims?.[index]?.citation?.message} />
      <Field label={`引用 ${index + 1} 解讀依據`} maxLength={2002} {...register(`claims.${index}.reason`)} error={errors.claims?.[index]?.reason?.message} help="至少 10 字元；不要輸入密碼、token 或其他機密。" />
      <Field label={`引用 ${index + 1} 網址（選填）`} maxLength={2048} {...register(`claims.${index}.url`)} error={errors.claims?.[index]?.url?.message} help="不會抓取網址；含查詢或片段的網址不會在回應中提供。" />
      <Field label={`引用 ${index + 1} 來源識別碼（選填）`} maxLength={64} {...register(`claims.${index}.observation_id`)} error={errors.claims?.[index]?.observation_id?.message} />
      <Field label={`引用 ${index + 1} 原始來源雜湊（選填）`} maxLength={64} {...register(`claims.${index}.source_sha256`)} error={errors.claims?.[index]?.source_sha256?.message} help="有來源時須同時提供原始雜湊；不代表來源與事件已核實關聯。" />
      <div className="sm:col-span-2"><Button type="button" variant="outline" onClick={() => { setSubmitted(null); if (fields.length === 1) setValue("confirmEmpty", false); remove(index); }} aria-label={`移除引用 ${index + 1}`}>移除此引用</Button></div>
    </fieldset>)}
    <div><Button type="button" variant="outline" disabled={fields.length >= 100} onClick={() => {
      setSubmitted(null); setValue("confirmEmpty", false);
      append({ citation_id: crypto.randomUUID(), kind: "", citation: "", reason: "", url: "", observation_id: "", source_sha256: "" });
    }}>新增引用解讀</Button></div>
    <p className="text-sm text-secondary">目前列出 {fields.length} / 100 項；未列出不代表沒有其他引用。</p>
    {fields.length === 0 && <div><label className="flex min-h-11 items-start gap-3 text-sm leading-7"><input className="mt-2 shrink-0" type="checkbox"
      aria-invalid={!!errors.confirmEmpty} aria-describedby={errors.confirmEmpty ? `${confirmationId}-empty` : undefined} {...register("confirmEmpty")} />我確認本次不列引用；不代表沒有其他來源。</label>
      {errors.confirmEmpty && <p id={`${confirmationId}-empty`} role="alert" className="text-sm text-danger">{errors.confirmEmpty.message}</p>}</div>}
    {errors.root?.message && <p role="alert" className="text-sm text-danger">{errors.root.message}</p>}
    <div><Button type="submit" disabled={disabled || !current}>比較已輸入解讀</Button></div>
    {submitted && current && !disabled && <Results key={JSON.stringify(submitted)} request={submitted} event={target} />}
  </form>;
}
