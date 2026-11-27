"""Selected source suggestions are private, bounded and never merge financial facts."""

from contextlib import nullcontext
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import Connection, Engine

import spm_api.dividend_candidates as suggestions
import spm_api.observation_routes as routes
import spm_api.observation_service as observations
import tests.test_cited_evidence as cited_evidence
from spm_api.audit import digest, now, stamp
from spm_api.db import savepoint, unit_of_work
from spm_api.master_service import security_row
from spm_api.observation_suggestion_models import SourceSuggestionResult
from spm_api.providers.configuration import ProviderConfigurationStore
from spm_api.providers.http import ProviderHTTP
from spm_api.providers.manual import EvidenceProvider
from spm_api.security import COOKIE, CSRF_COOKIE, issue_session, read_auth
from tests.helpers import create, database_snapshot, write_headers
from tests.test_cited_evidence import payload as cited_payload
from tests.test_provider_persistence import book as book
from tests.test_provider_persistence import fetched
from tests.test_provider_persistence import save as capture_source

pytestmark = pytest.mark.anyio
PATH = "/api/v1/dividends/observations/suggestions"
cited_book = cited_evidence.book


@pytest.fixture
async def selected(book: dict[str, Any], engine: Engine) -> dict[str, Any]:
    page = await fetched(
        book,
        payload=[
            {"date": "2026-01-08", "value": "0.6", "currency": "EUR"},
            {"date": "2026-01-10", "unadjustedValue": "0.9", "currency": "USD"},
            {
                "date": "2026-01-10",
                "unadjustedValue": "0.8",
                "currency": "USD",
                "period": "Special",
            },
        ],
    )
    captured = capture_source(engine, book, page)
    with unit_of_work(engine) as con:
        sources = [
            (identifier, observations.original_dividend(con, UUID(identifier)))
            for identifier in captured.observation_ids
        ]
    assert all(source is not None for _, source in sources)
    refs = [
        {"observation_id": identifier, "source_sha256": source.normalized_sha256}
        for identifier, source in sources
        if source is not None
    ]
    return {**book, "refs": refs, "sources": sources}


def payload(selected: dict[str, Any], **changes: Any) -> dict[str, Any]:
    return {"security_id": selected["security"]["id"], "sources": selected["refs"], **changes}


def private(response: httpx.Response) -> None:
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-request-id"]
    if response.is_error:
        assert response.json()["request_id"] == response.headers["x-request-id"]
    for hidden in ("synthetic-owner-passphrase", "private=fixture", "normalized_json", "owner_id"):
        assert hidden not in response.text


async def test_explicit_sources_return_only_review_hints_without_writes_or_provider_access(
    client: httpx.AsyncClient,
    engine: Engine,
    selected: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = database_snapshot(engine)

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("Suggestions cannot access provider configuration or network")

    monkeypatch.setattr(ProviderConfigurationStore, "load", forbidden)
    monkeypatch.setattr(ProviderHTTP, "__init__", forbidden)
    headers = write_headers(client, key="synthetic-suggestions-key")
    response = await client.post(PATH, json=payload(selected), headers=headers)
    assert response.status_code == 200, response.text
    private(response)
    result = response.json()
    assert result["scope"] == "SOURCE_SUGGESTIONS_ONLY"
    assert result["history_completeness"] == "UNVERIFIED"
    assert result["current_use_scope"] == "REVALIDATION_REQUIRED"
    assert result["event_match_scope"] == "NOT_ESTABLISHED"
    assert result["document_verification"] == "NOT_ESTABLISHED"
    assert result["eligibility_scope"] == "NOT_ESTABLISHED"
    assert [row["observation_id"] for row in result["sources"]] == sorted(
        row["observation_id"] for row in selected["refs"]
    )
    assert {row["source_currency"] for row in result["sources"]} == {"EUR", "USD"}
    assert {row["provider_id"] for row in result["sources"]} == {"eodhd"}
    assert {row["origin_group"] for row in result["sources"]} == {"EODHD"}
    reasons = [set(hint["reasons"]) for hint in result["hints"]]
    assert len(reasons) == 3
    assert any(
        {"SAME_EX_DATE", "DIFFERENT_REPORTED_DPS", "AMBIGUOUS_MULTIPLE"} <= item for item in reasons
    )
    assert all(hint["reasons"] == sorted(hint["reasons"]) for hint in result["hints"])
    assert database_snapshot(engine) == before
    again = await client.post(
        PATH, json=payload(selected, sources=list(reversed(selected["refs"]))), headers=headers
    )
    assert again.status_code == 200 and again.json() == result
    subset = await client.post(
        PATH, json=payload(selected, sources=selected["refs"][:2]), headers=headers
    )
    assert subset.status_code == 200 and len(subset.json()["sources"]) == 2
    assert database_snapshot(engine) == before


async def test_manual_and_official_citations_remain_unverified_separate_sources(
    client: httpx.AsyncClient, engine: Engine, cited_book: dict[str, Any]
) -> None:
    pins = []
    providers: tuple[EvidenceProvider, ...] = ("manual", "hkex_evidence")
    for provider in providers:
        captured = await client.post(
            "/api/v1/providers/cited-observations",
            json=cited_payload(cited_book, provider),
            headers=write_headers(client),
        )
        assert captured.status_code == 201, captured.text
        observation_id = captured.json()["observation_id"]
        with unit_of_work(engine) as con:
            source = observations.original_dividend(con, UUID(observation_id))
            assert source is not None
            pins.append(
                {"observation_id": observation_id, "source_sha256": source.normalized_sha256}
            )
    before = database_snapshot(engine)
    response = await client.post(
        PATH,
        json={"security_id": cited_book["hk"]["id"], "sources": pins},
        headers=write_headers(client),
    )
    assert response.status_code == 200, response.text
    private(response)
    result = response.json()
    assert {source["provider_id"] for source in result["sources"]} == {"manual", "hkex_evidence"}
    assert {source["source_currency"] for source in result["sources"]} == {"EUR"}
    assert len(result["sources"]) == 2 and len(result["hints"]) == 1
    assert "SAME_EX_DATE" in result["hints"][0]["reasons"]
    assert result["document_verification"] == "NOT_ESTABLISHED"
    assert "synthetic-reference.pdf" not in response.text
    assert "Synthetic document page 3" not in response.text
    assert database_snapshot(engine) == before


async def test_only_owned_sightings_are_visible_and_anonymous_is_rejected(
    client: httpx.AsyncClient, engine: Engine, selected: dict[str, Any]
) -> None:
    with unit_of_work(engine, write=True) as con:
        owner = str(uuid4())
        con.exec_driver_sql(
            "INSERT INTO owners(id,password_hash,password_changed_at,created_at) VALUES (?,?,?,?)",
            (owner, "synthetic-owner", stamp(), stamp()),
        )
        token, csrf, _ = issue_session(con, owner, "synthetic-other-owner")
    client.cookies.clear()
    anonymous = await client.post(
        PATH,
        json=payload(selected),
        headers={"X-CSRF-Token": "x" * 40, "Idempotency-Key": "x" * 40},
    )
    assert anonymous.status_code == 401
    private(anonymous)
    client.cookies.set(COOKIE, token)
    client.cookies.set(CSRF_COOKIE, csrf)
    before = database_snapshot(engine)
    foreign = await client.post(PATH, json=payload(selected), headers=write_headers(client))
    assert foreign.status_code == 404
    private(foreign)
    assert selected["refs"][0]["observation_id"] not in foreign.text
    assert database_snapshot(engine) == before


async def test_missing_or_stale_sources_and_mixed_security_fail_without_partial_results(
    client: httpx.AsyncClient, engine: Engine, selected: dict[str, Any]
) -> None:
    other = await create(
        client,
        "securities",
        {
            "exchange_code": "NASDAQ",
            "display_ticker": "OTHER",
            "name": "Synthetic other",
            "quote_currency": "USD",
        },
    )
    before = database_snapshot(engine)
    first = selected["refs"][0]
    for data, status in (
        (
            payload(
                selected,
                sources=[first, {"observation_id": str(uuid4()), "source_sha256": "0" * 64}],
            ),
            404,
        ),
        (
            payload(selected, sources=[{**first, "source_sha256": "0" * 64}, selected["refs"][1]]),
            409,
        ),
        (payload(selected, security_id=other["id"]), 409),
    ):
        response = await client.post(PATH, json=data, headers=write_headers(client))
        assert response.status_code == status
        private(response)
        assert "sources" not in response.json() and "hints" not in response.json()
    assert database_snapshot(engine) == before


@pytest.mark.parametrize(
    "kind",
    ["empty", "one", "duplicate", "duplicate-case", "too-many", "bad-hash", "long-hash", "extra"],
)
async def test_selection_validation_is_bounded_and_private(
    client: httpx.AsyncClient, engine: Engine, selected: dict[str, Any], kind: str
) -> None:
    refs = selected["refs"]
    changes: dict[str, Any] = {
        "empty": {"sources": []},
        "one": {"sources": refs[:1]},
        "duplicate": {"sources": [refs[0], refs[0]]},
        "duplicate-case": {
            "sources": [refs[0], {**refs[0], "observation_id": refs[0]["observation_id"].upper()}]
        },
        "too-many": {
            "sources": [
                {"observation_id": str(uuid4()), "source_sha256": "0" * 64} for _ in range(101)
            ]
        },
        "bad-hash": {"sources": [{**refs[0], "source_sha256": "A" * 64}, refs[1]]},
        "long-hash": {"sources": [{**refs[0], "source_sha256": "a" * 64 + "\n"}, refs[1]]},
        "extra": {"unexpected": "synthetic private input"},
    }[kind]
    before = database_snapshot(engine)
    response = await client.post(
        PATH, json=payload(selected, **changes), headers=write_headers(client)
    )
    assert response.status_code == 422
    private(response)
    assert "synthetic private input" not in response.text
    assert database_snapshot(engine) == before


async def test_origin_and_csrf_are_required_without_writes(
    client: httpx.AsyncClient, engine: Engine, selected: dict[str, Any]
) -> None:
    before = database_snapshot(engine)
    for headers in (
        {**write_headers(client), "Origin": "https://foreign.invalid"},
        {**write_headers(client), "X-CSRF-Token": "x" * 40},
    ):
        response = await client.post(PATH, json=payload(selected), headers=headers)
        assert response.status_code == 403
        private(response)
    assert database_snapshot(engine) == before


class Rollback(Exception):
    """Roll back only the synthetic reentrant write."""


@pytest.mark.parametrize("rolled_back", [False, True])
async def test_same_connection_changes_during_source_read_fail_closed_and_rollback(
    client: httpx.AsyncClient,
    engine: Engine,
    selected: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    rolled_back: bool,
) -> None:
    before = database_snapshot(engine)
    original = observations.original_dividend
    injected: list[bool] = []

    def changing(con: Connection, *args: Any, **kwargs: Any) -> Any:
        result = original(con, *args, **kwargs)
        if not injected:
            injected.append(True)
            context = pytest.raises(Rollback) if rolled_back else nullcontext()
            with context, savepoint(con):
                assert (
                    con.exec_driver_sql(
                        "UPDATE portfolios SET data_revision=data_revision+1 WHERE id=?",
                        (selected["account"]["portfolio_id"],),
                    ).rowcount
                    == 1
                )
                if rolled_back:
                    raise Rollback
        return result

    monkeypatch.setattr(observations, "original_dividend", changing)
    response = await client.post(PATH, json=payload(selected), headers=write_headers(client))
    assert response.status_code == 503
    assert response.json()["code"] == "SOURCE_SUGGESTIONS_UNAVAILABLE"
    private(response)
    assert injected == [True]
    assert database_snapshot(engine) == before


async def test_hundred_selected_sources_are_bounded_and_remain_distinct(
    client: httpx.AsyncClient, engine: Engine, book: dict[str, Any]
) -> None:
    page = await fetched(
        book,
        payload=[
            {"date": "2026-01-10", "unadjustedValue": str(i + 1), "currency": "USD"}
            for i in range(100)
        ],
    )
    captured = capture_source(engine, book, page)
    assert len(captured.observation_ids) == 100
    with unit_of_work(engine) as con:
        refs = []
        for identifier in captured.observation_ids:
            source = observations.original_dividend(con, UUID(identifier))
            assert source is not None
            refs.append({"observation_id": identifier, "source_sha256": source.normalized_sha256})
    before = database_snapshot(engine)
    response = await client.post(
        PATH,
        json={"security_id": book["security"]["id"], "sources": refs},
        headers=write_headers(client),
    )
    assert response.status_code == 200, response.text
    private(response)
    result = response.json()
    assert len(result["sources"]) == 100
    assert len(result["hints"]) == 4_950
    assert (
        len(
            {
                (hint["left_observation_id"], hint["right_observation_id"])
                for hint in result["hints"]
            }
        )
        == 4_950
    )
    assert database_snapshot(engine) == before


async def test_normal_session_refresh_is_the_only_possible_write_for_an_idle_session(
    client: httpx.AsyncClient, engine: Engine, selected: dict[str, Any]
) -> None:
    token = client.cookies.get(COOKIE)
    assert token is not None
    with unit_of_work(engine, write=True) as con:
        assert (
            con.exec_driver_sql(
                "UPDATE sessions SET last_seen_at=? WHERE token_sha256=?",
                (stamp(now() - timedelta(minutes=6)), digest(token)),
            ).rowcount
            == 1
        )
    before = database_snapshot(engine)
    response = await client.post(PATH, json=payload(selected), headers=write_headers(client))
    assert response.status_code == 200, response.text
    after = database_snapshot(engine)
    assert after["sessions"] != before["sessions"]
    assert {name: rows for name, rows in after.items() if name != "sessions"} == {
        name: rows for name, rows in before.items() if name != "sessions"
    }


@pytest.mark.parametrize(
    "defect",
    [
        "source-order",
        "source-duplicate",
        "unselected-endpoint",
        "reversed-endpoints",
        "same-endpoint",
        "reason-order",
        "reason-duplicate",
        "pair-order",
        "pair-duplicate",
    ],
)
async def test_result_model_rejects_inconsistent_suggestion_graphs(
    client: httpx.AsyncClient, selected: dict[str, Any], defect: str
) -> None:
    response = await client.post(PATH, json=payload(selected), headers=write_headers(client))
    assert response.status_code == 200
    result = response.json()
    sources, hints = result["sources"], result["hints"]
    assert len(sources) == len(hints) == 3
    if defect == "source-order":
        sources.reverse()
    elif defect == "source-duplicate":
        sources[1] = sources[0]
    elif defect == "unselected-endpoint":
        hints[0]["left_observation_id"] = str(uuid4())
    elif defect == "reversed-endpoints":
        hints[0]["left_observation_id"], hints[0]["right_observation_id"] = (
            hints[0]["right_observation_id"],
            hints[0]["left_observation_id"],
        )
    elif defect == "same-endpoint":
        hints[0]["right_observation_id"] = hints[0]["left_observation_id"]
    elif defect == "reason-order":
        hints[0]["reasons"] = ["SAME_EX_DATE", "AMBIGUOUS_MULTIPLE"]
    elif defect == "reason-duplicate":
        hints[0]["reasons"] = ["SAME_EX_DATE", "SAME_EX_DATE"]
    elif defect == "pair-order":
        hints.reverse()
    else:
        hints.append(hints[0])
    with pytest.raises(ValidationError):
        SourceSuggestionResult.model_validate(result)


@pytest.mark.parametrize("defect", ["scope", "count", "id", "hash", "provider", "origin"])
async def test_inconsistent_internal_seeds_return_private_unavailable(
    client: httpx.AsyncClient,
    engine: Engine,
    selected: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    defect: str,
) -> None:
    before = database_snapshot(engine)
    compare = suggestions.suggest

    def inconsistent(*args: Any, **kwargs: Any) -> Any:
        result: Any = compare(*args, **kwargs)
        if defect == "scope":
            return replace(result, scope="NOT_A_SUGGESTION")
        if defect == "count":
            return replace(result, seeds=result.seeds[:-1])
        first = result.seeds[0]
        alterations: dict[str, dict[str, Any]] = {
            "id": {"observation_id": uuid4()},
            "hash": {"source_sha256": "0" * 64},
            "provider": {"provider_id": "manual"},
            "origin": {"origin_group": "USER_VERIFIED"},
        }
        return replace(result, seeds=(replace(first, **alterations[defect]), *result.seeds[1:]))

    monkeypatch.setattr(suggestions, "suggest", inconsistent)
    response = await client.post(PATH, json=payload(selected), headers=write_headers(client))
    assert response.status_code == 503
    assert response.json()["code"] == "SOURCE_SUGGESTIONS_UNAVAILABLE"
    private(response)
    assert database_snapshot(engine) == before


async def test_missing_original_source_after_visibility_check_fails_closed(
    client: httpx.AsyncClient,
    engine: Engine,
    selected: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = database_snapshot(engine)
    monkeypatch.setattr(observations, "original_dividend", lambda *args, **kwargs: None)
    response = await client.post(PATH, json=payload(selected), headers=write_headers(client))
    assert response.status_code == 503
    assert response.json()["code"] == "SOURCE_SUGGESTIONS_UNAVAILABLE"
    private(response)
    assert database_snapshot(engine) == before


@pytest.mark.parametrize("changed", [False, True])
async def test_missing_security_is_not_reported_clean_after_a_reentrant_change(
    client: httpx.AsyncClient,
    engine: Engine,
    selected: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    changed: bool,
) -> None:
    before = database_snapshot(engine)
    if changed:

        def changing(con: Connection, security_id: str) -> Any:
            assert (
                con.exec_driver_sql(
                    "UPDATE portfolios SET data_revision=data_revision+1 WHERE id=?",
                    (selected["account"]["portfolio_id"],),
                ).rowcount
                == 1
            )
            return security_row(con, security_id)

        monkeypatch.setattr(routes, "security_row", changing)
    response = await client.post(
        PATH, json=payload(selected, security_id=str(uuid4())), headers=write_headers(client)
    )
    assert response.status_code == (503 if changed else 404)
    private(response)
    assert database_snapshot(engine) == before


async def test_changed_session_identity_is_rejected_without_writes(
    client: httpx.AsyncClient,
    engine: Engine,
    selected: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = database_snapshot(engine)

    def different_session(con: Connection, token: str | None) -> Any:
        return replace(read_auth(con, token), session_id=str(uuid4()))

    monkeypatch.setattr(routes, "read_auth", different_session)
    response = await client.post(PATH, json=payload(selected), headers=write_headers(client))
    assert response.status_code == 401
    private(response)
    assert database_snapshot(engine) == before


@pytest.mark.parametrize("has_driver", [False, True])
async def test_unsupported_connections_return_private_unavailable(
    client: httpx.AsyncClient,
    engine: Engine,
    selected: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    has_driver: bool,
) -> None:
    before = database_snapshot(engine)
    driver = SimpleNamespace(driver_connection=object()) if has_driver else object()
    monkeypatch.setattr(
        routes,
        "unit_of_work",
        lambda *args, **kwargs: nullcontext(SimpleNamespace(connection=driver)),
    )
    response = await client.post(PATH, json=payload(selected), headers=write_headers(client))
    assert response.status_code == 503
    assert response.json()["code"] == "SOURCE_SUGGESTIONS_UNAVAILABLE"
    private(response)
    assert database_snapshot(engine) == before


async def test_invalid_original_source_fails_without_disclosing_its_content(
    client: httpx.AsyncClient,
    engine: Engine,
    selected: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = database_snapshot(engine)
    original = observations.original_dividend
    first_id = selected["refs"][0]["observation_id"]
    retained = dict(selected["sources"])[first_id]
    assert retained is not None
    bad_source = retained.model_copy(update={"source_currency": "synthetic-private-value"})

    def corrupted(con: Connection, *args: Any, **kwargs: Any) -> Any:
        source = original(con, *args, **kwargs)
        return bad_source if str(args[0]) == first_id else source

    monkeypatch.setattr(observations, "original_dividend", corrupted)
    refs = [{**selected["refs"][0], "source_sha256": bad_source.normalized_sha256}]
    refs.extend(selected["refs"][1:])
    response = await client.post(
        PATH, json=payload(selected, sources=refs), headers=write_headers(client)
    )
    assert response.status_code == 503
    assert response.json()["code"] == "SOURCE_SUGGESTIONS_UNAVAILABLE"
    assert "synthetic-private-value" not in response.text
    private(response)
    assert database_snapshot(engine) == before


@pytest.mark.parametrize("change", ["revoked", "csrf"])
async def test_session_and_csrf_are_rechecked_inside_the_read(
    client: httpx.AsyncClient,
    engine: Engine,
    selected: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    before = database_snapshot(engine)
    original = read_auth
    injected: list[bool] = []

    def changed_auth(con: Connection, token: str | None) -> Any:
        injected.append(True)
        assert token is not None
        if change == "revoked":
            sql = "UPDATE sessions SET revoked_at=? WHERE token_sha256=?"
            value = stamp()
        else:
            sql = "UPDATE sessions SET csrf_sha256=? WHERE token_sha256=?"
            value = digest("synthetic-rotated-csrf")
        assert con.exec_driver_sql(sql, (value, digest(token))).rowcount == 1
        return original(con, token)

    monkeypatch.setattr(routes, "read_auth", changed_auth)
    response = await client.post(PATH, json=payload(selected), headers=write_headers(client))
    assert response.status_code == (401 if change == "revoked" else 403)
    private(response)
    assert injected == [True]
    assert database_snapshot(engine) == before


@pytest.mark.parametrize("rolled_back", [False, True])
async def test_changes_after_comparison_are_rejected_before_return(
    client: httpx.AsyncClient,
    engine: Engine,
    selected: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    rolled_back: bool,
) -> None:
    before = database_snapshot(engine)
    source_reader = observations.original_dividend
    compare = suggestions.suggest
    connections: list[Connection] = []
    injected: list[bool] = []

    def remember(con: Connection, *args: Any, **kwargs: Any) -> Any:
        connections.append(con)
        return source_reader(con, *args, **kwargs)

    def changing(*args: Any, **kwargs: Any) -> Any:
        result = compare(*args, **kwargs)
        injected.append(True)
        context = pytest.raises(Rollback) if rolled_back else nullcontext()
        with context, savepoint(connections[0]):
            assert (
                connections[0]
                .exec_driver_sql(
                    "UPDATE portfolios SET data_revision=data_revision+1 WHERE id=?",
                    (selected["account"]["portfolio_id"],),
                )
                .rowcount
                == 1
            )
            if rolled_back:
                raise Rollback
        return result

    monkeypatch.setattr(observations, "original_dividend", remember)
    monkeypatch.setattr(suggestions, "suggest", changing)
    response = await client.post(PATH, json=payload(selected), headers=write_headers(client))
    assert response.status_code == 503
    assert response.json()["code"] == "SOURCE_SUGGESTIONS_UNAVAILABLE"
    private(response)
    assert injected == [True]
    assert database_snapshot(engine) == before


@pytest.mark.parametrize("outcome", ["missing", "stale"])
@pytest.mark.parametrize("rolled_back", [False, True])
async def test_changes_before_absence_or_stale_result_are_not_reported_as_clean(
    client: httpx.AsyncClient,
    engine: Engine,
    selected: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    rolled_back: bool,
) -> None:
    before = database_snapshot(engine)
    original = observations.original_dividend
    injected: list[bool] = []

    def changing(con: Connection, *args: Any, **kwargs: Any) -> Any:
        source = original(con, *args, **kwargs)
        if not injected:
            injected.append(True)
            context = pytest.raises(Rollback) if rolled_back else nullcontext()
            with context, savepoint(con):
                assert (
                    con.exec_driver_sql(
                        "UPDATE portfolios SET data_revision=data_revision+1 WHERE id=?",
                        (selected["account"]["portfolio_id"],),
                    ).rowcount
                    == 1
                )
                if rolled_back:
                    raise Rollback
        return source

    monkeypatch.setattr(observations, "original_dividend", changing)
    second = (
        {"observation_id": str(uuid4()), "source_sha256": "0" * 64}
        if outcome == "missing"
        else {**selected["refs"][1], "source_sha256": "0" * 64}
    )
    response = await client.post(
        PATH,
        json=payload(selected, sources=[selected["refs"][0], second]),
        headers=write_headers(client),
    )
    assert response.status_code == 503
    assert response.json()["code"] == "SOURCE_SUGGESTIONS_UNAVAILABLE"
    private(response)
    assert injected == [True]
    assert database_snapshot(engine) == before
