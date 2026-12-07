import { describe, expect, it } from "vitest";
import { event } from "./projection-test-data";
import { checkedTimelinePage, monthBounds } from "./timeline-validation";

const first = { ...event, id: "a1111111-1111-4111-8111-111111111112", ex_date: "2026-11-03", pay_date: "2026-11-18" };
const second = { ...event, id: "a1111111-1111-4111-8111-111111111111", current_revision_id: "b2222222-2222-4222-8222-222222222223", ex_date: "2026-11-03", pay_date: null };
const cursor = (day: string, id: string) => btoa(JSON.stringify([day, id])).replace(/\+/g, "-").replace(/\//g, "_");
const page = { items: [first, second], next_cursor: null };

describe("recorded event calendar validation", () => {
  it("calculates real month bounds, including century leap rules and years below 100", () => {
    expect(monthBounds("2026-11")).toEqual({ from: "2026-11-01", to: "2026-11-30", days: 30, offset: 0 });
    expect(monthBounds("2000-02")?.to).toBe("2000-02-29");
    expect(monthBounds("1900-02")?.to).toBe("1900-02-28");
    expect(monthBounds("0001-01")?.offset).toBe(1);
    expect(monthBounds("9999-12")?.to).toBe("9999-12-31");
    for (const invalid of ["", "0000-01", "2026-00", "2026-13", "26-11", "2026-1", "2026-02-01", "2026-02\n"]) expect(monthBounds(invalid)).toBeNull();
  });

  it("accepts only the selected recorded date, with an explicitly bounded cursor", () => {
    expect(checkedTimelinePage(page, "EX_DATE", "2026-11", 2)).toBe(page);
    const one = { items: [first], next_cursor: cursor(first.ex_date, first.id) };
    expect(checkedTimelinePage(one, "EX_DATE", "2026-11", 1)).toBe(one);
    expect(checkedTimelinePage({ items: [second], next_cursor: null }, "EX_DATE", "2026-11", 1, one.next_cursor).items).toEqual([second]);
    expect(checkedTimelinePage({ items: [first], next_cursor: null }, "PAY_DATE", "2026-11", 25).items).toEqual([first]);
  });

  it.each([
    { items: [first, first] }, { items: [second, first] }, { items: [], next_cursor: "opaque" },
    { items: [first], next_cursor: cursor(first.ex_date, second.id) }, { items: [first], next_cursor: "not-base64" },
    { items: [{ ...first, ex_date: "2026-12-01" }] }, { items: [{ ...first, ex_date: "2026-11-31" }] },
    { items: [{ ...first, scope: "COMPLETE" }] }, { items: [{ ...first, eligibility_scope: "ESTABLISHED" }] },
    { items: [{ ...first, workflow_status: "PAID" }] }, { items: [{ ...first, event_type: "OTHER" }] },
    { items: [{ ...first, currency: "EUR" }] }, { items: [{ ...first, dps: "1e2" }] },
    { items: [{ ...first, id: "not-an-id" }] }, { items: [first, { ...second, current_revision_id: first.current_revision_id }] },
    { unexpected: "private detail" }, { next_cursor: "" },
  ])("rejects inconsistent selected records or pagination", change => {
    expect(() => checkedTimelinePage({ ...page, ...change }, "EX_DATE", "2026-11", 2)).toThrow(/無法安全核對/);
  });

  it("accepts only records and cursors within the explicitly selected day", () => {
    expect(checkedTimelinePage({ items: [first], next_cursor: null }, "EX_DATE", "2026-11", 25, undefined, "2026-11-03").items).toEqual([first]);
    expect(() => checkedTimelinePage({ items: [first], next_cursor: null }, "EX_DATE", "2026-11", 25, undefined, "2026-11-04")).toThrow(/無法安全核對/);
    expect(() => checkedTimelinePage(page, "EX_DATE", "2026-11", 25, cursor("2026-11-04", first.id), "2026-11-03")).toThrow(/無法安全核對/);
    for (const day of ["", "2026-11-31", "2026-12-03", "2026-11-03\n"]) {
      expect(() => checkedTimelinePage(page, "EX_DATE", "2026-11", 25, undefined, day)).toThrow(/無法安全核對/);
    }
  });

  it("rejects unknown pay dates, out-of-range cursors and repeated prior rows", () => {
    expect(() => checkedTimelinePage(page, "PAY_DATE", "2026-11", 25)).toThrow(/無法安全核對/);
    expect(() => checkedTimelinePage({ items: [first], next_cursor: null }, "EX_DATE", "2026-11", 25, cursor(first.ex_date, first.id))).toThrow(/無法安全核對/);
    expect(() => checkedTimelinePage(page, "EX_DATE", "2026-11", 25, cursor("2026-12-01", first.id))).toThrow(/無法安全核對/);
    expect(() => checkedTimelinePage(page, "EX_DATE", "0000-01", 25)).toThrow(/無法安全核對/);
    expect(() => checkedTimelinePage(page, "OTHER" as never, "2026-11", 25)).toThrow(/無法安全核對/);
    expect(() => checkedTimelinePage(page, "EX_DATE", "2026-11", 0)).toThrow(/無法安全核對/);
  });
});
