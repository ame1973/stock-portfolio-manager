"""Recorded holdings read real ledger snapshots without inventing completeness."""

from datetime import UTC, datetime
from decimal import Decimal, localcontext
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import Engine

from spm_api.db import unit_of_work
from spm_api.errors import ApiError
from spm_api.finance import Position
from spm_api.holdings_service import get_holdings
from tests.helpers import create, database_snapshot, version_headers
from tests.test_dividend_eligibility_service import corrupt
from tests.test_transfers import graph as graph
from tests.test_transfers import stock_body, trade_body

pytestmark = pytest.mark.anyio


def path(graph: dict[str, Any]) -> str:
    return (
        f"/api/v1/portfolios/{graph['portfolio']['id']}"
        f"/securities/{graph['security']['id']}/holdings"
    )


def indexed(response: httpx.Response) -> dict[str, dict[str, Any]]:
    assert response.status_code == 200, response.text
    return {item["account_id"]: item for item in response.json()["items"]}


async def test_replays_account_costs_sale_transfer_split_and_future_draft(
    client: httpx.AsyncClient, engine: Engine, graph: dict[str, Any]
) -> None:
    await create(client, "trades", trade_body(graph, trade_date="2026-01-01"))
    await create(
        client,
        "trades",
        trade_body(graph, side="SELL", trade_date="2026-01-02", quantity="4", price="120", fee="2"),
    )
    await create(
        client,
        "trades",
        trade_body(
            graph,
            account_id=graph["target"]["id"],
            trade_date="2026-01-02",
            quantity="5",
            price="50",
            fee="0",
        ),
    )
    await create(
        client, "security-transfers", stock_body(graph, transfer_date="2026-01-03", quantity="2")
    )
    await create(
        client,
        "corporate-actions",
        {
            "security_id": graph["security"]["id"],
            "action_type": "SPLIT",
            "effective_date": "2026-01-04",
            "ratio_numerator": "3",
            "ratio_denominator": "2",
            "status": "CONFIRMED",
            "reason": "Synthetic confirmed action terms",
        },
    )
    draft = await create(
        client,
        "trades",
        trade_body(graph, trade_date="2050-01-01", quantity="99", fx_rate_hkd=None),
    )
    assert draft["status"] == "DRAFT_SCHEDULED"

    before = database_snapshot(engine)
    response = await client.get(path(graph), params={"as_of": "2026-01-05"})
    rows = indexed(response)
    page = response.json()
    assert response.headers["cache-control"] == "no-store"
    assert page["scope"] == "CURRENT_CORRECTED_RECORDED_LEDGER"
    assert page["history_completeness"] == "UNVERIFIED" and page["quality"] == "RECORDED"
    assert page["exchange_code"] == "NASDAQ" and page["quote_currency"] == "USD"
    source, target = rows[graph["source"]["id"]], rows[graph["target"]["id"]]
    assert source["quantity"] == "6.00000000"
    assert Decimal(source["cost_hkd"]) == Decimal("3123.12")
    assert Decimal(source["average_cost_hkd"]) == Decimal("520.52")
    assert Decimal(source["realized_hkd"]) == Decimal("605.28")
    assert target["quantity"] == "10.50000000"
    assert Decimal(target["cost_hkd"]) == Decimal("3511.56")
    with localcontext(prec=64):
        assert Decimal(target["average_cost_hkd"]) == Decimal("3511.56") / Decimal("10.5")
    assert Decimal(target["realized_hkd"]) == 0
    assert database_snapshot(engine) == before

    historical = indexed(await client.get(path(graph), params={"as_of": "2026-01-01"}))
    assert set(historical) == {graph["source"]["id"]}
    assert historical[graph["source"]["id"]]["quantity"] == "10.00000000"
    assert Decimal(historical[graph["source"]["id"]]["cost_hkd"]) == Decimal("7807.8")
    with patch("spm_api.holdings_service.now", return_value=datetime(2051, 1, 1, 12, tzinfo=UTC)):
        still_draft = indexed(await client.get(path(graph)))
    assert still_draft[graph["source"]["id"]]["quantity"] == "6.00000000"


async def test_current_corrected_history_restates_backdated_cost_and_retains_flat_realized(
    client: httpx.AsyncClient, graph: dict[str, Any]
) -> None:
    body = trade_body(graph, quantity="4", price="10", fee="0", trade_date="2026-01-01")
    buy = await create(client, "trades", body)
    await create(
        client,
        "trades",
        trade_body(graph, side="SELL", quantity="4", price="20", fee="0", trade_date="2026-01-02"),
    )
    result = await client.patch(
        f"/api/v1/trades/{buy['id']}",
        headers=version_headers(client, 1),
        json={**body, "price": "12", "reason": "Synthetic broker correction"},
    )
    assert result.status_code == 200, result.text
    historical = indexed(await client.get(path(graph), params={"as_of": "2026-01-01"}))
    assert Decimal(historical[graph["source"]["id"]]["cost_hkd"]) == Decimal("374.4")
    flat = indexed(await client.get(path(graph), params={"as_of": "2026-01-03"}))[
        graph["source"]["id"]
    ]
    assert flat["quantity"] == "0.00000000" and Decimal(flat["cost_hkd"]) == 0
    assert flat["average_cost_hkd"] is None and Decimal(flat["realized_hkd"]) == Decimal("249.6")


async def test_unallocated_action_blocks_all_positions_but_not_earlier_date(
    client: httpx.AsyncClient, graph: dict[str, Any]
) -> None:
    await create(client, "trades", trade_body(graph, trade_date="2026-01-01"))
    await create(client, "security-transfers", stock_body(graph, transfer_date="2026-01-02"))
    await create(
        client,
        "corporate-actions",
        {
            "security_id": graph["security"]["id"],
            "action_type": "MERGER",
            "effective_date": "2026-01-03",
            "status": "NEEDS_REVIEW",
            "reason": "Synthetic unallocated merger terms",
        },
    )
    earlier = await client.get(path(graph), params={"as_of": "2026-01-02"})
    assert earlier.json()["quality"] == "RECORDED"
    blocked = await client.get(path(graph), params={"as_of": "2026-01-03"})
    assert (
        blocked.json()["quality"] == "NEEDS_REVIEW"
        and blocked.json()["reason"] == "UNALLOCATED_ACTION"
    )
    assert len(blocked.json()["items"]) == 2
    for item in blocked.json()["items"]:
        assert item["quality"] == "NEEDS_REVIEW"
        assert all(
            item[key] is None
            for key in ("quantity", "cost_hkd", "average_cost_hkd", "realized_hkd")
        )


async def test_revision_pinned_pagination_rejects_changed_or_incomplete_scope(
    client: httpx.AsyncClient, graph: dict[str, Any]
) -> None:
    await create(client, "trades", trade_body(graph))
    await create(client, "security-transfers", stock_body(graph))
    first = await client.get(path(graph), params={"limit": 1, "as_of": "2026-01-04"})
    page = first.json()
    assert first.status_code == 200 and len(page["items"]) == 1 and page["next_after_account_id"]
    next_params = {
        "limit": 1,
        "as_of": page["as_of"],
        "after_account_id": page["next_after_account_id"],
        "expected_data_revision": page["data_revision"],
    }
    next_headers = {"X-Holdings-Snapshot": page["snapshot_token"]}
    second = await client.get(path(graph), params=next_params, headers=next_headers)
    assert second.status_code == 200 and len(second.json()["items"]) == 1
    assert second.json()["next_after_account_id"] is None
    assert first.json()["items"][0]["account_id"] != second.json()["items"][0]["account_id"]
    with patch("spm_api.holdings_service.recorded_ledger_scope", side_effect=ValueError):
        evidence_changed = await client.get(path(graph), params=next_params, headers=next_headers)
    assert (
        evidence_changed.status_code == 409
        and evidence_changed.json()["code"] == "HOLDINGS_CHANGED"
    )
    missing = await client.get(
        path(graph), params={"after_account_id": page["next_after_account_id"]}
    )
    assert missing.status_code == 422 and missing.json()["code"] == "HOLDINGS_PAGE_SCOPE_REQUIRED"
    invalid_cursor = await client.get(
        path(graph), params={**next_params, "after_account_id": str(uuid4())}, headers=next_headers
    )
    assert invalid_cursor.status_code == 422 and invalid_cursor.json()["code"] == "INVALID_CURSOR"
    bad_snapshot = await client.get(
        path(graph), params=next_params, headers={"X-Holdings-Snapshot": "0" * 64}
    )
    assert bad_snapshot.status_code == 409 and bad_snapshot.json()["code"] == "HOLDINGS_CHANGED"
    for bad_limit in (0, 101):
        assert (await client.get(path(graph), params={"limit": bad_limit})).status_code == 422
    await create(client, "trades", trade_body(graph, trade_date="2026-01-04", quantity="1"))
    changed = await client.get(path(graph), params=next_params, headers=next_headers)
    assert changed.status_code == 409 and changed.json()["code"] == "HOLDINGS_CHANGED"


async def test_owner_isolation_dates_and_market_local_cutoffs(
    client: httpx.AsyncClient, engine: Engine, graph: dict[str, Any]
) -> None:
    await create(client, "trades", trade_body(graph))
    other_owner, other_portfolio = str(uuid4()), str(uuid4())
    with unit_of_work(engine, write=True) as con:
        con.exec_driver_sql(
            "INSERT INTO owners(id,password_hash,password_changed_at,created_at) "
            "VALUES (?,'synthetic-internal-only','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')",
            (other_owner,),
        )
        con.exec_driver_sql(
            "INSERT INTO portfolios(id,owner_id,name,created_at) "
            "VALUES (?, ?, 'Other owner portfolio', '2026-01-01T00:00:00Z')",
            (other_portfolio, other_owner),
        )
    foreign = await client.get(path({**graph, "portfolio": {"id": other_portfolio}}))
    assert foreign.status_code == 404 and foreign.json()["code"] == "NOT_FOUND"
    with unit_of_work(engine) as con:
        with pytest.raises(ApiError) as error:
            get_holdings(
                con,
                UUID(other_owner),
                UUID(graph["portfolio"]["id"]),
                UUID(graph["security"]["id"]),
                as_of=None,
                limit=100,
                after_account_id=None,
                expected_data_revision=None,
                expected_snapshot_token=None,
                fingerprint=lambda _: "0" * 64,
            )
        assert error.value.status == 404
    with patch("spm_api.holdings_service.now", return_value=datetime(2026, 1, 3, 1, tzinfo=UTC)):
        current = await client.get(path(graph))
        assert current.json()["as_of"] == "2026-01-02"
        future = await client.get(path(graph), params={"as_of": "2026-01-03"})
        assert future.status_code == 422 and future.json()["code"] == "FUTURE_HOLDINGS_DATE"
    for value in ("20260101", "2026-02-30", "2999-01-01"):
        invalid = await client.get(path(graph), params={"as_of": value})
        assert invalid.status_code == 422
    for value in ("-1", "01", "9223372036854775808"):
        invalid = await client.get(path(graph), params={"expected_data_revision": value})
        assert invalid.status_code == 422
    client.cookies.clear()
    unauthorized = await client.get(path(graph))
    assert unauthorized.status_code == 401


async def test_missing_retired_trade_origin_fails_closed_inside_isolated_transaction(
    client: httpx.AsyncClient, engine: Engine, graph: dict[str, Any]
) -> None:
    body = trade_body(graph)
    buy = await create(client, "trades", body)
    revision = await client.patch(
        f"/api/v1/trades/{buy['id']}",
        headers=version_headers(client, 1),
        json={**body, "price": "101", "reason": "Synthetic broker correction"},
    )
    assert revision.status_code == 200, revision.text
    with corrupt(engine, "trade_audit_origins") as con:
        con.exec_driver_sql("DELETE FROM trade_audit_origins WHERE trade_id=?", (buy["id"],))
        result = get_holdings(
            con,
            UUID(graph["owner"]["id"]),
            UUID(graph["portfolio"]["id"]),
            UUID(graph["security"]["id"]),
            as_of="2026-01-04",
            limit=100,
            after_account_id=None,
            expected_data_revision=None,
            expected_snapshot_token=None,
            fingerprint=lambda _: "0" * 64,
        )
        assert result.quality == "NEEDS_REVIEW" and result.reason == "UNVERIFIED_TRADE_HISTORY"
        assert result.items[0].quantity is None and result.items[0].cost_hkd is None


async def test_hk_security_uses_own_market_day_and_identity_fx(
    client: httpx.AsyncClient, graph: dict[str, Any]
) -> None:
    hk = await create(
        client,
        "securities",
        {
            "exchange_code": "HKG",
            "display_ticker": "0005",
            "name": "Synthetic HK security",
            "quote_currency": "HKD",
            "identifier_effective_from": "2020-01-01",
        },
    )
    await create(
        client,
        "trades",
        trade_body(
            graph,
            security_id=hk["id"],
            currency="HKD",
            fx_rate_hkd=None,
            quantity="3",
            price="20",
            fee="1",
            trade_date="2026-01-01",
        ),
    )
    hk_graph = {**graph, "security": hk}
    with patch("spm_api.holdings_service.now", return_value=datetime(2026, 1, 3, 1, tzinfo=UTC)):
        result = await client.get(path(hk_graph))
    assert result.status_code == 200 and result.json()["as_of"] == "2026-01-03"
    assert result.json()["exchange_code"] == "HKG" and result.json()["quote_currency"] == "HKD"
    holding = result.json()["items"][0]
    assert holding["quantity"] == "3.00000000" and Decimal(holding["cost_hkd"]) == 61
    empty = await client.get(path(hk_graph), params={"as_of": "2020-01-01"})
    assert empty.json()["items"] == [] and empty.json()["history_completeness"] == "UNVERIFIED"


async def test_fractional_reverse_split_never_publishes_a_partial_result(
    client: httpx.AsyncClient, graph: dict[str, Any]
) -> None:
    await create(client, "trades", trade_body(graph, quantity="1", trade_date="2026-01-01"))
    await create(
        client,
        "corporate-actions",
        {
            "security_id": graph["security"]["id"],
            "action_type": "REVERSE_SPLIT",
            "effective_date": "2050-01-02",
            "ratio_numerator": "1",
            "ratio_denominator": "3",
            "status": "CONFIRMED",
            "reason": "Synthetic future reverse split",
        },
    )
    with patch("spm_api.holdings_service.now", return_value=datetime(2050, 1, 3, 12, tzinfo=UTC)):
        blocked = await client.get(path(graph))
    assert blocked.status_code == 200
    assert blocked.json()["quality"] == "NEEDS_REVIEW"
    assert blocked.json()["reason"] == "ACTION_REQUIRES_REVIEW"
    assert blocked.json()["items"][0]["quantity"] is None
    assert blocked.json()["items"][0]["realized_hkd"] is None


async def test_invalid_fact_history_is_not_reported_as_zero_or_leaked_across_security(
    client: httpx.AsyncClient, engine: Engine, graph: dict[str, Any]
) -> None:
    original = await create(client, "trades", trade_body(graph, trade_date="2026-01-01"))
    other = await create(
        client,
        "securities",
        {
            "exchange_code": "NASDAQ",
            "display_ticker": "OTH",
            "name": "Other synthetic security",
            "quote_currency": "USD",
            "identifier_effective_from": "2020-01-01",
        },
    )
    await create(
        client, "trades", trade_body(graph, security_id=other["id"], trade_date="2026-01-01")
    )
    args: dict[str, Any] = dict(
        owner_id=UUID(graph["owner"]["id"]),
        portfolio_id=UUID(graph["portfolio"]["id"]),
        as_of="2026-01-02",
        limit=100,
        after_account_id=None,
        expected_data_revision=None,
        expected_snapshot_token=None,
        fingerprint=lambda _: "0" * 64,
    )
    with corrupt(engine, "trades") as con:
        con.exec_driver_sql("PRAGMA ignore_check_constraints=ON")
        try:
            con.exec_driver_sql(
                "UPDATE trades SET booked_hkd_micro=NULL WHERE id=?", (original["id"],)
            )
        finally:
            con.exec_driver_sql("PRAGMA ignore_check_constraints=OFF")
        invalid = get_holdings(con, security_id=UUID(graph["security"]["id"]), **args)
        assert invalid.quality == "NEEDS_REVIEW" and invalid.items[0].quantity is None
        unrelated = get_holdings(con, security_id=UUID(other["id"]), **args)
        assert unrelated.quality == "RECORDED" and unrelated.items[0].quantity == "10.00000000"


async def test_empty_page_with_missing_retired_evidence_is_still_needs_review(
    client: httpx.AsyncClient, engine: Engine, graph: dict[str, Any]
) -> None:
    buy = await create(client, "trades", trade_body(graph))
    voided = await client.request(
        "DELETE",
        f"/api/v1/trades/{buy['id']}",
        headers=version_headers(client, 1),
        json={"reason": "Synthetic erroneous trade void"},
    )
    assert voided.status_code == 200
    with corrupt(engine, "trade_audit_origins") as con:
        con.exec_driver_sql("DELETE FROM trade_audit_origins WHERE trade_id=?", (buy["id"],))
        result = get_holdings(
            con,
            UUID(graph["owner"]["id"]),
            UUID(graph["portfolio"]["id"]),
            UUID(graph["security"]["id"]),
            as_of="2026-01-04",
            limit=100,
            after_account_id=None,
            expected_data_revision=None,
            expected_snapshot_token=None,
            fingerprint=lambda _: "0" * 64,
        )
        assert result.items == []
        assert result.quality == "NEEDS_REVIEW" and result.reason == "UNVERIFIED_TRADE_HISTORY"


async def test_pending_fx_blocks_recorded_values_when_legacy_lineage_is_validated(
    client: httpx.AsyncClient, engine: Engine, graph: dict[str, Any]
) -> None:
    # Substitute the independently tested lineage validator to isolate the legacy status guard.
    from spm_api.dividend_eligibility_service import recorded_ledger_scope

    trade = await create(client, "trades", trade_body(graph))
    owner = graph["owner"]["id"]
    portfolio = graph["portfolio"]["id"]
    security = graph["security"]["id"]
    with unit_of_work(engine) as con:
        scope = recorded_ledger_scope(con, owner, portfolio, security)
    with corrupt(engine, "trades") as con:
        con.exec_driver_sql(
            "UPDATE trades SET status='PENDING_FX',fx_rate_hkd_e12=NULL,booked_hkd_micro=NULL "
            "WHERE id=?",
            (trade["id"],),
        )
        with patch("spm_api.holdings_service.recorded_ledger_scope", return_value=scope):
            result = get_holdings(
                con,
                UUID(owner),
                UUID(portfolio),
                UUID(security),
                as_of="2026-01-04",
                limit=100,
                after_account_id=None,
                expected_data_revision=None,
                expected_snapshot_token=None,
                fingerprint=lambda _: "0" * 64,
            )
        assert result.quality == "NEEDS_REVIEW" and result.reason == "PENDING_TRADE_FX"
        assert result.items[0].quantity is None and result.items[0].realized_hkd is None


async def test_missing_replay_account_never_publishes_other_accounts_as_complete(
    client: httpx.AsyncClient, graph: dict[str, Any]
) -> None:
    await create(client, "trades", trade_body(graph))
    await create(client, "security-transfers", stock_body(graph))
    partial = {(graph["source"]["id"], graph["security"]["id"]): Position(Decimal("1"))}
    with patch("spm_api.holdings_service._replayed", return_value=(partial, None)):
        response = await client.get(path(graph), params={"as_of": "2026-01-04"})
    assert response.status_code == 200 and response.json()["quality"] == "NEEDS_REVIEW"
    assert response.json()["reason"] == "RECORDED_HISTORY_UNAVAILABLE"
    assert len(response.json()["items"]) == 2
    assert all(
        item["quantity"] is None and item["cost_hkd"] is None for item in response.json()["items"]
    )
