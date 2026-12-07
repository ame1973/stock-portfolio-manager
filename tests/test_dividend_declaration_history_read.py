"""Read-only declaration history must validate original inputs and audited successors."""

from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Connection, Engine
from sqlalchemy import event as sqlalchemy_event

import spm_api.dividend_declaration_history as history
import spm_api.dividend_event_service as events
import spm_api.dividend_event_writer as event_writer
import spm_api.dividend_rejection_service as rejections
import spm_api.observation_service as observations
from spm_api.audit import audit, canonical, digest, stamp
from spm_api.db import savepoint, unit_of_work
from spm_api.dividend_declaration_assessment import (
    DeclarationHistoryError,
    DeclarationInput,
    DeclarationReviewScope,
    select_reviews,
)
from spm_api.errors import ApiError
from tests.helpers import database_snapshot
from tests.provider_evidence_helpers import insert
from tests.test_dividend_declaration_preview_api import body, claim
from tests.test_dividend_declaration_preview_api import scope as scope
from tests.test_dividend_event_writer import manual, terms
from tests.test_dividend_observation_suggestions_api import selected as selected
from tests.test_provider_persistence import book as book
from tests.test_provider_persistence import fetched
from tests.test_provider_persistence import save as capture_source

pytestmark = pytest.mark.anyio
TABLE = "dividend_declaration_reviews"
ACTION = "DIVIDEND_DECLARATION_REVIEW_RECORDED"
REASON = "Synthetic declaration review reason for retained history."
FIELDS = (
    "id",
    "owner_id",
    "event_id",
    "revision_id",
    "revision_no",
    "review_no",
    "previous_id",
    "request_id",
    "input_sha256",
    "created_at",
)


def payload(row: dict[str, Any]) -> dict[str, Any]:
    return {
        **{name: row[name] for name in FIELDS},
        "reason_sha256": digest(canonical(row["reason"])),
        "scope": "OWNER_DECLARATION_REVIEW_ONLY",
    }


def append_review(
    con: Connection,
    scope: dict[str, Any],
    claims: list[dict[str, Any]],
    *,
    previous: dict[str, Any] | None = None,
    fake_input_hash: bool = False,
    fake_audit: bool = False,
) -> dict[str, Any]:
    event = scope["event"]
    wire = canonical(DeclarationInput.model_validate(body(scope, claims)).model_dump(mode="json"))
    source_time = con.exec_driver_sql(
        "SELECT created_at FROM audit_events WHERE entity_type='dividend_event_revision' "
        "AND entity_id=? AND action='DIVIDEND_EVENT_REVISED'",
        (str(event.revision_id),),
    ).scalar_one()
    latest = datetime.fromisoformat(source_time.replace("Z", "+00:00"))
    if previous is not None:
        latest = max(latest, datetime.fromisoformat(previous["created_at"].replace("Z", "+00:00")))
    created = latest
    row = {
        "id": str(uuid4()),
        "owner_id": scope["owner"]["id"],
        "event_id": str(event.event_id),
        "revision_id": str(event.revision_id),
        "revision_no": event.revision_no,
        "review_no": 1 if previous is None else previous["review_no"] + 1,
        "previous_id": None if previous is None else previous["id"],
        "request_id": str(uuid4()),
        "input_json": wire,
        "input_sha256": "a" * 64 if fake_input_hash else digest(wire),
        "reason": REASON,
        "created_at": stamp(created),
    }
    audit(
        con,
        row["owner_id"],
        "dividend_declaration_review",
        row["id"],
        ACTION,
        request_id=row["request_id"],
        before=payload(previous) if previous else None,
        after={"synthetic": "not a matching audit"} if fake_audit else payload(row),
        reason=REASON,
        at=created,
    )
    row["audit_id"] = con.exec_driver_sql(
        "SELECT id FROM audit_events WHERE entity_type='dividend_declaration_review' "
        "AND entity_id=? AND action=?",
        (row["id"], ACTION),
    ).scalar_one()
    insert(con, TABLE, row)
    return row


def read(con: Connection, scope: dict[str, Any], *, review_no: int | None = None) -> Any:
    event = scope["event"]
    return history.read(
        con,
        UUID(scope["owner"]["id"]),
        event.event_id,
        event.revision_id,
        event.revision_no,
        review_no=review_no,
    )


async def test_empty_history_and_foreign_or_missing_scope_are_zero_write(
    engine: Engine, scope: dict[str, Any]
) -> None:
    before = database_snapshot(engine)
    with unit_of_work(engine) as con:
        empty = read(con, scope)
        assert empty is not None and (empty.head_no, empty.selected, empty.assessment) == (
            0,
            None,
            None,
        )
        assert empty.history_completeness == "UNVERIFIED"
        assert empty.authentication_scope == "NOT_ESTABLISHED"
        assert empty.source_link_scope == "NOT_ESTABLISHED"
        assert empty.document_verification == "NOT_ESTABLISHED"
        assert (
            empty.eligibility_scope == "NOT_ESTABLISHED"
            and empty.payment_scope == "NOT_ESTABLISHED"
        )
        event = scope["event"]
        assert history.read(con, uuid4(), event.event_id, event.revision_id, 1) is None
        assert history.read(con, UUID(scope["owner"]["id"]), uuid4(), uuid4(), 1) is None
        assert history.read(con, UUID(scope["owner"]["id"]), event.event_id, uuid4(), 1) is None
    assert database_snapshot(engine) == before


async def test_audited_snapshots_select_latest_and_historical_without_writes(
    engine: Engine, scope: dict[str, Any]
) -> None:
    with unit_of_work(engine, write=True) as con:
        first = append_review(con, scope, [])
        second = append_review(con, scope, [claim("DECLARED", 1, scope["refs"][0])], previous=first)
    before = database_snapshot(engine)
    with unit_of_work(engine) as con:
        latest = read(con, scope)
        assert latest is not None and latest.head_no == 2 and latest.head_id == UUID(second["id"])
        assert latest.selected is not None and latest.selected.id == UUID(second["id"])
        assert (
            latest.assessment is not None and latest.assessment.state == "OWNER_REPORTED_DECLARED"
        )
        original = read(con, scope, review_no=1)
        assert original is not None and original.selected is not None
        assert original.selected.id == UUID(first["id"])
        assert original.assessment is not None and original.assessment.state == "UNKNOWN"
        missing = read(con, scope, review_no=3)
        assert missing is not None and missing.head_no == 2 and missing.selected is None
        assert missing.assessment is None and missing.history_completeness == "UNVERIFIED"
        assert "synthetic-secret" not in repr(latest)
    assert database_snapshot(engine) == before


async def test_later_event_revision_preserves_historical_review_without_automatic_carry(
    engine: Engine, scope: dict[str, Any]
) -> None:
    original = scope["event"]
    with unit_of_work(engine, write=True) as con:
        retained = append_review(con, scope, [claim("DECLARED", 1, scope["refs"][0])])
    successor = manual(
        event_id=original.event_id,
        revision_id=uuid4(),
        revision_no=2,
        terms=terms(security_id=scope["security"]["id"], dps="1.1"),
    )
    with unit_of_work(engine, write=True) as con:
        event_writer.save(
            con,
            UUID(scope["owner"]["id"]),
            successor,
            at=datetime.fromisoformat(retained["created_at"].replace("Z", "+00:00")),
            request_id=uuid4(),
        )
    before = database_snapshot(engine)
    with unit_of_work(engine) as con:
        old = read(con, scope)
        assert (
            old is not None and old.selected is not None and old.selected.id == UUID(retained["id"])
        )
        assert old.assessment is not None and old.assessment.state == "OWNER_REPORTED_DECLARED"
        new = history.read(
            con, UUID(scope["owner"]["id"]), successor.event_id, successor.revision_id, 2
        )
        assert new is not None and new.head_no == 0 and new.selected is None
        assert (
            history.read(
                con, UUID(scope["owner"]["id"]), successor.event_id, original.revision_id, 2
            )
            is None
        )
    assert database_snapshot(engine) == before


async def test_later_rejection_does_not_erase_or_authorize_historical_review(
    engine: Engine, scope: dict[str, Any]
) -> None:
    event, owner = scope["event"], UUID(scope["owner"]["id"])
    with unit_of_work(engine, write=True) as con:
        retained = append_review(con, scope, [claim("DECLARED", 1, scope["refs"][0])])
        reviewed = events.get(con, owner, event.event_id)
        assert reviewed is not None
        created = datetime.fromisoformat(retained["created_at"].replace("Z", "+00:00")) + timedelta(
            seconds=1
        )
        rejected: dict[str, Any] = {
            "id": str(uuid4()),
            "owner_id": str(owner),
            "event_id": str(event.event_id),
            "revision_id": str(event.revision_id),
            "revision_no": event.revision_no,
            "citation": "Synthetic rejection reference",
            "source_url": None,
            "reason": REASON,
            "request_id": str(uuid4()),
            "created_at": stamp(created),
        }
        audit(
            con,
            str(owner),
            "dividend_event_rejection",
            rejected["id"],
            "DIVIDEND_EVENT_REVISION_REJECTED",
            request_id=rejected["request_id"],
            before=rejections._source_values(reviewed),
            after=rejections._payload(rejected),
            reason=REASON,
            at=created,
        )
        rejected["audit_id"] = con.exec_driver_sql(
            "SELECT id FROM audit_events WHERE entity_type='dividend_event_rejection' "
            "AND entity_id=?",
            (rejected["id"],),
        ).scalar_one()
        insert(con, "dividend_event_rejections", rejected)
        assert rejections.history(con, owner, event.event_id)
    before = database_snapshot(engine)
    with unit_of_work(engine) as con:
        result = read(con, scope)
        assert (
            result is not None
            and result.selected is not None
            and result.selected.id == UUID(retained["id"])
        )
        assert (
            result.assessment is not None and result.assessment.state == "OWNER_REPORTED_DECLARED"
        )
        assert result.current_use_scope == "NOT_ESTABLISHED"
    assert database_snapshot(engine) == before


@pytest.mark.parametrize("fault", ["input-digest", "audit-digest", "extra-audit"])
async def test_audited_reader_rejects_false_digests_and_extra_audits(
    engine: Engine, scope: dict[str, Any], fault: str
) -> None:
    with unit_of_work(engine, write=True) as con:
        first = append_review(con, scope, [claim("DECLARED", 1, scope["refs"][0])])
        second = append_review(
            con,
            scope,
            [claim("ESTIMATED", 2)],
            previous=first,
            fake_input_hash=fault == "input-digest",
            fake_audit=fault == "audit-digest",
        )
        if fault == "extra-audit":
            audit(
                con,
                scope["owner"]["id"],
                "dividend_declaration_review",
                second["id"],
                "SYNTHETIC_EXTRA_AUDIT",
                request_id=str(uuid4()),
                after={"synthetic": "unrelated"},
                reason=REASON,
            )
    before = database_snapshot(engine)
    with unit_of_work(engine) as con:
        with pytest.raises(
            DeclarationHistoryError, match="^DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE$"
        ):
            read(con, scope, review_no=1)
        with pytest.raises(
            DeclarationHistoryError, match="^DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE$"
        ):
            read(con, scope, review_no=3)
    assert database_snapshot(engine) == before


@pytest.mark.parametrize("variant", ["binary", "oversized"])
async def test_unreadable_or_oversized_retained_input_fails_without_repair(
    engine: Engine, scope: dict[str, Any], variant: str
) -> None:
    with unit_of_work(engine, write=True) as con:
        append_review(con, scope, [])
    before = database_snapshot(engine)
    changed = False
    names = (
        "id",
        "owner_id",
        "event_id",
        "revision_id",
        "revision_no",
        "review_no",
        "previous_id",
        "request_id",
        "audit_id",
    )
    injected = "CAST(X'00' AS BLOB)" if variant == "binary" else "CAST(zeroblob(2097153) AS TEXT)"
    columns = (
        ",".join(f"review.{name}" for name in names)
        + f",{injected} AS input_json,"
        + ",".join(f"review.{name}" for name in ("input_sha256", "reason", "created_at"))
    )

    def redirect(
        con: Connection, cursor: Any, statement: str, parameters: Any, context: Any, many: bool
    ) -> tuple[str, Any]:
        nonlocal changed
        if "SELECT review.* FROM dividend_declaration_reviews review" in statement:
            changed = True
            return statement.replace("SELECT review.* FROM", f"SELECT {columns} FROM"), parameters
        return statement, parameters

    with unit_of_work(engine) as con:
        sqlalchemy_event.listen(con, "before_cursor_execute", redirect, retval=True)
        try:
            with pytest.raises(
                DeclarationHistoryError, match="^DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE$"
            ):
                read(con, scope)
        finally:
            sqlalchemy_event.remove(con, "before_cursor_execute", redirect)
    assert changed and database_snapshot(engine) == before


async def test_missing_event_audit_after_scope_read_fails_without_mutating_history(
    engine: Engine, scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    before = database_snapshot(engine)
    original = rejections.history
    installed = False

    def redirect(
        con: Connection, cursor: Any, statement: str, parameters: Any, context: Any, many: bool
    ) -> tuple[str, Any]:
        if (
            "SELECT created_at FROM audit_events WHERE entity_type='dividend_event_revision'"
            in statement
        ):
            return "SELECT NULL AS created_at WHERE 0", ()
        return statement, parameters

    def after_rejections(con: Connection, owner: UUID, event_id: UUID) -> Any:
        nonlocal installed
        result = original(con, owner, event_id)
        sqlalchemy_event.listen(con, "before_cursor_execute", redirect, retval=True)
        installed = True
        return result

    monkeypatch.setattr(rejections, "history", after_rejections)
    with unit_of_work(engine) as con:
        try:
            with pytest.raises(
                DeclarationHistoryError, match="^DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE$"
            ):
                read(con, scope)
        finally:
            if installed:
                sqlalchemy_event.remove(con, "before_cursor_execute", redirect)
    assert installed and database_snapshot(engine) == before


async def test_repeated_source_is_checked_once_and_kept_in_each_snapshot(
    engine: Engine, scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    with unit_of_work(engine, write=True) as con:
        first = append_review(con, scope, [claim("DECLARED", 1, scope["refs"][0])])
        append_review(con, scope, [claim("ESTIMATED", 2, scope["refs"][0])], previous=first)
    before = database_snapshot(engine)
    original = observations.owned_original_dividend
    calls: list[UUID] = []

    def counted(con: Connection, owner: UUID, identifier: UUID) -> Any:
        calls.append(identifier)
        return original(con, owner, identifier)

    monkeypatch.setattr(observations, "owned_original_dividend", counted)
    with unit_of_work(engine) as con:
        selected = read(con, scope)
        assert selected is not None and selected.head_no == 2
        assert (
            selected.assessment is not None
            and selected.assessment.state == "OWNER_REPORTED_ESTIMATED"
        )
    assert calls == [UUID(scope["refs"][0]["observation_id"])]
    assert database_snapshot(engine) == before


async def test_source_retrieved_after_review_cannot_rewrite_its_recorded_history(
    engine: Engine, scope: dict[str, Any]
) -> None:
    event = scope["event"]
    with unit_of_work(engine) as con:
        source_time = con.exec_driver_sql(
            "SELECT created_at FROM audit_events WHERE entity_type='dividend_event_revision' "
            "AND entity_id=? AND action='DIVIDEND_EVENT_REVISED'",
            (str(event.revision_id),),
        ).scalar_one()
    recorded_at = datetime.fromisoformat(source_time.replace("Z", "+00:00"))
    page = await fetched(
        scope, payload=[{"date": "2026-01-23", "unadjustedValue": "9.9", "currency": "USD"}]
    )
    captured = capture_source(
        engine,
        scope,
        page,
        started_at=recorded_at + timedelta(seconds=10),
        finished_at=recorded_at + timedelta(seconds=20),
    )
    identifier = UUID(captured.observation_ids[0])
    with unit_of_work(engine) as con:
        original = observations.original_dividend(con, identifier)
        assert original is not None
    pin = {"observation_id": str(identifier), "source_sha256": original.normalized_sha256}
    with unit_of_work(engine, write=True) as con:
        row = append_review(con, scope, [claim("DECLARED", 1, pin)])
        assert datetime.fromisoformat(
            row["created_at"].replace("Z", "+00:00")
        ) < recorded_at + timedelta(seconds=20)
    before = database_snapshot(engine)
    with (
        unit_of_work(engine) as con,
        pytest.raises(DeclarationHistoryError, match="^DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE$"),
    ):
        read(con, scope)
    assert database_snapshot(engine) == before


@pytest.mark.parametrize("case", ["after-review", "missing", "later-malformed"])
async def test_missing_late_or_malformed_owned_sightings_fail_closed(
    engine: Engine, scope: dict[str, Any], case: str
) -> None:
    pin = scope["refs"][0]
    with unit_of_work(engine, write=True) as con:
        row = append_review(con, scope, [claim("DECLARED", 1, pin)])
        retrieved = con.exec_driver_sql(
            "SELECT retrieved_at FROM dividend_observations WHERE id=?", (pin["observation_id"],)
        ).scalar_one()
    later = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00")) + timedelta(seconds=1)
    before = database_snapshot(engine)
    redirected = False

    def redirect(
        con: Connection, cursor: Any, statement: str, parameters: Any, context: Any, many: bool
    ) -> tuple[str, Any]:
        nonlocal redirected
        if "SELECT observation.retrieved_at,run.finished_at" in statement:
            redirected = True
            if case == "missing":
                return "SELECT NULL AS retrieved_at, NULL AS finished_at WHERE 0", ()
            if case == "later-malformed":
                return (
                    "SELECT ? AS retrieved_at, ? AS finished_at UNION ALL SELECT ?, ?",
                    (retrieved, retrieved, retrieved, "synthetic-invalid-time"),
                )
            return "SELECT ? AS retrieved_at, ? AS finished_at", (retrieved, stamp(later))
        return statement, parameters

    with unit_of_work(engine) as con:
        sqlalchemy_event.listen(con, "before_cursor_execute", redirect, retval=True)
        try:
            with pytest.raises(
                DeclarationHistoryError, match="^DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE$"
            ):
                read(con, scope)
        finally:
            sqlalchemy_event.remove(con, "before_cursor_execute", redirect)
    assert redirected and database_snapshot(engine) == before


async def test_later_source_sighting_does_not_invalidate_a_valid_historical_review(
    engine: Engine, scope: dict[str, Any]
) -> None:
    pin = scope["refs"][0]
    with unit_of_work(engine, write=True) as con:
        row = append_review(con, scope, [claim("DECLARED", 1, pin)])
    recorded = datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
    page = await fetched(scope, payload=[{"date": "2026-01-08", "value": "0.6", "currency": "EUR"}])
    later = capture_source(
        engine,
        scope,
        page,
        started_at=recorded + timedelta(seconds=10),
        finished_at=recorded + timedelta(seconds=20),
    )
    assert later.observations_new == 0 and later.observation_ids == (pin["observation_id"],)
    before = database_snapshot(engine)
    with unit_of_work(engine) as con:
        selected = read(con, scope)
        assert selected is not None and selected.assessment is not None
        assert selected.assessment.state == "OWNER_REPORTED_DECLARED"
    assert database_snapshot(engine) == before


async def test_missing_rejection_history_fails_closed_without_writes(
    engine: Engine, scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    before = database_snapshot(engine)
    monkeypatch.setattr(rejections, "history", lambda *_args: None)
    with (
        unit_of_work(engine) as con,
        pytest.raises(DeclarationHistoryError, match="^DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE$"),
    ):
        read(con, scope)
    assert database_snapshot(engine) == before


@pytest.mark.parametrize("fault", ["missing", "different-security", "provider-error"])
async def test_every_selected_original_source_is_revalidated(
    engine: Engine, scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    with unit_of_work(engine, write=True) as con:
        append_review(con, scope, [claim("DECLARED", 1, scope["refs"][0])])
    before = database_snapshot(engine)
    original = observations.owned_original_dividend

    def forged(con: Connection, owner: UUID, identifier: UUID) -> Any:
        if fault == "missing":
            return None
        if fault == "provider-error":
            raise ApiError(503, "SYNTHETIC", "synthetic-private-source-error")
        source = original(con, owner, identifier)
        assert source is not None
        return source.model_copy(update={"security_id": uuid4()})

    monkeypatch.setattr(observations, "owned_original_dividend", forged)
    with (
        unit_of_work(engine) as con,
        pytest.raises(DeclarationHistoryError, match="^DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE$"),
    ):
        read(con, scope)
    assert database_snapshot(engine) == before


@pytest.mark.parametrize(
    "changes",
    [
        {
            "review_scope": DeclarationReviewScope(
                owner_id=uuid4(), event_id=uuid4(), revision_id=uuid4(), revision_no=1
            )
        },
        {"head_no": 0},
        {"head_id": None},
        {"selected": None},
        {"assessment": None},
        {"scope": "VERIFIED"},
        {"history_completeness": "COMPLETE"},
        {"authentication_scope": "ESTABLISHED"},
        {"current_use_scope": "CURRENT"},
        {"source_link_scope": "ESTABLISHED"},
        {"document_verification": "VERIFIED"},
        {"eligibility_scope": "ESTABLISHED"},
        {"payment_scope": "ESTABLISHED"},
    ],
)
async def test_forged_selection_and_authority_labels_are_never_returned(
    engine: Engine, scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any]
) -> None:
    with unit_of_work(engine, write=True) as con:
        append_review(con, scope, [claim("DECLARED", 1, scope["refs"][0])])
    before = database_snapshot(engine)

    def forged(*args: Any, **kwargs: Any) -> Any:
        return replace(select_reviews(*args, **kwargs), **changes)

    monkeypatch.setattr(history, "select_reviews", forged)
    with (
        unit_of_work(engine) as con,
        pytest.raises(DeclarationHistoryError, match="^DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE$"),
    ):
        read(con, scope)
    assert database_snapshot(engine) == before


@pytest.mark.parametrize("rolled_back", [False, True])
async def test_same_connection_changes_during_review_read_fail_closed(
    engine: Engine, scope: dict[str, Any], rolled_back: bool
) -> None:
    with unit_of_work(engine, write=True) as con:
        append_review(con, scope, [claim("DECLARED", 1, scope["refs"][0])])
    before = database_snapshot(engine)
    changed = False

    class RollbackSynthetic(Exception):
        pass

    def inject(
        con: Connection, cursor: Any, statement: str, parameters: Any, context: Any, many: bool
    ) -> None:
        nonlocal changed
        if changed or "FROM dividend_declaration_reviews" not in statement:
            return
        changed = True
        if rolled_back:
            try:
                with savepoint(con):
                    con.exec_driver_sql(
                        "UPDATE portfolios SET name=name WHERE owner_id=?", (scope["owner"]["id"],)
                    )
                    raise RollbackSynthetic
            except RollbackSynthetic:
                pass
        else:
            con.exec_driver_sql(
                "UPDATE portfolios SET name=name WHERE owner_id=?", (scope["owner"]["id"],)
            )

    with (
        pytest.raises(DeclarationHistoryError, match="^DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE$"),
        unit_of_work(engine, write=True) as con,
    ):
        sqlalchemy_event.listen(con, "after_cursor_execute", inject)
        try:
            read(con, scope)
        finally:
            sqlalchemy_event.remove(con, "after_cursor_execute", inject)
    assert changed and database_snapshot(engine) == before


@pytest.mark.parametrize("phase", ["source", "selection"])
async def test_late_same_connection_write_is_detected_before_return(
    engine: Engine, scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    with unit_of_work(engine, write=True) as con:
        append_review(con, scope, [claim("DECLARED", 1, scope["refs"][0])])
    before = database_snapshot(engine)
    original_source = observations.owned_original_dividend
    changed = False
    with (
        pytest.raises(DeclarationHistoryError, match="^DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE$"),
        unit_of_work(engine, write=True) as con,
    ):

        def mark_change() -> None:
            nonlocal changed
            changed = True
            con.exec_driver_sql(
                "UPDATE portfolios SET name=name WHERE owner_id=?", (scope["owner"]["id"],)
            )

        if phase == "source":

            def source_with_write(connection: Connection, owner: UUID, identifier: UUID) -> Any:
                source = original_source(connection, owner, identifier)
                mark_change()
                return source

            monkeypatch.setattr(observations, "owned_original_dividend", source_with_write)
        else:

            def selection_with_write(*args: Any, **kwargs: Any) -> Any:
                result = select_reviews(*args, **kwargs)
                mark_change()
                return result

            monkeypatch.setattr(history, "select_reviews", selection_with_write)
        read(con, scope)
    assert changed and database_snapshot(engine) == before


@pytest.mark.parametrize("case", ["missing-event", "wrong-revision"])
async def test_same_connection_write_also_invalidates_clean_absence(
    engine: Engine, scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    before = database_snapshot(engine)
    original = events.get
    changed = False

    def inject(con: Connection, *args: Any, **kwargs: Any) -> Any:
        nonlocal changed
        result = original(con, *args, **kwargs)
        if not changed:
            changed = True
            con.exec_driver_sql(
                "UPDATE portfolios SET name=name WHERE owner_id=?", (scope["owner"]["id"],)
            )
        return result

    monkeypatch.setattr(events, "get", inject)
    event = scope["event"]
    with (
        pytest.raises(DeclarationHistoryError, match="^DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE$"),
        unit_of_work(engine, write=True) as con,
    ):
        history.read(
            con,
            UUID(scope["owner"]["id"]),
            uuid4() if case == "missing-event" else event.event_id,
            uuid4(),
            1,
        )
    assert changed and database_snapshot(engine) == before


async def test_earlier_unrelated_write_is_not_mistaken_for_reentrant_mutation(
    engine: Engine, scope: dict[str, Any]
) -> None:
    before = database_snapshot(engine)

    class RollbackSynthetic(Exception):
        pass

    with pytest.raises(RollbackSynthetic), unit_of_work(engine, write=True) as con:
        con.exec_driver_sql(
            "UPDATE portfolios SET name=name WHERE owner_id=?", (scope["owner"]["id"],)
        )
        result = read(con, scope)
        assert result is not None and result.head_no == 0
        raise RollbackSynthetic
    assert database_snapshot(engine) == before


async def test_invalid_scope_and_unsupported_driver_have_fixed_errors(
    engine: Engine, scope: dict[str, Any]
) -> None:
    event, owner = scope["event"], UUID(scope["owner"]["id"])
    with (
        engine.connect() as con,
        pytest.raises(
            DeclarationHistoryError, match="^INVALID_DIVIDEND_DECLARATION_HISTORY_SCOPE$"
        ),
    ):
        history.read(con, owner, event.event_id, event.revision_id, 1)
    fake = SimpleNamespace(
        in_transaction=lambda: True, connection=SimpleNamespace(driver_connection=object())
    )
    with pytest.raises(DeclarationHistoryError, match="^DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE$"):
        history.read(fake, owner, event.event_id, event.revision_id, 1)  # type: ignore[arg-type]
    with (
        unit_of_work(engine) as con,
        pytest.raises(
            DeclarationHistoryError, match="^INVALID_DIVIDEND_DECLARATION_HISTORY_SCOPE$"
        ),
    ):
        history.read(con, owner, event.event_id, event.revision_id, 1, review_no=True)
