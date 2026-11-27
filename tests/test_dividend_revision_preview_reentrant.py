"""Hypothetical revision reads reject same-connection changes during their scope."""

from contextlib import nullcontext
from datetime import date
from types import SimpleNamespace
from typing import Any, cast
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import Connection, Engine

import spm_api.dividend_event_financial_scope as financial
import spm_api.dividend_event_service as events
import spm_api.dividend_revision_preview as preview
import spm_api.dividend_revision_preview_routes as routes
import spm_api.dividend_revision_scope as scope
from spm_api.db import savepoint, unit_of_work
from tests.helpers import database_snapshot, version_headers
from tests.test_dividend_projection_writer import prepare
from tests.test_dividend_reconciliation_direct import direct_receipt
from tests.test_dividend_revision_preview import proposal
from tests.test_dividend_revision_preview_api import body, path
from tests.test_transfers import graph as graph

pytestmark = pytest.mark.anyio


class Rollback(Exception):
    """Undo only an injected synthetic write."""


def change(con: Connection, graph: dict[str, Any], *, rolled_back: bool = False) -> None:
    context = pytest.raises(Rollback) if rolled_back else nullcontext()
    with context, savepoint(con):
        assert (
            con.exec_driver_sql(
                "UPDATE portfolios SET data_revision=data_revision+1 WHERE id=?",
                (graph["portfolio"]["id"],),
            ).rowcount
            == 1
        )
        if rolled_back:
            raise Rollback


def scope_read(con: Connection, book: dict[str, Any], event_id: Any = None) -> Any:
    return scope.read(
        con,
        book["owner"],
        event_id or book["event"].event_id,
        ex_date=date(2026, 1, 8),
        as_of=date(2026, 1, 8),
        rule="ORDINARY_PRE_EX_DATE",
    )


@pytest.mark.parametrize("rolled_back", [False, True])
async def test_scope_rejects_a_late_change_after_retained_history_was_read(
    client: httpx.AsyncClient,
    engine: Engine,
    graph: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    rolled_back: bool,
) -> None:
    book = await prepare(client, engine, graph)
    direct_receipt(engine, book, received_micro=6_000_000)
    before = database_snapshot(engine)
    original = financial.history
    injected: list[bool] = []

    def changing_history(con: Connection, *args: Any, **kwargs: Any) -> Any:
        result = original(con, *args, **kwargs)
        injected.append(True)
        change(con, graph, rolled_back=rolled_back)
        return result

    monkeypatch.setattr(financial, "history", changing_history)
    with (
        unit_of_work(engine, write=True) as con,
        pytest.raises(scope.RevisionScopeError, match="^DIVIDEND_REVISION_SCOPE_UNAVAILABLE$"),
        savepoint(con),
    ):
        scope_read(con, book)
    assert injected == [True]
    assert database_snapshot(engine) == before


@pytest.mark.parametrize("rolled_back", [False, True])
async def test_preview_rejects_a_change_after_its_recorded_scope_was_checked(
    client: httpx.AsyncClient,
    engine: Engine,
    graph: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    rolled_back: bool,
) -> None:
    book = await prepare(client, engine, graph)
    before = database_snapshot(engine)
    original = preview._account
    injected: list[bool] = []
    with (
        unit_of_work(engine, write=True) as con,
        pytest.raises(
            preview.RevisionPreviewError, match="^DIVIDEND_REVISION_PREVIEW_UNAVAILABLE$"
        ),
        savepoint(con),
    ):

        def changing_account(*args: Any, **kwargs: Any) -> Any:
            result = original(*args, **kwargs)
            if not injected:
                injected.append(True)
                change(con, graph, rolled_back=rolled_back)
            return result

        monkeypatch.setattr(preview, "_account", changing_account)
        preview.read(con, book["owner"], book["event"].event_id, proposal(graph))
    assert injected == [True]
    assert database_snapshot(engine) == before


@pytest.mark.parametrize("layer", ["scope", "preview"])
async def test_same_connection_change_cannot_be_reported_as_clean_absence(
    client: httpx.AsyncClient,
    engine: Engine,
    graph: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    layer: str,
) -> None:
    book = await prepare(client, engine, graph)
    before = database_snapshot(engine)
    original = events.get
    injected: list[bool] = []

    def changing_missing(con: Connection, *args: Any, **kwargs: Any) -> Any:
        result = original(con, *args, **kwargs)
        assert result is None
        injected.append(True)
        change(con, graph)
        return result

    monkeypatch.setattr(events, "get", changing_missing)
    error = scope.RevisionScopeError if layer == "scope" else preview.RevisionPreviewError
    code = (
        "DIVIDEND_REVISION_SCOPE_UNAVAILABLE"
        if layer == "scope"
        else "DIVIDEND_REVISION_PREVIEW_UNAVAILABLE"
    )
    with (
        unit_of_work(engine, write=True) as con,
        pytest.raises(error, match=f"^{code}$"),
        savepoint(con),
    ):
        if layer == "scope":
            scope_read(con, book, uuid4())
        else:
            preview.read(con, book["owner"], uuid4(), proposal(graph))
    assert injected == [True]
    assert database_snapshot(engine) == before


@pytest.mark.parametrize("layer", ["scope", "preview"])
@pytest.mark.parametrize("has_driver", [False, True])
async def test_unsupported_connections_fail_closed(
    graph: dict[str, Any], layer: str, has_driver: bool
) -> None:
    driver = SimpleNamespace(driver_connection=object()) if has_driver else object()
    con = cast(Connection, SimpleNamespace(in_transaction=lambda: True, connection=driver))
    owner, event_id = uuid4(), uuid4()
    if layer == "scope":
        with pytest.raises(scope.RevisionScopeError, match="^DIVIDEND_REVISION_SCOPE_UNAVAILABLE$"):
            scope.read(
                con,
                owner,
                event_id,
                ex_date=date(2026, 1, 8),
                as_of=date(2026, 1, 8),
                rule="ORDINARY_PRE_EX_DATE",
            )
    else:
        with pytest.raises(
            preview.RevisionPreviewError, match="^DIVIDEND_REVISION_PREVIEW_UNAVAILABLE$"
        ):
            preview.read(con, owner, event_id, proposal(graph))


async def test_earlier_transaction_write_does_not_invalidate_a_new_read(
    client: httpx.AsyncClient, engine: Engine, graph: dict[str, Any]
) -> None:
    book = await prepare(client, engine, graph)
    before = database_snapshot(engine)
    with pytest.raises(Rollback), unit_of_work(engine, write=True) as con:
        change(con, graph)
        assert scope_read(con, book) is not None
        assert preview.read(con, book["owner"], book["event"].event_id, proposal(graph)) is not None
        raise Rollback
    assert database_snapshot(engine) == before


async def test_preview_api_rejects_changed_scope_instead_of_a_clean_404(
    client: httpx.AsyncClient,
    engine: Engine,
    graph: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    book = await prepare(client, engine, graph)
    before = database_snapshot(engine)
    original = events.get
    injected: list[bool] = []

    def changing_missing(con: Connection, *args: Any, **kwargs: Any) -> Any:
        result = original(con, *args, **kwargs)
        assert result is None
        injected.append(True)
        change(con, graph)
        return result

    monkeypatch.setattr(events, "get", changing_missing)
    response = await client.post(
        f"/api/v1/dividends/events/{uuid4()}/revision-preview",
        json=body(book, graph),
        headers=version_headers(client, 1),
    )
    assert response.status_code == 503
    assert response.json()["code"] == "DIVIDEND_REVISION_PREVIEW_UNAVAILABLE"
    assert response.headers["cache-control"] == "no-store"
    assert injected == [True]
    assert database_snapshot(engine) == before


@pytest.mark.parametrize("point", ["accounts", "fingerprint"])
@pytest.mark.parametrize("rolled_back", [False, True])
async def test_preview_api_rolls_back_a_late_same_connection_change(
    client: httpx.AsyncClient,
    engine: Engine,
    graph: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    point: str,
    rolled_back: bool,
) -> None:
    book = await prepare(client, engine, graph)
    before = database_snapshot(engine)
    original_owned = routes._owned_accounts
    connection: list[Connection] = []
    injected: list[bool] = []

    def remember(con: Connection, *args: Any, **kwargs: Any) -> Any:
        connection.append(con)
        return original_owned(con, *args, **kwargs)

    monkeypatch.setattr(routes, "_owned_accounts", remember)
    original = getattr(routes, "_accounts" if point == "accounts" else "sensitive_fingerprint")

    def late_change(*args: Any, **kwargs: Any) -> Any:
        result = original(*args, **kwargs)
        injected.append(True)
        change(connection[0], graph, rolled_back=rolled_back)
        return result

    monkeypatch.setattr(
        routes, "_accounts" if point == "accounts" else "sensitive_fingerprint", late_change
    )
    response = await client.post(
        path(book), json=body(book, graph), headers=version_headers(client, 1)
    )
    assert response.status_code == 503
    assert response.json()["code"] == "DIVIDEND_REVISION_PREVIEW_UNAVAILABLE"
    assert response.headers["cache-control"] == "no-store"
    assert injected == [True]
    assert database_snapshot(engine) == before
