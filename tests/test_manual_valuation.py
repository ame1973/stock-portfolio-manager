"""Ephemeral manual quotes value recorded shares without writing financial facts."""

from typing import Any
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import Engine

from tests.helpers import create, database_snapshot, write_headers
from tests.test_transfers import graph as graph
from tests.test_transfers import trade_body

pytestmark = pytest.mark.anyio


def holdings_path(graph: dict[str, Any]) -> str:
    return (
        f"/api/v1/portfolios/{graph['portfolio']['id']}"
        f"/securities/{graph['security']['id']}/holdings"
    )


def preview_path(graph: dict[str, Any]) -> str:
    return (
        f"/api/v1/portfolios/{graph['portfolio']['id']}"
        f"/securities/{graph['security']['id']}/valuation-preview"
    )


async def recorded(
    client: httpx.AsyncClient, graph: dict[str, Any], day: str = "2026-01-05"
) -> dict[str, Any]:
    response = await client.get(holdings_path(graph), params={"as_of": day, "limit": 25})
    assert response.status_code == 200, response.text
    return dict(response.json())


def inputs(page: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {
        "as_of": page["as_of"],
        "quote_currency": page["quote_currency"],
        "holdings_revision": page["data_revision"],
        "holdings_snapshot_token": page["snapshot_token"],
        "after_account_id": None,
        "limit": 25,
        "quote": {"price": "120", "as_of": page["as_of"], "source": "Synthetic quote evidence"},
        "fx": {"rate": "7.9", "as_of": page["as_of"], "source": "Synthetic FX evidence"}
        if page["quote_currency"] == "USD"
        else None,
        **changes,
    }


async def post(
    client: httpx.AsyncClient,
    graph: dict[str, Any],
    body: dict[str, Any],
    *,
    key: str | None = None,
) -> httpx.Response:
    return await client.post(preview_path(graph), json=body, headers=write_headers(client, key=key))


async def test_usd_manual_quote_values_each_account_without_rebooking_or_writes(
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
            quantity="3",
            price="40",
            fee="0",
        ),
    )
    page = await recorded(client, graph)
    before = database_snapshot(engine)
    key = str(uuid4())
    response = await post(client, graph, inputs(page), key=key)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    result = response.json()
    assert result["scope"] == "EPHEMERAL_MANUAL_VALUATION_ONLY"
    assert result["input_origin"] == "MANUAL" and result["source_verification"] == "NOT_ESTABLISHED"
    assert (
        result["history_completeness"] == "UNVERIFIED" and result["aggregation"] == "NOT_PROVIDED"
    )
    assert result["quote_quality"] == result["fx_quality"] == "ON_DATE"
    assert result["quote"]["price"] == "120.00000000" and result["fx"]["rate"] == "7.900000000000"
    assert result["calculated_at"].endswith("Z")
    rows = {item["account_id"]: item for item in result["items"]}
    assert rows[graph["source"]["id"]]["market_value_hkd"] == "5688.000000"
    assert rows[graph["source"]["id"]]["unrealized_hkd"] == "1003.320000"
    assert rows[graph["target"]["id"]]["market_value_hkd"] == "2844.000000"
    assert rows[graph["target"]["id"]]["unrealized_hkd"] == "1908.000000"
    assert all(row["quality"] == "MANUAL_ON_DATE" for row in rows.values())
    repeated = await post(client, graph, inputs(page), key=key)
    assert repeated.status_code == 200
    assert {k: v for k, v in repeated.json().items() if k != "calculated_at"} == {
        k: v for k, v in result.items() if k != "calculated_at"
    }
    repriced = await post(
        client,
        graph,
        inputs(
            page,
            quote={"price": "121", "as_of": page["as_of"], "source": "Synthetic revised quote"},
        ),
        key=key,
    )
    assert repriced.status_code == 200
    revised_rows = {item["account_id"]: item for item in repriced.json()["items"]}
    assert revised_rows[graph["source"]["id"]]["market_value_hkd"] == "5735.400000"
    assert revised_rows[graph["source"]["id"]]["unrealized_hkd"] == "1050.720000"
    assert revised_rows[graph["target"]["id"]]["market_value_hkd"] == "2867.700000"
    assert revised_rows[graph["target"]["id"]]["unrealized_hkd"] == "1931.700000"
    assert database_snapshot(engine) == before
    assert await recorded(client, graph) == page


async def test_hkd_uses_identity_and_missing_inputs_never_become_zero(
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
            quantity="10",
            price="10",
            fee="0",
        ),
    )
    local = {**graph, "security": hk}
    page = await recorded(client, local)
    response = await post(
        client,
        local,
        inputs(
            page,
            quote={"price": "12", "as_of": page["as_of"], "source": "Synthetic exchange quote"},
        ),
    )
    assert response.status_code == 200 and response.json()["fx_quality"] == "IDENTITY"
    assert response.json()["items"][0]["market_value_hkd"] == "120.000000"
    assert response.json()["items"][0]["unrealized_hkd"] == "20.000000"
    missing = await post(client, local, inputs(page, quote=None))
    assert (
        missing.json()["quote_quality"] == "MISSING" and missing.json()["fx_quality"] == "IDENTITY"
    )
    assert missing.json()["items"][0]["quality"] == "MISSING_QUOTE"
    assert missing.json()["items"][0]["market_value_hkd"] is None
    assert missing.json()["items"][0]["unrealized_hkd"] is None


async def test_missing_fx_and_stale_inputs_are_explicit_not_inferred(
    client: httpx.AsyncClient, graph: dict[str, Any]
) -> None:
    await create(client, "trades", trade_body(graph))
    page = await recorded(client, graph)
    no_fx = await post(client, graph, inputs(page, fx=None))
    assert no_fx.status_code == 200 and no_fx.json()["fx_quality"] == "MISSING"
    assert no_fx.json()["items"][0]["quality"] == "MISSING_FX"
    assert no_fx.json()["items"][0]["market_value_hkd"] is None
    neither = await post(client, graph, inputs(page, quote=None, fx=None))
    assert neither.json()["quote_quality"] == neither.json()["fx_quality"] == "MISSING"
    assert neither.json()["items"][0]["quality"] == "MISSING_QUOTE"
    stale = await post(
        client,
        graph,
        inputs(
            page,
            quote={"price": "120", "as_of": "2026-01-04", "source": "Synthetic prior quote"},
            fx={"rate": "7.9", "as_of": "2026-01-03", "source": "Synthetic prior FX"},
        ),
    )
    assert stale.json()["quote_quality"] == stale.json()["fx_quality"] == "STALE"
    assert stale.json()["items"][0]["quality"] == "STALE"
    assert stale.json()["items"][0]["market_value_hkd"] == "9480.000000"


async def test_missing_quote_for_closed_position_is_not_silently_zero(
    client: httpx.AsyncClient, graph: dict[str, Any]
) -> None:
    await create(client, "trades", trade_body(graph))
    await create(client, "trades", trade_body(graph, side="SELL", trade_date="2026-01-03"))
    page = await recorded(client, graph)
    assert page["items"][0]["quantity"] == "0.00000000"
    result = (await post(client, graph, inputs(page, quote=None, fx=None))).json()
    assert result["items"][0]["quality"] == "MISSING_QUOTE"
    assert result["items"][0]["market_value_hkd"] is None
    assert result["items"][0]["unrealized_hkd"] is None


async def test_unsupported_action_withholds_all_manual_valuation(
    client: httpx.AsyncClient, graph: dict[str, Any]
) -> None:
    await create(client, "trades", trade_body(graph))
    await create(
        client,
        "corporate-actions",
        {
            "security_id": graph["security"]["id"],
            "action_type": "MERGER",
            "effective_date": "2026-01-03",
            "status": "NEEDS_REVIEW",
            "reason": "Synthetic unallocated merger",
        },
    )
    page = await recorded(client, graph)
    assert page["quality"] == "NEEDS_REVIEW"
    result = (await post(client, graph, inputs(page))).json()
    assert result["holdings_quality"] == "NEEDS_REVIEW"
    assert result["items"][0]["quality"] == "NEEDS_REVIEW"
    assert result["items"][0]["market_value_hkd"] is None
    assert result["items"][0]["unrealized_hkd"] is None


@pytest.mark.parametrize("quote", ["0", "-1", "1e3", "1.000000001", "92233720368.54775808", 1.5])
async def test_invalid_quote_input_is_rejected_without_writes(
    client: httpx.AsyncClient, engine: Engine, graph: dict[str, Any], quote: Any
) -> None:
    await create(client, "trades", trade_body(graph))
    page = await recorded(client, graph)
    before = database_snapshot(engine)
    response = await post(
        client,
        graph,
        inputs(page, quote={"price": quote, "as_of": page["as_of"], "source": "Synthetic quote"}),
    )
    assert response.status_code == 422
    assert database_snapshot(engine) == before


@pytest.mark.parametrize("fx", ["0", "-1", "1e2", "1.0000000000001", "9223372.036854775808", 7.9])
async def test_invalid_fx_input_is_rejected_without_writes(
    client: httpx.AsyncClient, engine: Engine, graph: dict[str, Any], fx: Any
) -> None:
    await create(client, "trades", trade_body(graph))
    page = await recorded(client, graph)
    before = database_snapshot(engine)
    response = await post(
        client,
        graph,
        inputs(page, fx={"rate": fx, "as_of": page["as_of"], "source": "Synthetic FX"}),
    )
    assert response.status_code == 422
    assert database_snapshot(engine) == before


@pytest.mark.parametrize(
    "change",
    [
        {"quote": {"price": "1", "as_of": "2026-01-06", "source": "Synthetic future quote"}},
        {"fx": {"rate": "1", "as_of": "2026-01-06", "source": "Synthetic future FX"}},
        {"quote": {"price": "1", "as_of": "2026-01-05", "source": " "}},
        {"quote": {"price": "1", "as_of": "2026-01-05", "source": "Synthetic\nsource"}},
        {"quote_currency": "HKD", "fx": None},
        {"quote_currency": "HKD"},
    ],
)
async def test_future_dates_bad_sources_and_wrong_currency_are_rejected(
    client: httpx.AsyncClient, engine: Engine, graph: dict[str, Any], change: dict[str, Any]
) -> None:
    await create(client, "trades", trade_body(graph))
    page = await recorded(client, graph)
    before = database_snapshot(engine)
    assert (await post(client, graph, inputs(page, **change))).status_code == 422
    assert database_snapshot(engine) == before


async def test_changed_holdings_and_authentication_fail_without_a_partial_preview(
    client: httpx.AsyncClient, engine: Engine, graph: dict[str, Any]
) -> None:
    await create(client, "trades", trade_body(graph))
    page = await recorded(client, graph)
    body = inputs(page)
    bad_csrf = {**write_headers(client), "X-CSRF-Token": "x" * 32}
    assert (await client.post(preview_path(graph), json=body, headers=bad_csrf)).status_code == 403
    bad_origin = {**write_headers(client), "Origin": "http://other.test"}
    assert (
        await client.post(preview_path(graph), json=body, headers=bad_origin)
    ).status_code == 403
    await create(client, "trades", trade_body(graph, trade_date="2026-01-03", quantity="1"))
    before = database_snapshot(engine)
    stale = await post(client, graph, body)
    assert stale.status_code == 409 and stale.json()["code"] == "HOLDINGS_CHANGED"
    assert database_snapshot(engine) == before
    client.cookies.clear()
    anonymous = await client.post(preview_path(graph), json=body, headers=write_headers(client))
    assert anonymous.status_code == 401 and anonymous.headers["cache-control"] == "no-store"


async def test_valuation_overflow_rejects_the_whole_read_without_writes(
    client: httpx.AsyncClient, engine: Engine, graph: dict[str, Any]
) -> None:
    await create(
        client, "trades", trade_body(graph, quantity="92233720368.54775807", price="0", fee="0")
    )
    page = await recorded(client, graph)
    before = database_snapshot(engine)
    response = await post(
        client,
        graph,
        inputs(
            page,
            quote={
                "price": "92233720368.54775807",
                "as_of": page["as_of"],
                "source": "Synthetic extreme quote",
            },
        ),
    )
    assert response.status_code == 422 and response.json()["code"] == "FINANCIAL_OVERFLOW"
    assert database_snapshot(engine) == before


async def test_partial_sale_uses_unrounded_cost_before_display_rounding(
    client: httpx.AsyncClient, graph: dict[str, Any]
) -> None:
    await create(
        client,
        "trades",
        trade_body(
            graph,
            quantity="3",
            price="10",
            fee="0",
            actual_hkd="100",
            override_reason="Synthetic actual HKD settlement",
        ),
    )
    await create(
        client,
        "trades",
        trade_body(graph, side="SELL", trade_date="2026-01-03", quantity="1", price="10", fee="0"),
    )
    page = await recorded(client, graph)
    assert page["items"][0]["cost_hkd"].startswith("66.666666666666")
    result = await post(
        client,
        graph,
        inputs(
            page,
            quote={"price": "3", "as_of": page["as_of"], "source": "Synthetic quote"},
            fx={"rate": "1", "as_of": page["as_of"], "source": "Synthetic FX"},
        ),
    )
    assert result.status_code == 200
    assert result.json()["items"][0]["market_value_hkd"] == "6.000000"
    assert result.json()["items"][0]["unrealized_hkd"] == "-60.666667"


async def test_valuation_uses_the_same_pinned_account_page(
    client: httpx.AsyncClient, graph: dict[str, Any]
) -> None:
    await create(client, "trades", trade_body(graph))
    await create(client, "trades", trade_body(graph, account_id=graph["target"]["id"]))
    first = await client.get(holdings_path(graph), params={"as_of": "2026-01-05", "limit": 1})
    assert first.status_code == 200
    page = first.json()
    after = page["next_after_account_id"]
    assert after is not None
    second = await client.get(
        holdings_path(graph),
        params={
            "as_of": page["as_of"],
            "limit": 1,
            "after_account_id": after,
            "expected_data_revision": page["data_revision"],
        },
        headers={"X-Holdings-Snapshot": page["snapshot_token"]},
    )
    assert second.status_code == 200 and len(second.json()["items"]) == 1
    result = await post(client, graph, inputs(page, limit=1, after_account_id=after))
    assert result.status_code == 200 and result.json()["after_account_id"] == after
    assert [item["account_id"] for item in result.json()["items"]] == [
        second.json()["items"][0]["account_id"]
    ]


async def test_foreign_portfolio_is_never_exposed_by_manual_preview(
    client: httpx.AsyncClient, engine: Engine, graph: dict[str, Any]
) -> None:
    from spm_api.db import unit_of_work

    await create(client, "trades", trade_body(graph))
    page = await recorded(client, graph)
    foreign_owner, foreign_portfolio = str(uuid4()), str(uuid4())
    with unit_of_work(engine, write=True) as con:
        con.exec_driver_sql(
            "INSERT INTO owners(id,password_hash,password_changed_at,created_at) "
            "VALUES (?,'synthetic-only','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')",
            (foreign_owner,),
        )
        con.exec_driver_sql(
            "INSERT INTO portfolios(id,owner_id,name,created_at) "
            "VALUES (?,?,'Other owner','2026-01-01T00:00:00Z')",
            (foreign_portfolio, foreign_owner),
        )
    foreign = {**graph, "portfolio": {"id": foreign_portfolio}}
    before = database_snapshot(engine)
    result = await post(client, foreign, inputs(page))
    assert result.status_code == 404 and result.json()["code"] == "NOT_FOUND"
    assert database_snapshot(engine) == before
