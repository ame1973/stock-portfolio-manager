import { z } from "zod";
import type { components } from "@spm/contracts";
import { date, price } from "../ledger/inputs";
import { validEstimateEvent } from "./estimate-validation";
import { eventTypes } from "./event-validation";

export type DateBasis = "EX_DATE" | "PAY_DATE";
type Event = components["schemas"]["DividendEventRecord"];
type Page = components["schemas"]["Page_DividendEventRecord_"] & { next_cursor: string | null };

const envelope = z.strictObject({ items: z.array(z.unknown()).max(100), next_cursor: z.string().min(1).max(1500).nullable() });
const display = z.object({ ex_date: date, pay_date: date.nullable(), event_type: z.enum(eventTypes),
  workflow_status: z.enum(["PROVISIONAL", "CORROBORATED", "VERIFIED", "CONFLICT", "INCOMPLETE", "WITHDRAWN"]),
  currency: z.enum(["HKD", "USD"]), dps: price });

export function monthBounds(month: string) {
  if (!/^(?!0000)[0-9]{4}-(0[1-9]|1[0-2])$/.test(month)) return null;
  const year = Number(month.slice(0, 4)); const index = Number(month.slice(5, 7));
  const calendar = new Date(0);
  calendar.setUTCFullYear(year, index, 0);
  const days = calendar.getUTCDate();
  calendar.setUTCFullYear(year, index - 1, 1);
  return { from: `${month}-01`, to: `${month}-${String(days).padStart(2, "0")}`, days, offset: calendar.getUTCDay() };
}

function cursorPair(value: string): [string, string] | null {
  try {
    if (value.length > 1500 || value.length % 4 !== 0 || !/^[A-Za-z0-9_-]+={0,2}$/.test(value)) return null;
    const pair: unknown = JSON.parse(atob(value.replace(/-/g, "+").replace(/_/g, "/")));
    if (!Array.isArray(pair) || pair.length !== 2 || !date.safeParse(pair[0]).success || !z.uuid().safeParse(pair[1]).success) return null;
    return [pair[0] as string, (pair[1] as string).toLowerCase()];
  } catch { return null; }
}

export function checkedTimelinePage(value: unknown, basis: DateBasis, month: string, limit = 25, cursor?: string, selectedDay?: string): Page {
  try {
    const bounds = monthBounds(month);
    if (!bounds || !["EX_DATE", "PAY_DATE"].includes(basis) || !Number.isInteger(limit) || limit < 1 || limit > 100
      || !envelope.safeParse(value).success || (selectedDay !== undefined && (!date.safeParse(selectedDay).success || selectedDay.slice(0, 7) !== month))) throw new Error();
    const from = selectedDay ?? bounds.from; const to = selectedDay ?? bounds.to;
    const page = value as Page;
    if (page.items.length > limit || (page.next_cursor !== null && page.items.length !== limit)) throw new Error();
    let previous = cursor === undefined ? null : cursorPair(cursor);
    if (cursor !== undefined && (!previous || previous[0] < from || previous[0] > to)) throw new Error();
    const ids = new Set<string>(); const revisions = new Set<string>();
    for (const item of page.items) {
      if (!validEstimateEvent(item) || !display.safeParse(item).success) throw new Error();
      const day = basis === "EX_DATE" ? item.ex_date : item.pay_date;
      const id = item.id.toLowerCase(); const revision = item.current_revision_id.toLowerCase();
      if (!day || day < from || day > to || ids.has(id) || revisions.has(revision)
        || (previous !== null && (day > previous[0] || (day === previous[0] && id >= previous[1])))) throw new Error();
      ids.add(id); revisions.add(revision); previous = [day, id];
    }
    if (page.next_cursor !== null) {
      const next = cursorPair(page.next_cursor);
      if (!next || !previous || next[0] !== previous[0] || next[1] !== previous[1]) throw new Error();
    }
    return page;
  } catch { throw new Error("股息時間線無法安全核對；請重新載入或檢查有效備份。"); }
}

export function timelineDay(event: Event, basis: DateBasis): string {
  return (basis === "EX_DATE" ? event.ex_date : event.pay_date)!;
}
