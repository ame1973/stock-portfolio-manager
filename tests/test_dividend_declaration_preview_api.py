"""Declaration previews are private, explicitly scoped and do not create financial facts."""

from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import Connection, Engine

import spm_api.dividend_declaration_assessment as comparison
import spm_api.dividend_declaration_preview_routes as declaration_routes
import spm_api.dividend_event_service as events
import spm_api.dividend_event_writer as event_writer
import spm_api.observation_service as observations
from spm_api.audit import stamp
from spm_api.db import savepoint, unit_of_work
from spm_api.dividend_declaration_preview_models import DeclarationPreviewResult
from spm_api.providers.configuration import ProviderConfigurationStore
from spm_api.providers.http import ProviderHTTP
from spm_api.security import COOKIE, CSRF_COOKIE, issue_session, read_auth
from tests.helpers import create, database_snapshot, version_headers
from tests.test_dividend_event_writer import manual, terms
from tests.test_dividend_observation_suggestions_api import selected as selected
from tests.test_provider_persistence import book as book

pytestmark = pytest.mark.anyio


@pytest.fixture
async def scope(engine: Engine, selected: dict[str, Any]) -> dict[str, Any]:
    event = manual(terms=terms(security_id=selected["security"]["id"]))
    with unit_of_work(engine, write=True) as con:
        event_writer.save(
            con,
            UUID(selected["owner"]["id"]),
            event,
            at=datetime(2026, 11, 9, 12, tzinfo=UTC),
            request_id=uuid4(),
        )
    return {**selected, "event": event}


def path(scope: dict[str, Any]) -> str:
    return f"/api/v1/dividends/events/{scope['event'].event_id}/declaration-preview"


def claim(kind: str, number: int, source: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "kind": kind,
        "source": source,
        "citation": {
            "id": str(UUID(int=number)),
            "citation": "Synthetic cited declaration reference",
            "reason": "Synthetic review of the selected document.",
            "url": "https://example.test/dividend?private=synthetic-secret#page",
        },
    }


def body(scope: dict[str, Any], claims: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    event = scope["event"]
    return {
        "event_id": str(event.event_id),
        "revision_id": str(event.revision_id),
        "revision_no": 1,
        "claims": claims if claims is not None else [],
    }


def private(response: httpx.Response) -> None:
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-request-id"]
    if response.is_error:
        assert response.json()["request_id"] == response.headers["x-request-id"]
    assert "synthetic-secret" not in response.text


@pytest.mark.parametrize(
    ("kinds", "expected"),
    [
        ((), "UNKNOWN"),
        (("DECLARED",), "OWNER_REPORTED_DECLARED"),
        (("ESTIMATED",), "OWNER_REPORTED_ESTIMATED"),
        (("DECLARED", "UNKNOWN"), "UNKNOWN"),
        (("DECLARED", "ESTIMATED"), "CONFLICT"),
    ],
)
async def test_explicit_claims_are_private_scoped_and_never_persisted(
    client: httpx.AsyncClient,
    engine: Engine,
    scope: dict[str, Any],
    kinds: tuple[str, ...],
    expected: str,
) -> None:
    claims = [
        claim(kind, index + 1, scope["refs"][0] if index == 0 else None)
        for index, kind in enumerate(kinds)
    ]
    request = body(scope, list(reversed(claims)))
    before = database_snapshot(engine)
    with (
        patch.object(ProviderConfigurationStore, "load", side_effect=AssertionError("network")),
        patch.object(ProviderHTTP, "__init__", side_effect=AssertionError("network")),
    ):
        response = await client.post(path(scope), json=request, headers=version_headers(client, 1))
    assert response.status_code == 200, response.text
    private(response)
    result = response.json()
    assert result["event_id"] == request["event_id"]
    assert result["revision_id"] == request["revision_id"] and result["revision_no"] == 1
    assert result["security_id"] == scope["security"]["id"] and result["state"] == expected
    assert result["scope"] == "CITED_INPUT_ONLY"
    assert result["history_completeness"] == "UNVERIFIED"
    assert result["source_visibility_scope"] == "OWNER_VISIBLE_V1_WHEN_PINNED"
    assert result["source_link_scope"] == "NOT_ESTABLISHED"
    assert result["current_use_scope"] == "REVALIDATION_REQUIRED"
    assert result["document_verification"] == "NOT_ESTABLISHED"
    assert result["eligibility_scope"] == "NOT_ESTABLISHED"
    assert result["payment_scope"] == "NOT_ESTABLISHED"
    assert [item["citation"]["id"] for item in result["claims"]] == sorted(
        item["citation"]["id"] for item in claims
    )
    assert all(
        item["citation"]["url"] is None and item["citation"]["url_withheld"]
        for item in result["claims"]
    )
    assert database_snapshot(engine) == before
    again = await client.post(
        path(scope), json=body(scope, claims), headers=version_headers(client, 1)
    )
    assert again.status_code == 200 and again.json() == result
    assert database_snapshot(engine) == before


async def test_event_identity_version_origin_and_csrf_are_required(
    client: httpx.AsyncClient, engine: Engine, scope: dict[str, Any]
) -> None:
    request = body(scope, [claim("DECLARED", 1)])
    headers = version_headers(client, 1)
    before = database_snapshot(engine)
    checks = [
        ({**request, "event_id": str(uuid4())}, headers, 422),
        ({**request, "revision_id": str(uuid4())}, headers, 412),
        ({**request, "revision_no": 2}, headers, 412),
        (request, version_headers(client, 2), 412),
        (request, {**headers, "Origin": "https://foreign.invalid"}, 403),
        (request, {**headers, "X-CSRF-Token": "x" * 40}, 403),
    ]
    for data, h, status in checks:
        response = await client.post(path(scope), json=data, headers=h)
        assert response.status_code == status
        private(response)
    missing = await client.post(
        f"/api/v1/dividends/events/{uuid4()}/declaration-preview", json=request, headers=headers
    )
    assert missing.status_code == 404
    private(missing)
    client.cookies.clear()
    unauthenticated = await client.post(path(scope), json=request, headers=headers)
    assert unauthenticated.status_code == 401
    private(unauthenticated)
    assert database_snapshot(engine) == before


async def test_missing_stale_and_other_security_sources_are_not_partially_compared(
    client: httpx.AsyncClient, engine: Engine, scope: dict[str, Any]
) -> None:
    first = scope["refs"][0]
    other_security = await create(
        client,
        "securities",
        {
            "exchange_code": "NASDAQ",
            "display_ticker": "OTHER",
            "name": "Synthetic other",
            "quote_currency": "USD",
        },
    )
    other_event = manual(terms=terms(security_id=other_security["id"]))
    with unit_of_work(engine, write=True) as con:
        event_writer.save(
            con,
            UUID(scope["owner"]["id"]),
            other_event,
            at=datetime(2026, 11, 9, 12, tzinfo=UTC),
            request_id=uuid4(),
        )
    before = database_snapshot(engine)
    for pin, expected in (
        ({"observation_id": str(uuid4()), "source_sha256": "a" * 64}, 404),
        ({**first, "source_sha256": "0" * 64}, 409),
    ):
        response = await client.post(
            path(scope),
            json=body(scope, [claim("DECLARED", 1, pin)]),
            headers=version_headers(client, 1),
        )
        assert response.status_code == expected
        private(response)
        assert "claims" not in response.json()
    other_body = {
        "event_id": str(other_event.event_id),
        "revision_id": str(other_event.revision_id),
        "revision_no": 1,
        "claims": [claim("DECLARED", 1, first)],
    }
    response = await client.post(
        f"/api/v1/dividends/events/{other_event.event_id}/declaration-preview",
        json=other_body,
        headers=version_headers(client, 1),
    )
    assert response.status_code == 409
    private(response)
    assert database_snapshot(engine) == before


@pytest.mark.parametrize(
    "case",
    ["duplicate", "bad-hash", "unknown-kind", "missing-kind", "nul-reason", "too-many", "extra"],
)
async def test_malformed_claims_fail_without_echo_or_writes(
    client: httpx.AsyncClient, engine: Engine, scope: dict[str, Any], case: str
) -> None:
    first = claim("DECLARED", 1, scope["refs"][0])
    request = body(scope, [first])
    if case == "duplicate":
        request["claims"] = [first, first]
    elif case == "bad-hash":
        request["claims"][0]["source"]["source_sha256"] = "A" * 64
    elif case == "unknown-kind":
        request["claims"][0]["kind"] = "AS_DECLARED"
    elif case == "missing-kind":
        del request["claims"][0]["kind"]
    elif case == "nul-reason":
        request["claims"][0]["citation"]["reason"] = "Synthetic\x00synthetic-secret"
    elif case == "too-many":
        request["claims"] = [claim("DECLARED", i + 1) for i in range(101)]
    else:
        request["private_extra"] = "synthetic-secret"
    before = database_snapshot(engine)
    response = await client.post(path(scope), json=request, headers=version_headers(client, 1))
    assert response.status_code == 422
    private(response)
    assert database_snapshot(engine) == before


async def test_foreign_owner_cannot_read_another_owners_event_or_source(
    client: httpx.AsyncClient, engine: Engine, scope: dict[str, Any]
) -> None:
    original_path, original_body = (
        path(scope),
        body(scope, [claim("DECLARED", 1, scope["refs"][0])]),
    )
    owner = uuid4()
    other_event = manual(terms=terms(security_id=scope["security"]["id"]))
    with unit_of_work(engine, write=True) as con:
        con.exec_driver_sql(
            "INSERT INTO owners(id,password_hash,password_changed_at,created_at) VALUES (?,?,?,?)",
            (str(owner), "synthetic-owner", stamp(), stamp()),
        )
        token, csrf, _ = issue_session(con, str(owner), "synthetic-other-owner")
        event_writer.save(
            con, owner, other_event, at=datetime(2026, 11, 9, 12, tzinfo=UTC), request_id=uuid4()
        )
    client.cookies.clear()
    client.cookies.set(COOKIE, token)
    client.cookies.set(CSRF_COOKIE, csrf)
    before = database_snapshot(engine)
    foreign_event = await client.post(
        original_path, json=original_body, headers=version_headers(client, 1)
    )
    assert foreign_event.status_code == 404
    private(foreign_event)
    foreign_source_body = {
        **original_body,
        "event_id": str(other_event.event_id),
        "revision_id": str(other_event.revision_id),
    }
    foreign_source = await client.post(
        f"/api/v1/dividends/events/{other_event.event_id}/declaration-preview",
        json=foreign_source_body,
        headers=version_headers(client, 1),
    )
    assert foreign_source.status_code == 404
    private(foreign_source)
    assert database_snapshot(engine) == before


class Rollback(Exception):
    """Roll back only a synthetic reentrant write."""


@pytest.mark.parametrize("phase", ["event", "source"])
@pytest.mark.parametrize("rolled_back", [False, True])
async def test_same_connection_changes_fail_closed_even_when_rolled_back(
    client: httpx.AsyncClient,
    engine: Engine,
    scope: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    rolled_back: bool,
) -> None:
    before = database_snapshot(engine)
    original = events.get if phase == "event" else observations.original_dividend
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
                        (scope["account"]["portfolio_id"],),
                    ).rowcount
                    == 1
                )
                if rolled_back:
                    raise Rollback
        return result

    monkeypatch.setattr(
        events if phase == "event" else observations,
        "get" if phase == "event" else "original_dividend",
        changing,
    )
    response = await client.post(
        path(scope),
        json=body(scope, [claim("DECLARED", 1, scope["refs"][0])]),
        headers=version_headers(client, 1),
    )
    assert response.status_code == 503
    assert response.json()["code"] == "DIVIDEND_DECLARATION_PREVIEW_UNAVAILABLE"
    private(response)
    assert injected == [True]
    assert database_snapshot(engine) == before


async def test_safe_and_absent_citation_urls_remain_distinct(
    client: httpx.AsyncClient, engine: Engine, scope: dict[str, Any]
) -> None:
    first, second = claim("DECLARED", 1), claim("DECLARED", 2)
    first["citation"]["url"] = "https://example.test/dividend"
    second["citation"]["url"] = None
    before = database_snapshot(engine)
    response = await client.post(
        path(scope), json=body(scope, [first, second]), headers=version_headers(client, 1)
    )
    assert response.status_code == 200, response.text
    private(response)
    citations = [item["citation"] for item in response.json()["claims"]]
    assert (citations[0]["url"], citations[0]["url_withheld"]) == (
        "https://example.test/dividend",
        False,
    )
    assert (citations[1]["url"], citations[1]["url_withheld"]) == (None, False)
    assert database_snapshot(engine) == before


async def test_one_hundred_explicit_claims_are_bounded_without_writes(
    client: httpx.AsyncClient, engine: Engine, scope: dict[str, Any]
) -> None:
    claims = [claim("DECLARED", i + 1) for i in range(100)]
    before = database_snapshot(engine)
    response = await client.post(
        path(scope), json=body(scope, claims), headers=version_headers(client, 1)
    )
    assert response.status_code == 200, response.text
    private(response)
    assert len(response.json()["claims"]) == 100
    assert response.json()["state"] == "OWNER_REPORTED_DECLARED"
    assert database_snapshot(engine) == before


@pytest.mark.parametrize(
    "defect", ["state", "scope", "missing-scope", "order", "duplicate", "hash", "url", "withheld"]
)
async def test_response_model_rejects_forged_claims_and_scope(
    client: httpx.AsyncClient, scope: dict[str, Any], defect: str
) -> None:
    claims = [claim("DECLARED", 1, scope["refs"][0]), claim("ESTIMATED", 2, scope["refs"][0])]
    response = await client.post(
        path(scope), json=body(scope, claims), headers=version_headers(client, 1)
    )
    assert response.status_code == 200, response.text
    data = deepcopy(response.json())
    if defect == "state":
        data["state"] = "OWNER_REPORTED_DECLARED"
    elif defect == "scope":
        data["document_verification"] = "VERIFIED"
    elif defect == "missing-scope":
        del data["payment_scope"]
    elif defect == "order":
        data["claims"].reverse()
    elif defect == "duplicate":
        data["claims"][1]["citation"]["id"] = data["claims"][0]["citation"]["id"]
    elif defect == "hash":
        data["claims"][1]["source"]["source_sha256"] = "f" * 64
    elif defect == "url":
        data["claims"][0]["citation"]["url"] = "https://example.test/?private=synthetic-secret"
        data["claims"][0]["citation"]["url_withheld"] = False
    else:
        data["claims"][0]["citation"]["url"] = "https://example.test/safe"
        data["claims"][0]["citation"]["url_withheld"] = True
    with pytest.raises(ValidationError):
        DeclarationPreviewResult.model_validate(data)


@pytest.mark.parametrize("defect", ["event", "revision", "claims", "state", "scope", "payment"])
async def test_substituted_comparison_cannot_change_the_selected_scope(
    client: httpx.AsyncClient,
    engine: Engine,
    scope: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    defect: str,
) -> None:
    original = comparison.assess
    variants: dict[str, dict[str, Any]] = {
        "event": {"event_id": uuid4()},
        "revision": {"revision_id": uuid4()},
        "claims": {"claims": ()},
        "state": {"state": "CONFLICT"},
        "scope": {"scope": "VERIFIED"},
        "payment": {"payment_scope": "ESTABLISHED"},
    }
    changes = variants[defect]
    monkeypatch.setattr(comparison, "assess", lambda value: replace(original(value), **changes))
    before = database_snapshot(engine)
    response = await client.post(
        path(scope), json=body(scope, [claim("DECLARED", 1)]), headers=version_headers(client, 1)
    )
    assert response.status_code == 503
    assert response.json()["code"] == "DIVIDEND_DECLARATION_PREVIEW_UNAVAILABLE"
    private(response)
    assert database_snapshot(engine) == before


@pytest.mark.parametrize("defect", ["id", "citation", "reason", "withheld", "url", "none"])
async def test_substituted_public_citation_cannot_change_selected_input(
    client: httpx.AsyncClient,
    engine: Engine,
    scope: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    defect: str,
) -> None:
    original = observations.public_citation
    substitutions: dict[str, dict[str, Any]] = {
        "id": {"id": uuid4()},
        "citation": {"citation": "Substituted reference"},
        "reason": {"reason": "Substituted description of the cited material."},
        "withheld": {"url_withheld": False},
        "url": {"url": "https://example.test/other", "url_withheld": False},
    }

    def forged(value: Any) -> Any:
        if defect == "none":
            return None
        public = original(value)
        assert public is not None
        return public.model_copy(update=substitutions[defect])

    monkeypatch.setattr(observations, "public_citation", forged)
    before = database_snapshot(engine)
    response = await client.post(
        path(scope), json=body(scope, [claim("DECLARED", 1)]), headers=version_headers(client, 1)
    )
    assert response.status_code == 503
    assert response.json()["code"] == "DIVIDEND_DECLARATION_PREVIEW_UNAVAILABLE"
    private(response)
    assert database_snapshot(engine) == before


@pytest.mark.parametrize("field", ["owner_id", "event_id"])
async def test_inconsistent_retained_event_scope_is_not_returned(
    client: httpx.AsyncClient,
    engine: Engine,
    scope: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    field: str,
) -> None:
    original = events.get

    def forged(con: Connection, *args: Any, **kwargs: Any) -> Any:
        result = original(con, *args, **kwargs)
        assert result is not None
        return replace(result, record=result.record.model_copy(update={field: uuid4()}))

    monkeypatch.setattr(events, "get", forged)
    before = database_snapshot(engine)
    response = await client.post(path(scope), json=body(scope), headers=version_headers(client, 1))
    assert response.status_code == 503
    assert response.json()["code"] == "DIVIDEND_DECLARATION_PREVIEW_UNAVAILABLE"
    private(response)
    assert database_snapshot(engine) == before


async def test_unsupported_database_driver_fails_closed(
    client: httpx.AsyncClient,
    engine: Engine,
    scope: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @contextmanager
    def unsupported(*args: Any, **kwargs: Any) -> Any:
        yield SimpleNamespace(connection=SimpleNamespace(driver_connection=object()))

    monkeypatch.setattr(declaration_routes, "unit_of_work", unsupported)
    before = database_snapshot(engine)
    response = await client.post(path(scope), json=body(scope), headers=version_headers(client, 1))
    assert response.status_code == 503
    assert response.json()["code"] == "DIVIDEND_DECLARATION_PREVIEW_UNAVAILABLE"
    private(response)
    assert database_snapshot(engine) == before


async def test_late_same_connection_write_during_comparison_fails_closed(
    client: httpx.AsyncClient,
    engine: Engine,
    scope: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_get, original_assess = events.get, comparison.assess
    connections: list[Connection] = []

    def capture(con: Connection, *args: Any, **kwargs: Any) -> Any:
        connections.append(con)
        return original_get(con, *args, **kwargs)

    def changing(value: comparison.DeclarationInput) -> comparison.DeclarationAssessment:
        result = original_assess(value)
        assert (
            connections[0]
            .exec_driver_sql(
                "UPDATE portfolios SET data_revision=data_revision+1 WHERE id=?",
                (scope["account"]["portfolio_id"],),
            )
            .rowcount
            == 1
        )
        return result

    monkeypatch.setattr(events, "get", capture)
    monkeypatch.setattr(comparison, "assess", changing)
    before = database_snapshot(engine)
    response = await client.post(
        path(scope), json=body(scope, [claim("DECLARED", 1)]), headers=version_headers(client, 1)
    )
    assert response.status_code == 503
    assert response.json()["code"] == "DIVIDEND_DECLARATION_PREVIEW_UNAVAILABLE"
    private(response)
    assert database_snapshot(engine) == before


async def test_session_is_rechecked_inside_the_read_snapshot(
    client: httpx.AsyncClient,
    engine: Engine,
    scope: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = read_auth
    monkeypatch.setattr(
        declaration_routes,
        "read_auth",
        lambda con, token: replace(original(con, token), session_id=str(uuid4())),
    )
    before = database_snapshot(engine)
    response = await client.post(path(scope), json=body(scope), headers=version_headers(client, 1))
    assert response.status_code == 401
    private(response)
    assert database_snapshot(engine) == before


@pytest.mark.parametrize("phase", ["missing-event", "missing-source"])
async def test_counted_writes_cannot_be_hidden_as_clean_absence(
    client: httpx.AsyncClient,
    engine: Engine,
    scope: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    before = database_snapshot(engine)

    def changing(con: Connection, *args: Any, **kwargs: Any) -> None:
        assert (
            con.exec_driver_sql(
                "UPDATE portfolios SET data_revision=data_revision+1 WHERE id=?",
                (scope["account"]["portfolio_id"],),
            ).rowcount
            == 1
        )
        return None

    if phase == "missing-event":
        monkeypatch.setattr(events, "get", changing)
    else:
        monkeypatch.setattr(observations, "owned_original_dividend", changing)
    response = await client.post(
        path(scope),
        json=body(scope, [claim("DECLARED", 1, scope["refs"][0])]),
        headers=version_headers(client, 1),
    )
    assert response.status_code == 503
    assert response.json()["code"] == "DIVIDEND_DECLARATION_PREVIEW_UNAVAILABLE"
    private(response)
    assert database_snapshot(engine) == before
