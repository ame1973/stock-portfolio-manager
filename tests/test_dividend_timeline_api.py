"""Owner-scoped calendar reads use actual event dates without granting income."""

from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import Request
from sqlalchemy import Connection, Engine, RowMapping

import spm_api.dividend_event_routes as routes
import spm_api.dividend_event_writer as writer
from spm_api.audit import now, stamp
from spm_api.db import savepoint, unit_of_work
from spm_api.errors import ApiError
from spm_api.pagination import PageQuery
from spm_api.security import COOKIE, CSRF_COOKIE, Auth, issue_session
from tests.helpers import database_snapshot
from tests.test_dividend_tax_api import book as book

pytestmark = pytest.mark.anyio
PATH = "/api/v1/dividends/events/timeline"


class Rollback(Exception):
    """Rollback an injected synthetic write."""


def append(
    engine: Engine, book: dict[str, Any], *, ex_date: str, pay_date: str | None
) -> writer.EventIntent:
    terms = book["event"].terms.model_copy(update={"ex_date": ex_date, "pay_date": pay_date})
    intent = writer.EventIntent.model_validate(
        {
            "event_id": uuid4(),
            "revision_id": uuid4(),
            "revision_no": 1,
            "kind": "MANUAL",
            "terms": terms,
            "citation": "Synthetic timeline reference",
            "reason": "Synthetic date-only timeline decision",
        }
    )
    with unit_of_work(engine, write=True) as con:
        writer.save(con, UUID(book["owner"]["id"]), intent, at=now(), request_id=uuid4())
    return intent


async def pages(client: httpx.AsyncClient, **params: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    cursor = None
    while True:
        query = {**params, "limit": "1"}
        if cursor:
            query["cursor"] = cursor
        response = await client.get(PATH, params=query)
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        items.extend(response.json()["items"])
        cursor = response.json()["next_cursor"]
        if cursor is None:
            return items


async def test_switches_date_basis_and_pages_same_day_events_without_inventing_dates(
    client: httpx.AsyncClient, engine: Engine, book: dict[str, Any]
) -> None:
    a = append(engine, book, ex_date="2026-01-04", pay_date="2026-01-12")
    b = append(engine, book, ex_date="2026-01-07", pay_date="2026-01-11")
    c = append(engine, book, ex_date="2026-01-05", pay_date="2026-01-12")
    missing = append(engine, book, ex_date="2026-01-25", pay_date=None)
    before = database_snapshot(engine)
    filters = {"from_date": "2026-01-01", "to_date": "2026-01-31", "q": "0005"}
    ex = await pages(client, date_basis="EX_DATE", **filters)
    pay = await pages(client, date_basis="PAY_DATE", **filters)
    assert [row["id"] for row in ex] == [
        str(missing.event_id),
        str(book["event"].event_id),
        str(b.event_id),
        str(c.event_id),
        str(a.event_id),
    ]
    assert [row["id"] for row in pay] == [
        *sorted([str(a.event_id), str(c.event_id)], reverse=True),
        str(b.event_id),
    ]
    assert all(row["pay_date"] is not None for row in pay)
    assert all(row["scope"] == "OWNER_EVENT_DECISION_ONLY" for row in ex + pay)
    assert all(row["eligibility_scope"] == "NOT_ESTABLISHED" for row in ex + pay)
    assert all(row["document_verification"] == "NOT_ESTABLISHED" for row in ex + pay)
    assert database_snapshot(engine) == before


async def test_filters_are_literal_and_unknown_dates_are_not_zero(
    client: httpx.AsyncClient, engine: Engine, book: dict[str, Any]
) -> None:
    known = append(engine, book, ex_date="2026-01-04", pay_date="2026-01-12")
    before = database_snapshot(engine)
    for query in ("%", "_", "\\"):
        response = await client.get(PATH, params={"date_basis": "PAY_DATE", "q": query})
        assert response.status_code == 200 and response.json()["items"] == []
    response = await client.get(
        PATH,
        params={
            "date_basis": "PAY_DATE",
            "security_id": str(book["event"].terms.security_id),
            "workflow_status": "PROVISIONAL",
        },
    )
    assert response.status_code == 200
    assert [item["id"] for item in response.json()["items"]] == [str(known.event_id)]
    assert database_snapshot(engine) == before


@pytest.mark.parametrize(
    "params",
    [
        {"date_basis": "INVALID"},
        {"date_basis": "EX_DATE", "from_date": "2026-02-01", "to_date": "2026-01-01"},
        {"date_basis": "PAY_DATE", "from_date": "2026-02-30"},
        {"date_basis": "EX_DATE", "cursor": "not-a-cursor"},
    ],
)
async def test_invalid_timeline_parameters_are_private_422(
    client: httpx.AsyncClient, book: dict[str, Any], params: dict[str, str]
) -> None:
    response = await client.get(PATH, params=params)
    assert response.status_code == 422
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["request_id"] == response.headers["x-request-id"]


async def test_anonymous_and_foreign_owner_are_not_given_event_details(
    client: httpx.AsyncClient, engine: Engine, book: dict[str, Any]
) -> None:
    with unit_of_work(engine, write=True) as con:
        owner = str(uuid4())
        con.exec_driver_sql(
            "INSERT INTO owners(id,password_hash,password_changed_at,created_at) VALUES (?,?,?,?)",
            (owner, "synthetic-owner", stamp(), stamp()),
        )
        token, csrf, _ = issue_session(con, owner, "synthetic-other-owner")
    client.cookies.clear()
    anonymous = await client.get(PATH, params={"date_basis": "EX_DATE"})
    assert anonymous.status_code == 401 and anonymous.headers["cache-control"] == "no-store"
    client.cookies.set(COOKIE, token)
    client.cookies.set(CSRF_COOKIE, csrf)
    before = database_snapshot(engine)
    foreign = await client.get(PATH, params={"date_basis": "EX_DATE"})
    assert foreign.status_code == 200 and foreign.json()["items"] == []
    assert str(book["event"].event_id) not in foreign.text
    assert database_snapshot(engine) == before


async def test_corrupt_extra_cursor_row_fails_closed(
    client: httpx.AsyncClient, engine: Engine, book: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    append(engine, book, ex_date="2026-01-30", pay_date="2026-02-03")
    sentinel = append(engine, book, ex_date="2026-01-29", pay_date="2026-02-02")
    before = database_snapshot(engine)
    original = routes._current_row

    def forged(con: Connection, owner: UUID, row: RowMapping) -> Any:
        if row["id"] == str(sentinel.event_id):
            raise ValueError("Synthetic corrupt selected event")
        return original(con, owner, row)

    monkeypatch.setattr(routes, "_current_row", forged)
    response = await client.get(PATH, params={"date_basis": "EX_DATE", "limit": "1"})
    assert response.status_code == 503
    assert response.json()["code"] == "DIVIDEND_EVENT_HISTORY_UNAVAILABLE"
    assert response.headers["cache-control"] == "no-store"
    assert "Synthetic corrupt" not in response.text
    assert database_snapshot(engine) == before


async def test_selected_pay_date_must_match_the_validated_event(
    client: httpx.AsyncClient, engine: Engine, book: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    append(engine, book, ex_date="2026-01-04", pay_date="2026-01-12")
    before = database_snapshot(engine)
    original = routes._current_row

    def forged(con: Connection, owner: UUID, row: RowMapping) -> Any:
        return original(con, owner, row).model_copy(update={"pay_date": "2026-01-13"})

    monkeypatch.setattr(routes, "_current_row", forged)
    response = await client.get(PATH, params={"date_basis": "PAY_DATE"})
    assert response.status_code == 503
    assert response.json()["code"] == "DIVIDEND_EVENT_HISTORY_UNAVAILABLE"
    assert database_snapshot(engine) == before


@pytest.mark.parametrize("has_driver", [False, True])
async def test_unsupported_timeline_connection_fails_closed(
    book: dict[str, Any], monkeypatch: pytest.MonkeyPatch, has_driver: bool
) -> None:
    driver = SimpleNamespace(driver_connection=object()) if has_driver else object()
    con = cast(Connection, SimpleNamespace(connection=driver))
    auth = cast(Auth, SimpleNamespace(owner=SimpleNamespace(id=UUID(book["owner"]["id"]))))
    request = cast(
        Request, SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(engine=None)))
    )
    monkeypatch.setattr(routes, "unit_of_work", lambda *_args: nullcontext(con))
    with pytest.raises(ApiError) as error:
        routes.timeline(request, auth, PageQuery(), "EX_DATE")
    assert error.value.status == 503 and error.value.code == "DIVIDEND_EVENT_HISTORY_UNAVAILABLE"


@pytest.mark.parametrize("rolled_back", [False, True])
async def test_same_connection_change_during_selected_event_read_fails_closed(
    client: httpx.AsyncClient,
    engine: Engine,
    book: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    rolled_back: bool,
) -> None:
    before = database_snapshot(engine)
    original = routes._current_row
    injected: list[bool] = []

    def changing(con: Connection, owner: UUID, row: RowMapping) -> Any:
        result = original(con, owner, row)
        if not injected:
            injected.append(True)
            context = pytest.raises(Rollback) if rolled_back else nullcontext()
            with context, savepoint(con):
                assert (
                    con.exec_driver_sql(
                        "UPDATE portfolios SET data_revision=data_revision+1 WHERE id=?",
                        (book["portfolio"]["id"],),
                    ).rowcount
                    == 1
                )
                if rolled_back:
                    raise Rollback
        return result

    monkeypatch.setattr(routes, "_current_row", changing)
    response = await client.get(PATH, params={"date_basis": "EX_DATE"})
    assert response.status_code == 503
    assert response.json()["code"] == "DIVIDEND_EVENT_HISTORY_UNAVAILABLE"
    assert injected == [True] and database_snapshot(engine) == before


async def test_other_connection_commit_does_not_mix_into_an_existing_page(
    client: httpx.AsyncClient, engine: Engine, book: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    original = routes._current_row
    added: list[writer.EventIntent] = []

    def concurrent(con: Connection, owner: UUID, row: RowMapping) -> Any:
        result = original(con, owner, row)
        if not added:
            added.append(append(engine, book, ex_date="2026-01-09", pay_date="2026-01-14"))
        return result

    monkeypatch.setattr(routes, "_current_row", concurrent)
    first = await client.get(PATH, params={"date_basis": "EX_DATE"})
    assert first.status_code == 200 and added
    assert str(added[0].event_id) not in {row["id"] for row in first.json()["items"]}
    second = await client.get(PATH, params={"date_basis": "EX_DATE"})
    assert second.status_code == 200
    assert str(added[0].event_id) in {row["id"] for row in second.json()["items"]}
