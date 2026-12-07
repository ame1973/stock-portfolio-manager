"""Private recorded declaration reviews expose selected history without financial authority."""

from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import Connection, Engine

import spm_api.dividend_declaration_assessment as comparison
import spm_api.dividend_declaration_history as history
import spm_api.dividend_declaration_history_routes as routes
import spm_api.dividend_event_service as events
import spm_api.dividend_event_writer as event_writer
import spm_api.dividend_rejection_writer as rejection_writer
import spm_api.observation_service as observations
from spm_api.audit import audit, stamp
from spm_api.db import savepoint, unit_of_work
from spm_api.dividend_declaration_history_models import RecordedDeclarationSelection
from spm_api.providers.configuration import ProviderConfigurationStore
from spm_api.providers.http import ProviderHTTP
from spm_api.security import COOKIE, issue_session, read_auth
from tests.helpers import database_snapshot
from tests.test_dividend_declaration_history_read import append_review
from tests.test_dividend_declaration_preview_api import claim, private
from tests.test_dividend_declaration_preview_api import scope as scope
from tests.test_dividend_event_writer import manual, terms
from tests.test_dividend_observation_suggestions_api import selected as selected
from tests.test_dividend_rejection_writer import intent as rejection_intent
from tests.test_provider_persistence import book as book

pytestmark = pytest.mark.anyio


def path(scope: dict[str, Any]) -> str:
    return f"/api/v1/dividends/events/{scope['event'].event_id}/declaration-reviews"


def query(scope: dict[str, Any], **changes: Any) -> dict[str, Any]:
    event = scope["event"]
    return {"revision_id": str(event.revision_id), "revision_no": str(event.revision_no), **changes}


def safe(response: httpx.Response) -> None:
    private(response)
    assert "etag" not in response.headers
    if response.is_success:
        assert all(
            field not in response.text for field in ('"owner_id"', '"request_id"', '"audit_id"')
        )


def assert_scope(value: dict[str, Any], scope: dict[str, Any]) -> None:
    event = scope["event"]
    assert (value["event_id"], value["revision_id"], value["revision_no"]) == (
        str(event.event_id),
        str(event.revision_id),
        event.revision_no,
    )
    assert value["security_id"] == scope["security"]["id"]
    assert value["scope"] == "OWNER_RECORDED_DECLARATION_REVIEWS_ONLY"
    assert value["history_completeness"] == "UNVERIFIED"
    assert value["historical_authentication_scope"] == "NOT_ESTABLISHED"
    assert value["current_use_scope"] == "NOT_ESTABLISHED"
    assert value["source_link_scope"] == "NOT_ESTABLISHED"
    assert value["document_verification"] == "NOT_ESTABLISHED"
    assert value["eligibility_scope"] == "NOT_ESTABLISHED"
    assert value["payment_scope"] == "NOT_ESTABLISHED"


async def test_absent_review_is_distinct_from_unknown_and_never_cached(
    client: httpx.AsyncClient, engine: Engine, scope: dict[str, Any]
) -> None:
    before = database_snapshot(engine)
    response = await client.get(path(scope), params=query(scope))
    assert response.status_code == 200, response.text
    safe(response)
    value = response.json()
    assert_scope(value, scope)
    assert (value["head_no"], value["head_id"], value["selected"]) == ("0", None, None)
    missing = await client.get(path(scope), params=query(scope, review_no="1"))
    assert missing.status_code == 200 and missing.json() == value
    safe(missing)
    assert database_snapshot(engine) == before


async def test_selected_and_historical_reviews_redact_urls_and_keep_exact_head(
    client: httpx.AsyncClient, engine: Engine, scope: dict[str, Any]
) -> None:
    selected = claim("DECLARED", 1, scope["refs"][0])
    with unit_of_work(engine, write=True) as con:
        first = append_review(con, scope, [selected])
        second = append_review(con, scope, [], previous=first)
    before = database_snapshot(engine)
    latest = await client.get(path(scope), params=query(scope))
    assert latest.status_code == 200, latest.text
    safe(latest)
    value = latest.json()
    assert_scope(value, scope)
    assert (value["head_no"], value["head_id"]) == ("2", second["id"])
    record = value["selected"]
    assert (record["id"], record["review_no"], record["previous_id"]) == (
        second["id"],
        "2",
        first["id"],
    )
    assert record["assessment"]["state"] == "UNKNOWN"
    assert record["assessment"]["claims"] == []
    prior = await client.get(path(scope), params=query(scope, review_no="1"))
    assert prior.status_code == 200, prior.text
    safe(prior)
    historic = prior.json()
    assert_scope(historic, scope)
    assert (historic["head_no"], historic["head_id"]) == ("2", second["id"])
    original = historic["selected"]
    assert (original["id"], original["review_no"], original["previous_id"]) == (
        first["id"],
        "1",
        None,
    )
    assessment = original["assessment"]
    assert assessment["state"] == "OWNER_REPORTED_DECLARED"
    assert assessment["scope"] == "CITED_INPUT_ONLY"
    assert assessment["source_visibility_scope"] == "OWNER_VISIBLE_V1_WHEN_PINNED"
    assert assessment["claims"][0]["source"] == scope["refs"][0]
    assert assessment["claims"][0]["citation"]["url"] is None
    assert assessment["claims"][0]["citation"]["url_withheld"] is True
    absent = await client.get(path(scope), params=query(scope, review_no="3"))
    assert absent.status_code == 200 and absent.json()["selected"] is None
    assert (absent.json()["head_no"], absent.json()["head_id"]) == ("2", second["id"])
    safe(absent)
    maximum = await client.get(path(scope), params=query(scope, review_no="9223372036854775807"))
    assert maximum.status_code == 200 and maximum.json()["selected"] is None
    assert (maximum.json()["head_no"], maximum.json()["head_id"]) == ("2", second["id"])
    safe(maximum)
    assert database_snapshot(engine) == before


async def test_one_hundred_citations_are_returned_in_exact_order_without_network_or_writes(
    client: httpx.AsyncClient,
    engine: Engine,
    scope: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claims = [claim("DECLARED", number) for number in range(100, 0, -1)]
    with unit_of_work(engine, write=True) as con:
        append_review(con, scope, claims)
    before = database_snapshot(engine)

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("A recorded history read must not contact providers")

    monkeypatch.setattr(ProviderConfigurationStore, "load", forbidden)
    monkeypatch.setattr(ProviderHTTP, "__init__", forbidden)
    response = await client.get(path(scope), params=query(scope))
    assert response.status_code == 200, response.text
    safe(response)
    items = response.json()["selected"]["assessment"]["claims"]
    ids = [item["citation"]["id"] for item in items]
    assert len(ids) == 100 and ids == sorted(ids) and len(set(ids)) == 100
    assert all(
        item["citation"]["url"] is None and item["citation"]["url_withheld"] for item in items
    )
    assert database_snapshot(engine) == before


async def test_later_event_revision_does_not_carry_forward_a_recorded_review(
    client: httpx.AsyncClient,
    engine: Engine,
    scope: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = scope["event"]
    with unit_of_work(engine, write=True) as con:
        first = append_review(con, scope, [claim("DECLARED", 1, scope["refs"][0])])
    successor = manual(
        event_id=old.event_id,
        revision_id=uuid4(),
        revision_no=2,
        terms=terms(security_id=scope["security"]["id"], dps="1.1"),
    )
    at = datetime.fromisoformat(first["created_at"].replace("Z", "+00:00")) + timedelta(seconds=1)

    def dated_audit(con: Connection, *args: Any, **kwargs: Any) -> None:
        kwargs["at"] = at
        audit(con, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(event_writer, "audit", dated_audit)
        with unit_of_work(engine, write=True) as con:
            event_writer.save(con, UUID(scope["owner"]["id"]), successor, at=at, request_id=uuid4())
    before = database_snapshot(engine)
    historical = await client.get(path(scope), params=query(scope))
    assert historical.status_code == 200, historical.text
    safe(historical)
    assert historical.json()["selected"]["id"] == first["id"]
    current = await client.get(
        path(scope), params=query(scope, revision_id=str(successor.revision_id), revision_no="2")
    )
    assert current.status_code == 200, current.text
    safe(current)
    assert (current.json()["head_no"], current.json()["head_id"], current.json()["selected"]) == (
        "0",
        None,
        None,
    )
    assert database_snapshot(engine) == before


async def test_later_rejection_does_not_rewrite_or_authorize_historical_review(
    client: httpx.AsyncClient,
    engine: Engine,
    scope: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with unit_of_work(engine, write=True) as con:
        first = append_review(con, scope, [claim("DECLARED", 1, scope["refs"][0])])
    at = datetime.fromisoformat(first["created_at"].replace("Z", "+00:00")) + timedelta(seconds=1)

    def dated_audit(con: Connection, *args: Any, **kwargs: Any) -> None:
        kwargs["at"] = at
        audit(con, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(rejection_writer, "now", lambda: at)
        patch.setattr(rejection_writer, "audit", dated_audit)
        with unit_of_work(engine, write=True) as con:
            rejection_writer.save(
                con,
                UUID(scope["owner"]["id"]),
                rejection_intent(scope["event"]),
                request_id=uuid4(),
            )
    before = database_snapshot(engine)
    response = await client.get(path(scope), params=query(scope))
    assert response.status_code == 200, response.text
    safe(response)
    assert_scope(response.json(), scope)
    assert response.json()["selected"]["id"] == first["id"]
    assert response.json()["selected"]["assessment"]["state"] == "OWNER_REPORTED_DECLARED"
    assert database_snapshot(engine) == before


async def test_foreign_and_missing_event_revision_never_disclose_history(
    client: httpx.AsyncClient, engine: Engine, scope: dict[str, Any]
) -> None:
    before = database_snapshot(engine)
    for url, args in (
        (path(scope), query(scope, revision_id=str(uuid4()))),
        (f"/api/v1/dividends/events/{uuid4()}/declaration-reviews", query(scope)),
    ):
        response = await client.get(url, params=args)
        assert response.status_code == 404
        safe(response)
    assert database_snapshot(engine) == before
    owner = uuid4()
    with unit_of_work(engine, write=True) as con:
        con.exec_driver_sql(
            "INSERT INTO owners(id,password_hash,password_changed_at,created_at) VALUES (?,?,?,?)",
            (str(owner), "synthetic-owner", stamp(), stamp()),
        )
        token, _, _ = issue_session(con, str(owner), "synthetic-other-owner")
    client.cookies.clear()
    client.cookies.set(COOKIE, token)
    before = database_snapshot(engine)
    foreign = await client.get(path(scope), params=query(scope))
    assert foreign.status_code == 404
    safe(foreign)
    assert database_snapshot(engine) == before
    client.cookies.clear()
    unauthenticated = await client.get(path(scope), params=query(scope))
    assert unauthenticated.status_code == 401
    safe(unauthenticated)
    assert database_snapshot(engine) == before


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("review_no", "0"),
        ("review_no", "01"),
        ("review_no", "-1"),
        ("review_no", "9223372036854775808"),
        ("review_no", "9" * 100),
        ("review_no", "１"),
        ("revision_no", "0"),
        ("revision_no", "2147483648"),
        ("revision_id", "not-a-uuid"),
    ],
)
async def test_invalid_revision_or_review_selector_is_a_private_validation_error(
    client: httpx.AsyncClient, engine: Engine, scope: dict[str, Any], name: str, value: str
) -> None:
    before = database_snapshot(engine)
    response = await client.get(path(scope), params=query(scope, **{name: value}))
    assert response.status_code == 422
    safe(response)
    assert database_snapshot(engine) == before


async def test_corrupt_successor_invalidates_a_historical_selection_without_repair(
    client: httpx.AsyncClient, engine: Engine, scope: dict[str, Any]
) -> None:
    with unit_of_work(engine, write=True) as con:
        first = append_review(con, scope, [claim("DECLARED", 1, scope["refs"][0])])
        append_review(con, scope, [claim("ESTIMATED", 2)], previous=first, fake_audit=True)
    before = database_snapshot(engine)
    response = await client.get(path(scope), params=query(scope, review_no="1"))
    assert response.status_code == 503
    assert response.json()["code"] == "DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE"
    safe(response)
    assert database_snapshot(engine) == before


@pytest.mark.parametrize(
    "defect",
    [
        "head-ordinal",
        "head-number",
        "head-empty",
        "head-id",
        "selected-zero",
        "previous",
        "scope",
        "assessment-state",
        "url",
        "withheld",
    ],
)
async def test_public_selection_rejects_forged_metadata_or_private_urls(
    client: httpx.AsyncClient, engine: Engine, scope: dict[str, Any], defect: str
) -> None:
    with unit_of_work(engine, write=True) as con:
        append_review(con, scope, [claim("DECLARED", 1, scope["refs"][0])])
    response = await client.get(path(scope), params=query(scope))
    assert response.status_code == 200, response.text
    value = deepcopy(response.json())
    if defect == "head-ordinal":
        value["head_no"] = "01"
    elif defect == "head-number":
        value["head_no"] = 1
    elif defect == "head-empty":
        value["head_no"] = "0"
    elif defect == "head-id":
        value["head_id"] = str(uuid4())
    elif defect == "selected-zero":
        value["selected"]["review_no"] = "0"
    elif defect == "previous":
        value["selected"]["previous_id"] = str(uuid4())
    elif defect == "scope":
        value["historical_authentication_scope"] = "VERIFIED"
    elif defect == "assessment-state":
        value["selected"]["assessment"]["state"] = "OWNER_REPORTED_ESTIMATED"
    elif defect == "url":
        citation = value["selected"]["assessment"]["claims"][0]["citation"]
        citation["url"] = "https://example.test/document?private=synthetic-secret"
        citation["url_withheld"] = False
    else:
        citation = value["selected"]["assessment"]["claims"][0]["citation"]
        citation["url"] = "https://example.test/safe"
        citation["url_withheld"] = True
    with pytest.raises(ValidationError):
        RecordedDeclarationSelection.model_validate(value)


@pytest.mark.parametrize(
    "defect", ["scope", "attribution", "missing-selection", "head-id", "missing-assessment"]
)
async def test_forged_internal_selection_is_not_exposed(
    client: httpx.AsyncClient,
    engine: Engine,
    scope: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    defect: str,
) -> None:
    with unit_of_work(engine, write=True) as con:
        append_review(con, scope, [claim("DECLARED", 1, scope["refs"][0])])
    before = database_snapshot(engine)
    original = history.read
    calls = 0

    def forged(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        result = original(*args, **kwargs)
        assert result is not None
        if defect == "missing-assessment":
            monkeypatch.setattr(comparison, "assess", lambda _value: None)
        changes: dict[str, dict[str, Any]] = {
            "scope": {"scope": "FORGED"},
            "attribution": {"authentication_scope": "VERIFIED"},
            "missing-selection": {"selected": None, "assessment": None},
            "head-id": {"head_id": str(result.head_id)},
            "missing-assessment": {"assessment": None},
        }
        return replace(result, **changes[defect])

    monkeypatch.setattr(history, "read", forged)
    response = await client.get(path(scope), params=query(scope))
    assert response.status_code == 503
    assert response.json()["code"] == "DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE"
    safe(response)
    assert calls == 1 and database_snapshot(engine) == before


async def test_substituted_public_citation_is_not_exposed(
    client: httpx.AsyncClient,
    engine: Engine,
    scope: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with unit_of_work(engine, write=True) as con:
        append_review(con, scope, [claim("DECLARED", 1, scope["refs"][0])])
    before = database_snapshot(engine)
    original = observations.public_citation
    substituted = False

    def forged(value: Any) -> Any:
        nonlocal substituted
        public = original(value)
        if public is None:
            return None
        substituted = True
        return public.model_copy(
            update={"url": "https://example.test/other", "url_withheld": False}
        )

    monkeypatch.setattr(observations, "public_citation", forged)
    response = await client.get(path(scope), params=query(scope))
    assert response.status_code == 503
    assert response.json()["code"] == "DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE"
    safe(response)
    assert substituted and database_snapshot(engine) == before


@pytest.mark.parametrize("phase", ["initial", "final"])
async def test_session_identity_is_rechecked_in_the_read_snapshot(
    client: httpx.AsyncClient,
    engine: Engine,
    scope: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
) -> None:
    before = database_snapshot(engine)
    original = read_auth
    calls = 0

    def changed(con: Connection, token: str | None) -> Any:
        nonlocal calls
        calls += 1
        auth = original(con, token)
        target = 1 if phase == "initial" else 2
        return replace(auth, session_id=str(uuid4())) if calls == target else auth

    monkeypatch.setattr(routes, "read_auth", changed)
    response = await client.get(path(scope), params=query(scope))
    assert response.status_code == 401
    safe(response)
    assert calls == (1 if phase == "initial" else 2) and database_snapshot(engine) == before


async def test_unsupported_database_driver_fails_closed(
    client: httpx.AsyncClient,
    engine: Engine,
    scope: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @contextmanager
    def unsupported(*args: Any, **kwargs: Any) -> Any:
        yield SimpleNamespace(connection=SimpleNamespace(driver_connection=object()))

    monkeypatch.setattr(routes, "unit_of_work", unsupported)
    before = database_snapshot(engine)
    response = await client.get(path(scope), params=query(scope))
    assert response.status_code == 503
    assert response.json()["code"] == "DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE"
    safe(response)
    assert database_snapshot(engine) == before


@pytest.mark.parametrize("fault", ["missing", "foreign"])
async def test_changed_event_scope_after_history_read_fails_closed(
    client: httpx.AsyncClient,
    engine: Engine,
    scope: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    before = database_snapshot(engine)
    original_history, original_event = history.read, events.get
    installed = False

    def after_history(con: Connection, *args: Any, **kwargs: Any) -> Any:
        nonlocal installed
        result = original_history(con, *args, **kwargs)

        def forged(*event_args: Any, **event_kwargs: Any) -> Any:
            current = original_event(*event_args, **event_kwargs)
            assert current is not None
            if fault == "missing":
                return None
            return replace(current, record=current.record.model_copy(update={"owner_id": uuid4()}))

        monkeypatch.setattr(events, "get", forged)
        installed = True
        return result

    monkeypatch.setattr(history, "read", after_history)
    response = await client.get(path(scope), params=query(scope))
    assert response.status_code == 503
    assert response.json()["code"] == "DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE"
    safe(response)
    assert installed and database_snapshot(engine) == before


async def test_late_change_during_public_citation_conversion_fails_closed(
    client: httpx.AsyncClient,
    engine: Engine,
    scope: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with unit_of_work(engine, write=True) as con:
        append_review(con, scope, [claim("DECLARED", 1)])
    before = database_snapshot(engine)
    original_history, original_citation = history.read, observations.public_citation
    connections: list[Connection] = []
    changed = False

    def capture(con: Connection, *args: Any, **kwargs: Any) -> Any:
        result = original_history(con, *args, **kwargs)
        connections.append(con)
        return result

    def alter(value: Any) -> Any:
        nonlocal changed
        result = original_citation(value)
        if value is not None:
            connections[0].exec_driver_sql(
                "UPDATE portfolios SET data_revision=data_revision+1 WHERE id=?",
                (scope["account"]["portfolio_id"],),
            )
            changed = True
        return result

    monkeypatch.setattr(history, "read", capture)
    monkeypatch.setattr(observations, "public_citation", alter)
    response = await client.get(path(scope), params=query(scope))
    assert response.status_code == 503
    assert response.json()["code"] == "DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE"
    safe(response)
    assert changed and database_snapshot(engine) == before


class RolledBack(Exception):
    """Abort only the synthetic nested write."""


@pytest.mark.parametrize("rolled_back", [False, True])
async def test_same_connection_changes_after_history_read_fail_closed(
    client: httpx.AsyncClient,
    engine: Engine,
    scope: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    rolled_back: bool,
) -> None:
    before = database_snapshot(engine)
    original = history.read
    calls = 0

    def altered(con: Connection, *args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        result = original(con, *args, **kwargs)
        calls += 1
        context = pytest.raises(RolledBack) if rolled_back else nullcontext()
        with context, savepoint(con):
            con.exec_driver_sql(
                "UPDATE portfolios SET data_revision=data_revision+1 WHERE id=?",
                (scope["account"]["portfolio_id"],),
            )
            if rolled_back:
                raise RolledBack
        return result

    monkeypatch.setattr(history, "read", altered)
    response = await client.get(path(scope), params=query(scope))
    assert response.status_code == 503
    assert response.json()["code"] == "DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE"
    safe(response)
    assert calls == 1 and database_snapshot(engine) == before
