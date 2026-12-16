"""Private security discovery describes retained references, never current ownership."""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import Engine

from spm_api.db import unit_of_work
from spm_api.errors import ApiError
from spm_api.recorded_securities_service import get_recorded_securities
from tests.helpers import create, database_snapshot, version_headers
from tests.test_dividend_eligibility_service import corrupt
from tests.test_transfers import graph as graph
from tests.test_transfers import stock_body, trade_body

pytestmark = pytest.mark.anyio


def path(portfolio: str) -> str:
    return f"/api/v1/portfolios/{portfolio}/recorded-securities"


async def security(client: httpx.AsyncClient, ticker: str, *, hk: bool = False) -> dict[str, Any]:
    return await create(
        client,
        "securities",
        {
            "exchange_code": "HKG" if hk else "NASDAQ",
            "display_ticker": ticker,
            "name": f"Synthetic {ticker} security",
            "quote_currency": "HKD" if hk else "USD",
            "identifier_effective_from": "2020-01-01",
        },
    )


async def test_discovery_includes_retained_activity_but_not_other_portfolios(
    client: httpx.AsyncClient, engine: Engine, graph: dict[str, Any]
) -> None:
    await create(client, "trades", trade_body(graph))
    await create(client, "security-transfers", stock_body(graph))
    hk = await security(client, "0005", hk=True)
    await create(
        client, "trades", trade_body(graph, security_id=hk["id"], currency="HKD", fx_rate_hkd=None)
    )
    future = await security(client, "FUTURE")
    draft = await create(
        client,
        "trades",
        trade_body(graph, security_id=future["id"], trade_date="2050-01-01", fx_rate_hkd=None),
    )
    assert draft["status"] == "DRAFT_SCHEDULED"
    withdrawn = await security(client, "VOIDED")
    trade = await create(client, "trades", trade_body(graph, security_id=withdrawn["id"]))
    result = await client.request(
        "DELETE",
        f"/api/v1/trades/{trade['id']}",
        headers=version_headers(client, 1),
        json={"reason": "Synthetic erroneous trade void"},
    )
    assert result.status_code == 200

    other_portfolio = await create(client, "portfolios", {"name": "Other synthetic portfolio"})
    other_account = await create(
        client,
        "accounts",
        {
            "portfolio_id": other_portfolio["id"],
            "broker_id": graph["broker"]["id"],
            "name": "Other synthetic account",
            "default_currency": "USD",
        },
    )
    other = await security(client, "OTHER")
    await create(
        client,
        "trades",
        trade_body(
            graph,
            portfolio_id=other_portfolio["id"],
            account_id=other_account["id"],
            security_id=other["id"],
        ),
    )
    unused = await security(client, "UNUSED")
    before = database_snapshot(engine)
    response = await client.get(path(graph["portfolio"]["id"]))
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["scope"] == "RECORDED_SECURITY_REFERENCES_ONLY"
    assert (
        body["history_completeness"] == "UNVERIFIED"
        and body["current_position"] == "NOT_ESTABLISHED"
    )
    identifiers = [item["security_id"] for item in body["items"]]
    assert identifiers == sorted(identifiers)
    assert set(identifiers) == {graph["security"]["id"], hk["id"], future["id"], withdrawn["id"]}
    assert other["id"] not in identifiers and unused["id"] not in identifiers
    hk_row = next(item for item in body["items"] if item["security_id"] == hk["id"])
    assert (hk_row["display_ticker"], hk_row["exchange_code"], hk_row["quote_currency"]) == (
        "0005",
        "HKG",
        "HKD",
    )
    assert all("quantity" not in item and "cost_hkd" not in item for item in body["items"])
    assert body["next_after_security_id"] is None
    assert database_snapshot(engine) == before


async def test_pages_pin_references_and_detect_catalogue_changes_without_revision_change(
    client: httpx.AsyncClient, graph: dict[str, Any]
) -> None:
    await create(client, "trades", trade_body(graph))
    other = await security(client, "OTHER")
    await create(
        client,
        "trades",
        trade_body(graph, security_id=other["id"], trade_date="2050-01-01", fx_rate_hkd=None),
    )
    first = await client.get(path(graph["portfolio"]["id"]), params={"limit": 1})
    page = first.json()
    assert first.status_code == 200 and len(page["items"]) == 1
    assert page["next_after_security_id"] == page["items"][0]["security_id"]
    params = {
        "limit": 1,
        "after_security_id": page["next_after_security_id"],
        "expected_data_revision": page["data_revision"],
    }
    header = {"X-Holdings-Snapshot": page["snapshot_token"]}
    second = await client.get(path(graph["portfolio"]["id"]), params=params, headers=header)
    assert second.status_code == 200 and second.json()["next_after_security_id"] is None
    assert second.json()["items"][0]["security_id"] != page["items"][0]["security_id"]
    missing = await client.get(
        path(graph["portfolio"]["id"]), params={"after_security_id": page["next_after_security_id"]}
    )
    assert (
        missing.status_code == 422
        and missing.json()["code"] == "RECORDED_SECURITIES_PAGE_SCOPE_REQUIRED"
    )
    bad = await client.get(
        path(graph["portfolio"]["id"]), params=params, headers={"X-Holdings-Snapshot": "0" * 64}
    )
    assert bad.status_code == 409 and bad.json()["code"] == "RECORDED_SECURITIES_CHANGED"
    cursor = await client.get(
        path(graph["portfolio"]["id"]),
        params={**params, "after_security_id": str(uuid4())},
        headers=header,
    )
    assert cursor.status_code == 422 and cursor.json()["code"] == "INVALID_CURSOR"
    for limit in (0, 101):
        assert (
            await client.get(path(graph["portfolio"]["id"]), params={"limit": limit})
        ).status_code == 422
    for value in ("01", "-1", "9223372036854775808"):
        assert (
            await client.get(
                path(graph["portfolio"]["id"]), params={"expected_data_revision": value}
            )
        ).status_code == 422
    changed = await client.patch(
        f"/api/v1/securities/{other['id']}",
        headers=version_headers(client, 1),
        json={"name": "Renamed synthetic security"},
    )
    assert changed.status_code == 200
    fresh = await client.get(path(graph["portfolio"]["id"]))
    assert fresh.json()["data_revision"] == page["data_revision"]
    stale = await client.get(path(graph["portfolio"]["id"]), params=params, headers=header)
    assert stale.status_code == 409 and stale.json()["code"] == "RECORDED_SECURITIES_CHANGED"

    current = (await client.get(path(graph["portfolio"]["id"]), params={"limit": 1})).json()
    later = await security(client, "LATER")
    await create(
        client,
        "trades",
        trade_body(graph, security_id=later["id"], trade_date="2050-01-01", fx_rate_hkd=None),
    )
    changed_history = await client.get(
        path(graph["portfolio"]["id"]),
        params={
            "after_security_id": current["next_after_security_id"],
            "expected_data_revision": current["data_revision"],
        },
        headers={"X-Holdings-Snapshot": current["snapshot_token"]},
    )
    assert changed_history.status_code == 409
    assert changed_history.json()["code"] == "RECORDED_SECURITIES_CHANGED"


async def test_empty_and_foreign_portfolios_are_not_confused_with_current_holdings(
    client: httpx.AsyncClient, engine: Engine, graph: dict[str, Any]
) -> None:
    empty = await client.get(path(graph["portfolio"]["id"]))
    assert empty.status_code == 200 and empty.json()["items"] == []
    assert empty.json()["current_position"] == "NOT_ESTABLISHED"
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
    assert (await client.get(path(foreign_portfolio))).status_code == 404
    with unit_of_work(engine) as con, pytest.raises(ApiError) as failure:
        get_recorded_securities(
            con,
            UUID(foreign_owner),
            UUID(graph["portfolio"]["id"]),
            limit=100,
            after_security_id=None,
            expected_data_revision=None,
            expected_snapshot_token=None,
            fingerprint=lambda _: "0" * 64,
        )
    assert failure.value.status == 404
    client.cookies.clear()
    anonymous = await client.get(path(graph["portfolio"]["id"]))
    assert anonymous.status_code == 401 and anonymous.headers["cache-control"] == "no-store"


@pytest.mark.parametrize(
    "kind", ["trade_portfolio", "trade_account", "transfer_portfolio", "transfer_target"]
)
async def test_inconsistent_cross_portfolio_facts_fail_closed_without_leaking_references(
    client: httpx.AsyncClient, engine: Engine, graph: dict[str, Any], kind: str
) -> None:
    trade = await create(client, "trades", trade_body(graph))
    transfer = await create(client, "security-transfers", stock_body(graph))
    other = await create(client, "portfolios", {"name": "Other synthetic portfolio"})
    account = await create(
        client,
        "accounts",
        {
            "portfolio_id": other["id"],
            "broker_id": graph["broker"]["id"],
            "name": "Other account",
            "default_currency": "USD",
        },
    )
    table, field, value, identity = {
        "trade_portfolio": ("trades", "portfolio_id", other["id"], trade["id"]),
        "trade_account": ("trades", "account_id", account["id"], trade["id"]),
        "transfer_portfolio": ("security_transfers", "portfolio_id", other["id"], transfer["id"]),
        "transfer_target": (
            "security_transfers",
            "target_account_id",
            account["id"],
            transfer["id"],
        ),
    }[kind]
    with corrupt(engine, table) as con:
        con.exec_driver_sql(f"UPDATE {table} SET {field}=? WHERE id=?", (value, identity))
        for portfolio in (graph["portfolio"]["id"], other["id"]):
            with pytest.raises(ApiError) as failure:
                get_recorded_securities(
                    con,
                    UUID(graph["owner"]["id"]),
                    UUID(portfolio),
                    limit=100,
                    after_security_id=None,
                    expected_data_revision=None,
                    expected_snapshot_token=None,
                    fingerprint=lambda _: "0" * 64,
                )
            assert (
                failure.value.status == 503
                and failure.value.code == "RECORDED_SECURITIES_UNAVAILABLE"
            )


async def test_missing_security_catalogue_identity_fails_closed(
    client: httpx.AsyncClient, engine: Engine, graph: dict[str, Any]
) -> None:
    trade = await create(client, "trades", trade_body(graph))
    with corrupt(engine, "trades") as con:
        con.exec_driver_sql("PRAGMA defer_foreign_keys=ON")
        con.exec_driver_sql(
            "UPDATE trades SET security_id=? WHERE id=?", (str(uuid4()), trade["id"])
        )
        with pytest.raises(ApiError) as failure:
            get_recorded_securities(
                con,
                UUID(graph["owner"]["id"]),
                UUID(graph["portfolio"]["id"]),
                limit=100,
                after_security_id=None,
                expected_data_revision=None,
                expected_snapshot_token=None,
                fingerprint=lambda _: "0" * 64,
            )
        assert (
            failure.value.status == 503 and failure.value.code == "RECORDED_SECURITIES_UNAVAILABLE"
        )


async def test_foreign_broker_on_owned_account_fails_closed(
    client: httpx.AsyncClient, engine: Engine, graph: dict[str, Any]
) -> None:
    await create(client, "trades", trade_body(graph))
    foreign_owner, foreign_broker = str(uuid4()), str(uuid4())
    with unit_of_work(engine, write=True) as con:
        con.exec_driver_sql(
            "INSERT INTO owners(id,password_hash,password_changed_at,created_at) "
            "VALUES (?,'synthetic-only','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')",
            (foreign_owner,),
        )
        con.exec_driver_sql(
            "INSERT INTO brokers(id,owner_id,name) VALUES (?,?,'Other synthetic broker')",
            (foreign_broker, foreign_owner),
        )
    with corrupt(engine, "accounts") as con:
        con.exec_driver_sql(
            "UPDATE accounts SET broker_id=? WHERE id=?", (foreign_broker, graph["source"]["id"])
        )
        with pytest.raises(ApiError) as failure:
            get_recorded_securities(
                con,
                UUID(graph["owner"]["id"]),
                UUID(graph["portfolio"]["id"]),
                limit=100,
                after_security_id=None,
                expected_data_revision=None,
                expected_snapshot_token=None,
                fingerprint=lambda _: "0" * 64,
            )
        assert (
            failure.value.status == 503 and failure.value.code == "RECORDED_SECURITIES_UNAVAILABLE"
        )


async def test_snapshot_cannot_be_reused_by_another_login_session(
    client: httpx.AsyncClient, graph: dict[str, Any]
) -> None:
    from tests.helpers import PASSWORD, write_headers

    await create(client, "trades", trade_body(graph))
    other = await security(client, "OTHER")
    await create(
        client,
        "trades",
        trade_body(graph, security_id=other["id"], trade_date="2050-01-01", fx_rate_hkd=None),
    )
    first = (await client.get(path(graph["portfolio"]["id"]), params={"limit": 1})).json()
    assert (
        await client.post("/api/v1/auth/logout", headers=write_headers(client))
    ).status_code == 200
    assert (await client.post("/api/v1/auth/login", json={"password": PASSWORD})).status_code == 200
    response = await client.get(
        path(graph["portfolio"]["id"]),
        params={
            "after_security_id": first["next_after_security_id"],
            "expected_data_revision": first["data_revision"],
        },
        headers={"X-Holdings-Snapshot": first["snapshot_token"]},
    )
    assert response.status_code == 409 and response.json()["code"] == "RECORDED_SECURITIES_CHANGED"


@pytest.mark.parametrize(
    ("field", "value"), [("exchange_code", "MISSING"), ("quote_currency", "HKD")]
)
async def test_inconsistent_exchange_identity_cannot_be_presented_as_a_market_reference(
    client: httpx.AsyncClient, engine: Engine, graph: dict[str, Any], field: str, value: str
) -> None:
    await create(client, "trades", trade_body(graph))
    with corrupt(engine, "securities") as con:
        con.exec_driver_sql("PRAGMA defer_foreign_keys=ON")
        con.exec_driver_sql(
            f"UPDATE securities SET {field}=? WHERE id=?", (value, graph["security"]["id"])
        )
        with pytest.raises(ApiError) as failure:
            get_recorded_securities(
                con,
                UUID(graph["owner"]["id"]),
                UUID(graph["portfolio"]["id"]),
                limit=100,
                after_security_id=None,
                expected_data_revision=None,
                expected_snapshot_token=None,
                fingerprint=lambda _: "0" * 64,
            )
        assert (
            failure.value.status == 503 and failure.value.code == "RECORDED_SECURITIES_UNAVAILABLE"
        )


async def test_hong_kong_security_can_have_explicit_usd_quote_currency(
    client: httpx.AsyncClient, graph: dict[str, Any]
) -> None:
    instrument = await create(
        client,
        "securities",
        {
            "exchange_code": "HKG",
            "display_ticker": "0800",
            "name": "Synthetic USD quoted HK security",
            "quote_currency": "USD",
            "identifier_effective_from": "2020-01-01",
        },
    )
    await create(client, "trades", trade_body(graph, security_id=instrument["id"]))
    response = await client.get(path(graph["portfolio"]["id"]))
    assert response.status_code == 200
    row = next(item for item in response.json()["items"] if item["security_id"] == instrument["id"])
    assert row["exchange_code"] == "HKG" and row["quote_currency"] == "USD"


async def test_missing_retired_origin_blocks_discovery_rather_than_attributing_unverified_history(
    client: httpx.AsyncClient, engine: Engine, graph: dict[str, Any]
) -> None:
    trade = await create(client, "trades", trade_body(graph))
    voided = await client.request(
        "DELETE",
        f"/api/v1/trades/{trade['id']}",
        headers=version_headers(client, 1),
        json={"reason": "Synthetic erroneous trade void"},
    )
    assert voided.status_code == 200
    other = await security(client, "VALID")
    await create(client, "trades", trade_body(graph, security_id=other["id"]))
    with corrupt(engine, "trade_audit_origins") as con:
        con.exec_driver_sql("DELETE FROM trade_audit_origins WHERE trade_id=?", (trade["id"],))
        with pytest.raises(ApiError) as failure:
            get_recorded_securities(
                con,
                UUID(graph["owner"]["id"]),
                UUID(graph["portfolio"]["id"]),
                limit=100,
                after_security_id=None,
                expected_data_revision=None,
                expected_snapshot_token=None,
                fingerprint=lambda _: "0" * 64,
            )
        assert (
            failure.value.status == 503 and failure.value.code == "RECORDED_SECURITIES_UNAVAILABLE"
        )


async def test_consistent_but_tampered_portfolio_and_account_cannot_attribute_foreign_fact(
    client: httpx.AsyncClient, engine: Engine, graph: dict[str, Any]
) -> None:
    trade = await create(client, "trades", trade_body(graph))
    other = await create(client, "portfolios", {"name": "Other synthetic portfolio"})
    account = await create(
        client,
        "accounts",
        {
            "portfolio_id": other["id"],
            "broker_id": graph["broker"]["id"],
            "name": "Other account",
            "default_currency": "USD",
        },
    )
    with corrupt(engine, "trades") as con:
        con.exec_driver_sql(
            "UPDATE trades SET portfolio_id=?,account_id=? WHERE id=?",
            (other["id"], account["id"], trade["id"]),
        )
        with pytest.raises(ApiError) as failure:
            get_recorded_securities(
                con,
                UUID(graph["owner"]["id"]),
                UUID(other["id"]),
                limit=100,
                after_security_id=None,
                expected_data_revision=None,
                expected_snapshot_token=None,
                fingerprint=lambda _: "0" * 64,
            )
        assert (
            failure.value.status == 503 and failure.value.code == "RECORDED_SECURITIES_UNAVAILABLE"
        )


async def test_unrelated_action_evidence_does_not_block_finding_recorded_security(
    client: httpx.AsyncClient, engine: Engine, graph: dict[str, Any]
) -> None:
    from spm_api.holdings_service import get_holdings

    await create(client, "trades", trade_body(graph))
    action = await create(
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
    with corrupt(engine, "audit_events") as con:
        con.exec_driver_sql(
            "UPDATE audit_events SET after_sha256=? WHERE entity_type='corporate_action' "
            "AND entity_id=? AND action='CREATE'",
            ("0" * 64, action["id"]),
        )
        discovered = get_recorded_securities(
            con,
            UUID(graph["owner"]["id"]),
            UUID(graph["portfolio"]["id"]),
            limit=100,
            after_security_id=None,
            expected_data_revision=None,
            expected_snapshot_token=None,
            fingerprint=lambda _: "0" * 64,
        )
        assert [str(item.security_id) for item in discovered.items] == [graph["security"]["id"]]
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
        assert result.quality == "NEEDS_REVIEW" and result.items[0].quantity is None


async def test_security_changed_by_revision_remains_a_reference_not_a_current_position(
    client: httpx.AsyncClient, graph: dict[str, Any]
) -> None:
    replacement = await security(client, "REPLACED")
    body = trade_body(graph)
    original = await create(client, "trades", body)
    revised = await client.patch(
        f"/api/v1/trades/{original['id']}",
        headers=version_headers(client, 1),
        json={
            **body,
            "security_id": replacement["id"],
            "reason": "Synthetic security identity correction",
        },
    )
    assert revised.status_code == 200
    references = await client.get(path(graph["portfolio"]["id"]))
    assert references.status_code == 200
    assert {row["security_id"] for row in references.json()["items"]} == {
        graph["security"]["id"],
        replacement["id"],
    }
    old = await client.get(
        f"/api/v1/portfolios/{graph['portfolio']['id']}/securities/{graph['security']['id']}/holdings",
        params={"as_of": "2026-01-04"},
    )
    assert old.status_code == 200 and old.json()["items"] == []
    current = await client.get(
        f"/api/v1/portfolios/{graph['portfolio']['id']}/securities/{replacement['id']}/holdings",
        params={"as_of": "2026-01-04"},
    )
    assert current.status_code == 200 and current.json()["items"][0]["quantity"] == "10.00000000"


async def test_foreign_audit_actor_cannot_authorize_an_owned_security_reference(
    client: httpx.AsyncClient, engine: Engine, graph: dict[str, Any]
) -> None:
    trade = await create(client, "trades", trade_body(graph))
    foreign_owner = str(uuid4())
    with unit_of_work(engine, write=True) as con:
        con.exec_driver_sql(
            "INSERT INTO owners(id,password_hash,password_changed_at,created_at) "
            "VALUES (?,'synthetic-only','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')",
            (foreign_owner,),
        )
    with corrupt(engine, "audit_events") as con:
        con.exec_driver_sql(
            "UPDATE audit_events SET owner_id=? WHERE entity_type='trade' "
            "AND entity_id=? AND action='CREATE'",
            (foreign_owner, trade["id"]),
        )
        with pytest.raises(ApiError) as failure:
            get_recorded_securities(
                con,
                UUID(graph["owner"]["id"]),
                UUID(graph["portfolio"]["id"]),
                limit=100,
                after_security_id=None,
                expected_data_revision=None,
                expected_snapshot_token=None,
                fingerprint=lambda _: "0" * 64,
            )
        assert (
            failure.value.status == 503 and failure.value.code == "RECORDED_SECURITIES_UNAVAILABLE"
        )
