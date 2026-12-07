"""Declaration-review writes are audited, replayable and never economic grants."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from threading import Barrier
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import Connection, Engine
from sqlalchemy import event as sqlalchemy_event

import spm_api.dividend_declaration_history as history
import spm_api.dividend_declaration_review_writer as writer
import spm_api.dividend_event_service as events
import spm_api.dividend_event_writer as event_writer
import spm_api.dividend_rejection_service as rejections
import spm_api.dividend_rejection_writer as rejection_writer
import spm_api.observation_service as observations
from spm_api.audit import audit
from spm_api.db import savepoint, unit_of_work
from spm_api.decimal_types import INT64_MAX
from spm_api.dividend_declaration_assessment import DeclarationHistoryError, DeclarationInput
from tests.helpers import database_snapshot
from tests.test_dividend_declaration_preview_api import body, claim
from tests.test_dividend_declaration_preview_api import scope as scope
from tests.test_dividend_event_writer import AT, manual, next_intent, terms
from tests.test_dividend_observation_suggestions_api import selected as selected
from tests.test_dividend_rejection_writer import intent as rejection_intent
from tests.test_provider_persistence import book as book
from tests.test_provider_persistence import fetched
from tests.test_provider_persistence import save as capture_source

pytestmark = pytest.mark.anyio
REASON = "Synthetic reason for this explicit declaration review."
TABLE = "dividend_declaration_reviews"


def proposal(
    scope: dict[str, Any],
    *,
    claims: list[dict[str, Any]] | None = None,
    expected_no: int = 0,
    expected_id: UUID | None = None,
    confirm_empty: bool = False,
) -> Any:
    chosen = claims if claims is not None else [claim("DECLARED", 1, scope["refs"][0])]
    return writer.ReviewIntent(
        id=uuid4(),
        input=DeclarationInput.model_validate(body(scope, chosen)),
        expected_review_no=expected_no,
        expected_head_id=expected_id,
        confirm_empty=confirm_empty,
        reason=REASON,
    )


def save(engine: Engine, scope: dict[str, Any], intent: Any, request: UUID) -> Any:
    with unit_of_work(engine, write=True) as con:
        return writer.save(con, UUID(scope["owner"]["id"]), intent, request_id=request)


def event_audit_time(engine: Engine, scope: dict[str, Any]) -> datetime:
    with unit_of_work(engine) as con:
        value = con.exec_driver_sql(
            "SELECT created_at FROM audit_events WHERE entity_type='dividend_event_revision' "
            "AND entity_id=? AND action='DIVIDEND_EVENT_REVISED'",
            (str(scope["event"].revision_id),),
        ).scalar_one()
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


async def test_first_review_is_atomic_nonfinancial_and_exactly_replayable(
    engine: Engine, scope: dict[str, Any]
) -> None:
    first, request = proposal(scope), uuid4()
    before = database_snapshot(engine)
    result = save(engine, scope, first, request)
    after = database_snapshot(engine)
    assert result.id == first.id and result.input == first.input and result.request_id == request
    assert result.owner_id == UUID(scope["owner"]["id"]) and result.review_no == 1
    assert result.previous_id is None and result.reason == REASON
    assert "synthetic-secret" not in repr(result)
    assert {k: v for k, v in before.items() if k not in {TABLE, "audit_events"}} == {
        k: v for k, v in after.items() if k not in {TABLE, "audit_events"}
    }
    assert len(after[TABLE]) == len(before[TABLE]) + 1
    assert len(after["audit_events"]) == len(before["audit_events"]) + 1
    assert save(engine, scope, first, request) == result
    assert database_snapshot(engine) == after


async def test_later_review_and_event_revision_do_not_rewrite_old_replay(
    engine: Engine, scope: dict[str, Any]
) -> None:
    first, request = proposal(scope), uuid4()
    original = save(engine, scope, first, request)
    second = proposal(
        scope,
        claims=[claim("ESTIMATED", 2, scope["refs"][0])],
        expected_no=1,
        expected_id=first.id,
    )
    newer = save(engine, scope, second, uuid4())
    assert newer.review_no == 2 and newer.previous_id == first.id
    event = scope["event"]
    successor = manual(
        event_id=event.event_id,
        revision_id=uuid4(),
        revision_no=2,
        terms=terms(security_id=scope["security"]["id"], dps="1.1"),
    )
    with unit_of_work(engine, write=True) as con:
        event_writer.save(
            con,
            UUID(scope["owner"]["id"]),
            successor,
            at=original.created_at,
            request_id=uuid4(),
        )
    before = database_snapshot(engine)
    assert save(engine, scope, first, request) == original
    assert database_snapshot(engine) == before
    with pytest.raises(
        writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_CONFLICT$"
    ):
        save(engine, scope, first, uuid4())
    assert database_snapshot(engine) == before


async def test_explicit_empty_review_is_distinct_and_requires_confirmation(
    engine: Engine, scope: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError):
        proposal(scope, claims=[])
    with pytest.raises(ValidationError):
        proposal(scope, confirm_empty=True)
    first = proposal(scope, claims=[], confirm_empty=True)
    result = save(engine, scope, first, uuid4())
    assert result.input.claims == ()
    event = scope["event"]
    with unit_of_work(engine) as con:
        recorded = history.read(
            con, UUID(scope["owner"]["id"]), event.event_id, event.revision_id, 1
        )
        assert recorded is not None and recorded.assessment is not None
        assert (
            recorded.assessment.state == "UNKNOWN" and recorded.history_completeness == "UNVERIFIED"
        )


async def test_stale_head_reused_intent_and_wrong_source_fail_without_writes(
    engine: Engine, scope: dict[str, Any]
) -> None:
    first, request = proposal(scope), uuid4()
    save(engine, scope, first, request)
    before = database_snapshot(engine)
    stale = proposal(scope)
    with pytest.raises(
        writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_VERSION_CONFLICT$"
    ):
        save(engine, scope, stale, uuid4())
    changed = first.model_copy(update={"reason": "Different synthetic reason for this review."})
    with pytest.raises(
        writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_CONFLICT$"
    ):
        save(engine, scope, changed, request)
    wrong_pin = {**scope["refs"][0], "source_sha256": "f" * 64}
    wrong = proposal(
        scope, claims=[claim("DECLARED", 1, wrong_pin)], expected_no=1, expected_id=first.id
    )
    with pytest.raises(
        writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_SOURCE_CHANGED$"
    ):
        save(engine, scope, wrong, uuid4())
    missing_pin = {"observation_id": str(uuid4()), "source_sha256": "f" * 64}
    missing = proposal(
        scope, claims=[claim("DECLARED", 1, missing_pin)], expected_no=1, expected_id=first.id
    )
    with pytest.raises(
        writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_SOURCE_CHANGED$"
    ):
        save(engine, scope, missing, uuid4())
    assert database_snapshot(engine) == before


async def test_duplicate_review_and_request_id_cannot_create_new_intents(
    engine: Engine, scope: dict[str, Any]
) -> None:
    first, request = proposal(scope), uuid4()
    save(engine, scope, first, request)
    second = proposal(scope, expected_no=1, expected_id=first.id)
    before = database_snapshot(engine)
    for value, key in ((second.model_copy(update={"id": first.id}), uuid4()), (second, request)):
        with pytest.raises(
            writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_CONFLICT$"
        ):
            save(engine, scope, value, key)
    assert database_snapshot(engine) == before


async def test_orphan_audit_and_exhausted_review_number_fail_closed(
    engine: Engine, scope: dict[str, Any]
) -> None:
    first = proposal(scope)
    with unit_of_work(engine, write=True) as con:
        audit(
            con,
            scope["owner"]["id"],
            "dividend_declaration_review",
            str(first.id),
            "SYNTHETIC_ORPHAN_AUDIT",
            after={"synthetic": True},
        )
    before = database_snapshot(engine)
    with pytest.raises(
        writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_UNAVAILABLE$"
    ):
        save(engine, scope, first, uuid4())
    exhausted = proposal(scope, expected_no=INT64_MAX, expected_id=uuid4())
    with pytest.raises(
        writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_VERSION_EXHAUSTED$"
    ):
        save(engine, scope, exhausted, uuid4())
    assert database_snapshot(engine) == before


async def test_prior_caller_write_is_not_mistaken_for_reentrant_change(
    engine: Engine, scope: dict[str, Any]
) -> None:
    first = proposal(scope)
    with unit_of_work(engine, write=True) as con:
        con.exec_driver_sql(
            "UPDATE portfolios SET name='Synthetic earlier edit' WHERE owner_id=?",
            (scope["owner"]["id"],),
        )
        recorded = writer.save(con, UUID(scope["owner"]["id"]), first, request_id=uuid4())
        assert recorded.id == first.id
    with unit_of_work(engine) as con:
        assert (
            con.exec_driver_sql(
                "SELECT name FROM portfolios WHERE owner_id=?", (scope["owner"]["id"],)
            ).scalar_one()
            == "Synthetic earlier edit"
        )


@pytest.mark.parametrize("phase", ["historical", "previous", "final"])
async def test_inconsistent_history_result_fails_without_partial_write(
    engine: Engine, scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    first, request = proposal(scope), uuid4()
    if phase != "final":
        save(engine, scope, first, request)
    intent = first
    if phase == "historical":
        second = proposal(scope, expected_no=1, expected_id=first.id)
        save(engine, scope, second, uuid4())
    elif phase == "previous":
        intent = proposal(scope, expected_no=1, expected_id=first.id)
        request = uuid4()
    before = database_snapshot(engine)
    original = history.read
    calls = 0

    def forged(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        result = original(*args, **kwargs)
        if (phase == "previous" and calls == 1) or (phase != "previous" and calls == 2):
            assert result is not None
            return (
                replace(result, selected=None)
                if phase == "previous"
                else replace(result, head_id=uuid4())
            )
        return result

    monkeypatch.setattr(history, "read", forged)
    with (
        unit_of_work(engine, write=True) as con,
        pytest.raises(
            writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_UNAVAILABLE$"
        ),
    ):
        writer.save(con, UUID(scope["owner"]["id"]), intent, request_id=request)
    assert calls == (1 if phase == "previous" else 2)
    assert database_snapshot(engine) == before


@pytest.mark.parametrize("fault", ["missing-event", "foreign-event", "rejection-read"])
async def test_unreliable_current_event_or_rejection_fails_closed(
    engine: Engine, scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    first, owner = proposal(scope), UUID(scope["owner"]["id"])
    before = database_snapshot(engine)
    original = history.read
    installed = False

    def after_history(con: Connection, *args: Any, **kwargs: Any) -> Any:
        nonlocal installed
        result = original(con, *args, **kwargs)
        current = events.get(con, owner, first.input.event_id)
        assert current is not None
        if fault == "missing-event":
            monkeypatch.setattr(events, "get", lambda *a, **kw: None)
        elif fault == "foreign-event":
            foreign = replace(
                current, record=current.record.model_copy(update={"owner_id": uuid4()})
            )
            monkeypatch.setattr(events, "get", lambda *a, **kw: foreign)
        else:

            def broken(*a: Any, **kw: Any) -> None:
                raise rejections.RejectionError("SYNTHETIC_REJECTION_READ_FAILURE")

            monkeypatch.setattr(rejections, "require_clear", broken)
        installed = True
        return result

    monkeypatch.setattr(history, "read", after_history)
    code = (
        "DIVIDEND_DECLARATION_REVIEW_NOT_FOUND"
        if fault == "missing-event"
        else "DIVIDEND_DECLARATION_REVIEW_UNAVAILABLE"
    )
    with (
        unit_of_work(engine, write=True) as con,
        pytest.raises(writer.DeclarationWriteError, match=f"^{code}$"),
    ):
        writer.save(con, owner, first, request_id=uuid4())
    assert installed and database_snapshot(engine) == before


async def test_missing_revision_audit_after_initial_read_fails_closed(
    engine: Engine, scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    first, owner = proposal(scope), UUID(scope["owner"]["id"])
    before = database_snapshot(engine)
    original = writer._current
    redirected = False

    def intercept(
        _con: Any, _cursor: Any, statement: str, parameters: Any, _context: Any, _many: bool
    ) -> tuple[str, Any]:
        nonlocal redirected
        if (
            "SELECT created_at FROM audit_events WHERE entity_type='dividend_event_revision'"
            in statement
        ):
            redirected = True
            return "SELECT NULL AS created_at WHERE 0", ()
        return statement, parameters

    def install(con: Connection, owner_id: UUID, intent: Any) -> Any:
        result = original(con, owner_id, intent)
        sqlalchemy_event.listen(con, "before_cursor_execute", intercept, retval=True)
        return result

    monkeypatch.setattr(writer, "_current", install)
    with unit_of_work(engine, write=True) as con:
        try:
            with pytest.raises(
                writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_UNAVAILABLE$"
            ):
                writer.save(con, owner, first, request_id=uuid4())
        finally:
            sqlalchemy_event.remove(con, "before_cursor_execute", intercept)
    assert redirected and database_snapshot(engine) == before


async def test_failure_after_insert_rolls_back_even_when_caller_catches_it(
    engine: Engine, scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    first = proposal(scope)
    original = history.read
    calls = 0

    def fail_after_write(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise DeclarationHistoryError("DIVIDEND_DECLARATION_HISTORY_UNAVAILABLE")
        return original(*args, **kwargs)

    monkeypatch.setattr(history, "read", fail_after_write)
    before = database_snapshot(engine)
    with (
        unit_of_work(engine, write=True) as con,
        pytest.raises(
            writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_UNAVAILABLE$"
        ),
    ):
        writer.save(con, UUID(scope["owner"]["id"]), first, request_id=uuid4())
    assert calls == 2 and database_snapshot(engine) == before


async def test_same_connection_change_during_audit_rolls_back_every_write(
    engine: Engine, scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    first = proposal(scope)
    changed = False

    def injected(con: Connection, *args: Any, **kwargs: Any) -> None:
        nonlocal changed
        audit(con, *args, **kwargs)
        con.exec_driver_sql(
            "UPDATE portfolios SET name=name WHERE owner_id=?", (scope["owner"]["id"],)
        )
        changed = True

    monkeypatch.setattr(writer, "audit", injected)
    before = database_snapshot(engine)
    with (
        unit_of_work(engine, write=True) as con,
        pytest.raises(
            writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_UNAVAILABLE$"
        ),
    ):
        writer.save(con, UUID(scope["owner"]["id"]), first, request_id=uuid4())
    assert changed and database_snapshot(engine) == before


async def test_same_connection_change_during_owner_check_is_rolled_back(
    engine: Engine, scope: dict[str, Any]
) -> None:
    first, owner = proposal(scope), UUID(scope["owner"]["id"])
    before = database_snapshot(engine)
    injected = False

    def change_owner_scope(
        _conn: Any, cursor: Any, statement: str, _parameters: Any, _context: Any, _many: Any
    ) -> None:
        nonlocal injected
        if not injected and "SELECT 1 FROM owners WHERE id" in statement:
            injected = True
            cursor.execute(
                "UPDATE portfolios SET name='Synthetic injected owner read' WHERE owner_id=?",
                (str(owner),),
            )

    sqlalchemy_event.listen(engine, "before_cursor_execute", change_owner_scope)
    try:
        with (
            unit_of_work(engine, write=True) as con,
            pytest.raises(
                writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_UNAVAILABLE$"
            ),
        ):
            writer.save(con, owner, first, request_id=uuid4())
    finally:
        sqlalchemy_event.remove(engine, "before_cursor_execute", change_owner_scope)
    assert injected and database_snapshot(engine) == before


@pytest.mark.parametrize(
    "phase", ["begin", "release", "replay-release", "rollback", "interrupt-rollback"]
)
async def test_savepoint_boundary_interference_aborts_the_outer_unit(
    engine: Engine, scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    first, owner, request = proposal(scope), UUID(scope["owner"]["id"]), uuid4()
    if phase == "replay-release":
        save(engine, scope, first, request)
    elif phase == "rollback":
        first = proposal(scope, expected_no=1, expected_id=uuid4())
    before = database_snapshot(engine)
    injected = False
    error: str | None = None

    def interfere(
        _con: Any, cursor: Any, statement: str, _parameters: Any, _context: Any, _many: bool
    ) -> None:
        nonlocal injected
        marker = {
            "begin": "SAVEPOINT ",
            "release": "RELEASE SAVEPOINT ",
            "replay-release": "RELEASE SAVEPOINT ",
            "rollback": "ROLLBACK TO SAVEPOINT ",
            "interrupt-rollback": "ROLLBACK TO SAVEPOINT ",
        }[phase]
        if not injected and statement.startswith(marker):
            injected = True
            cursor.execute(
                "UPDATE portfolios SET name='Synthetic savepoint interference' WHERE owner_id=?",
                (str(owner),),
            )

    if phase == "interrupt-rollback":

        def interrupted(*_args: Any, **_kwargs: Any) -> None:
            raise KeyboardInterrupt

        monkeypatch.setattr(writer, "audit", interrupted)
    with unit_of_work(engine, write=True) as con:
        con.exec_driver_sql(
            "UPDATE portfolios SET name='Synthetic earlier caller edit' WHERE owner_id=?",
            (str(owner),),
        )
        sqlalchemy_event.listen(con, "before_cursor_execute", interfere)
        try:
            try:
                writer.save(con, owner, first, request_id=request)
            except writer.DeclarationWriteError as exc:
                error = str(exc)
            except KeyboardInterrupt:
                error = "INTERRUPTED"
            if error is not None:
                assert not con.in_transaction()
        finally:
            sqlalchemy_event.remove(con, "before_cursor_execute", interfere)
    expected = (
        "INTERRUPTED"
        if phase == "interrupt-rollback"
        else "DIVIDEND_DECLARATION_REVIEW_UNAVAILABLE"
    )
    assert injected and error == expected
    assert database_snapshot(engine) == before


async def test_competing_review_heads_only_append_once(
    engine: Engine, scope: dict[str, Any]
) -> None:
    proposals = [proposal(scope), proposal(scope, claims=[claim("ESTIMATED", 2)])]
    barrier = Barrier(2)
    before = database_snapshot(engine)

    def attempt(intent: Any) -> str:
        barrier.wait()
        try:
            save(engine, scope, intent, uuid4())
            return "saved"
        except writer.DeclarationWriteError as exc:
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(attempt, proposals)) == [
            "DIVIDEND_DECLARATION_REVIEW_VERSION_CONFLICT",
            "saved",
        ]
    after = database_snapshot(engine)
    assert len(after[TABLE]) == len(before[TABLE]) + 1
    assert len(after["audit_events"]) == len(before["audit_events"]) + 1
    assert {k: v for k, v in before.items() if k not in {TABLE, "audit_events"}} == {
        k: v for k, v in after.items() if k not in {TABLE, "audit_events"}
    }


async def test_rejection_blocks_new_reviews_but_not_original_replay(
    engine: Engine, scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    first, request = proposal(scope), uuid4()
    recorded = save(engine, scope, first, request)
    rejected_at = recorded.created_at + timedelta(seconds=1)

    def dated_audit(con: Connection, *args: Any, **kwargs: Any) -> None:
        audit(con, *args, **kwargs, at=rejected_at)

    with monkeypatch.context() as patch:
        patch.setattr(rejection_writer, "now", lambda: rejected_at)
        patch.setattr(rejection_writer, "audit", dated_audit)
        with unit_of_work(engine, write=True) as con:
            rejection_writer.save(
                con,
                UUID(scope["owner"]["id"]),
                rejection_intent(scope["event"]),
                request_id=uuid4(),
            )
    before = database_snapshot(engine)
    assert save(engine, scope, first, request) == recorded
    successor = proposal(scope, expected_no=1, expected_id=first.id)
    with pytest.raises(
        writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_REJECTED$"
    ):
        save(engine, scope, successor, uuid4())
    assert database_snapshot(engine) == before


async def test_new_review_cannot_use_superseded_or_withdrawn_revision(
    engine: Engine, scope: dict[str, Any]
) -> None:
    first = proposal(scope)
    withdrawal = next_intent(scope["event"], "WITHDRAW")
    with unit_of_work(engine, write=True) as con:
        event_writer.save(
            con,
            UUID(scope["owner"]["id"]),
            withdrawal,
            at=AT + timedelta(seconds=1),
            request_id=uuid4(),
        )
    before = database_snapshot(engine)
    with pytest.raises(
        writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_VERSION_CONFLICT$"
    ):
        save(engine, scope, first, uuid4())
    withdrawn = first.model_copy(
        update={
            "input": first.input.model_copy(
                update={
                    "revision_id": withdrawal.revision_id,
                    "revision_no": withdrawal.revision_no,
                }
            )
        }
    )
    with pytest.raises(
        writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_WITHDRAWN$"
    ):
        save(engine, scope, withdrawn, uuid4())
    assert database_snapshot(engine) == before


async def test_time_guards_preserve_event_source_and_previous_review_order(
    engine: Engine, scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    first = proposal(scope)
    before = database_snapshot(engine)
    monkeypatch.setattr(writer, "now", lambda: AT - timedelta(seconds=1))
    with pytest.raises(
        writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_TIME_CONFLICT$"
    ):
        save(engine, scope, first, uuid4())
    assert database_snapshot(engine) == before

    event_audit_at = event_audit_time(engine, scope)
    page = await fetched(
        scope, payload=[{"date": "2026-01-23", "unadjustedValue": "9.9", "currency": "USD"}]
    )
    captured = capture_source(
        engine,
        scope,
        page,
        started_at=event_audit_at + timedelta(seconds=10),
        finished_at=event_audit_at + timedelta(seconds=20),
    )
    identifier = UUID(captured.observation_ids[0])
    with unit_of_work(engine) as con:
        source = observations.original_dividend(con, identifier)
        assert source is not None
    pin = {"observation_id": str(identifier), "source_sha256": source.normalized_sha256}
    future = proposal(scope, claims=[claim("DECLARED", 1, pin)])
    before = database_snapshot(engine)
    monkeypatch.setattr(writer, "now", lambda: event_audit_at + timedelta(seconds=15))
    with pytest.raises(
        writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_TIME_CONFLICT$"
    ):
        save(engine, scope, future, uuid4())
    assert database_snapshot(engine) == before
    monkeypatch.setattr(writer, "now", lambda: event_audit_at + timedelta(seconds=30))
    saved = save(engine, scope, first, uuid4())
    before = database_snapshot(engine)
    second = proposal(scope, expected_no=1, expected_id=first.id)
    monkeypatch.setattr(writer, "now", lambda: saved.created_at - timedelta(seconds=1))
    with pytest.raises(
        writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_TIME_CONFLICT$"
    ):
        save(engine, scope, second, uuid4())
    assert database_snapshot(engine) == before


@pytest.mark.parametrize("invalid_time", [None, datetime(2026, 1, 1)])
async def test_invalid_clock_fails_without_audit_or_review(
    engine: Engine, scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch, invalid_time: Any
) -> None:
    first = proposal(scope)
    before = database_snapshot(engine)
    monkeypatch.setattr(writer, "now", lambda: invalid_time)
    with pytest.raises(
        writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_UNAVAILABLE$"
    ):
        save(engine, scope, first, uuid4())
    assert database_snapshot(engine) == before


async def test_scope_and_corrupted_intent_fail_without_writes(
    engine: Engine, scope: dict[str, Any]
) -> None:
    first, owner = proposal(scope), UUID(scope["owner"]["id"])
    before = database_snapshot(engine)
    with unit_of_work(engine, write=True) as con:
        with pytest.raises(
            writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_OWNER_UNAVAILABLE$"
        ):
            writer.save(con, uuid4(), first, request_id=uuid4())
        missing = first.model_copy(
            update={"input": first.input.model_copy(update={"event_id": uuid4()})}
        )
        with pytest.raises(
            writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_NOT_FOUND$"
        ):
            writer.save(con, owner, missing, request_id=uuid4())
        forged = first.model_copy(update={"expected_head_id": uuid4()})
        with pytest.raises(
            writer.DeclarationWriteError, match="^INVALID_DIVIDEND_DECLARATION_WRITE_SCOPE$"
        ):
            writer.save(con, owner, forged, request_id=uuid4())
        empty_without_confirmation = first.model_copy(
            update={"input": first.input.model_copy(update={"claims": ()})}
        )
        with pytest.raises(
            writer.DeclarationWriteError, match="^INVALID_DIVIDEND_DECLARATION_WRITE_SCOPE$"
        ):
            writer.save(con, owner, empty_without_confirmation, request_id=uuid4())
        two = proposal(scope, claims=[claim("DECLARED", 1), claim("ESTIMATED", 2)])
        unsorted = two.model_copy(
            update={
                "input": two.input.model_copy(update={"claims": tuple(reversed(two.input.claims))})
            }
        )
        with pytest.raises(
            writer.DeclarationWriteError, match="^INVALID_DIVIDEND_DECLARATION_WRITE_SCOPE$"
        ):
            writer.save(con, owner, unsorted, request_id=uuid4())
        with pytest.raises(
            writer.DeclarationWriteError, match="^INVALID_DIVIDEND_DECLARATION_WRITE_SCOPE$"
        ):
            writer.save(con, "not-a-uuid", first, request_id=uuid4())  # type: ignore[arg-type]
        with pytest.raises(
            writer.DeclarationWriteError, match="^INVALID_DIVIDEND_DECLARATION_WRITE_SCOPE$"
        ):
            writer.save(con, owner, first, request_id="not-a-uuid")  # type: ignore[arg-type]
    assert database_snapshot(engine) == before


async def test_inactive_owner_cannot_write_or_replay(
    engine: Engine, scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    first, request = proposal(scope), uuid4()
    recorded_at = event_audit_time(engine, scope) + timedelta(seconds=1)
    with monkeypatch.context() as patch:
        patch.setattr(writer, "now", lambda: recorded_at)
        save(engine, scope, first, request)
    with unit_of_work(engine, write=True) as con:
        con.exec_driver_sql("UPDATE owners SET is_active=0 WHERE id=?", (scope["owner"]["id"],))
    before = database_snapshot(engine)
    second = proposal(scope, expected_no=1, expected_id=first.id)
    for intent, key in ((first, request), (second, uuid4())):
        with pytest.raises(
            writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_OWNER_UNAVAILABLE$"
        ):
            save(engine, scope, intent, key)
    assert database_snapshot(engine) == before


async def test_failure_immediately_after_audit_rolls_back_with_caught_error(
    engine: Engine, scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    first = proposal(scope)
    before = database_snapshot(engine)
    called = False

    def fail(con: Connection, *args: Any, **kwargs: Any) -> None:
        nonlocal called
        audit(con, *args, **kwargs)
        called = True
        raise ValueError("Synthetic failure after review audit")

    monkeypatch.setattr(writer, "audit", fail)
    with (
        unit_of_work(engine, write=True) as con,
        pytest.raises(
            writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_UNAVAILABLE$"
        ),
    ):
        writer.save(con, UUID(scope["owner"]["id"]), first, request_id=uuid4())
    assert called and database_snapshot(engine) == before


@pytest.mark.parametrize("phase", ["missing-audit", "insert", "final-owner"])
async def test_final_audit_insert_and_owner_fences_roll_back(
    engine: Engine, scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    first, owner = proposal(scope), UUID(scope["owner"]["id"])
    before = database_snapshot(engine)
    injected = False
    owner_checks = 0

    def fake_audit(con: Connection, *args: Any, **kwargs: Any) -> None:
        nonlocal injected
        injected = True
        con.exec_driver_sql(
            "UPDATE portfolios SET name='Synthetic incorrect audit' WHERE owner_id=?", (str(owner),)
        )

    def intercept(
        _con: Any, cursor: Any, statement: str, parameters: Any, _context: Any, _many: bool
    ) -> tuple[str, Any]:
        nonlocal injected, owner_checks
        if phase == "insert" and statement.startswith("INSERT INTO dividend_declaration_reviews("):
            injected = True
            cursor.execute(
                "UPDATE portfolios SET name='Synthetic insert interference' WHERE owner_id=?",
                (str(owner),),
            )
        if phase == "final-owner" and "SELECT 1 FROM owners WHERE id" in statement:
            owner_checks += 1
            if owner_checks == 4:
                injected = True
                return "SELECT 1 WHERE 0", ()
        return statement, parameters

    if phase == "missing-audit":
        monkeypatch.setattr(writer, "audit", fake_audit)
    with unit_of_work(engine, write=True) as con:
        sqlalchemy_event.listen(con, "before_cursor_execute", intercept, retval=True)
        try:
            with pytest.raises(
                writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_UNAVAILABLE$"
            ):
                writer.save(con, owner, first, request_id=uuid4())
        finally:
            sqlalchemy_event.remove(con, "before_cursor_execute", intercept)
    assert injected and database_snapshot(engine) == before


async def test_corrupted_audit_payload_is_not_committed(
    engine: Engine, scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    first = proposal(scope)
    before = database_snapshot(engine)

    def altered(con: Connection, *args: Any, **kwargs: Any) -> None:
        kwargs["after"] = {"synthetic": "wrong audit digest"}
        audit(con, *args, **kwargs)

    monkeypatch.setattr(writer, "audit", altered)
    with (
        unit_of_work(engine, write=True) as con,
        pytest.raises(
            writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_UNAVAILABLE$"
        ),
    ):
        writer.save(con, UUID(scope["owner"]["id"]), first, request_id=uuid4())
    assert database_snapshot(engine) == before


@pytest.mark.parametrize("phase", ["source", "source-rolled-back", "final-current", "replay"])
async def test_reentrant_writes_at_additional_boundaries_roll_back(
    engine: Engine, scope: dict[str, Any], monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    first, request = proposal(scope), uuid4()
    if phase == "replay":
        save(engine, scope, first, request)
    before = database_snapshot(engine)
    changed = False

    def alter(con: Connection) -> None:
        nonlocal changed
        changed = True

        def change() -> None:
            con.exec_driver_sql(
                "UPDATE portfolios SET name='Synthetic reentrant write' WHERE owner_id=?",
                (scope["owner"]["id"],),
            )

        if phase == "source-rolled-back":
            with pytest.raises(ValueError), savepoint(con):
                change()
                raise ValueError("Synthetic nested rollback")
        else:
            change()

    if phase.startswith("source"):
        original_source = observations.owned_original_dividend

        def inject_source(con: Connection, owner: UUID, identifier: UUID) -> Any:
            result = original_source(con, owner, identifier)
            alter(con)
            return result

        monkeypatch.setattr(observations, "owned_original_dividend", inject_source)
    elif phase == "final-current":
        original_current = writer._current
        calls = 0

        def inject_current(con: Connection, owner: UUID, intent: Any) -> Any:
            nonlocal calls
            calls += 1
            result = original_current(con, owner, intent)
            if calls == 2:
                alter(con)
            return result

        monkeypatch.setattr(writer, "_current", inject_current)
    else:
        original_read = history.read

        def inject_replay(con: Connection, *args: Any, **kwargs: Any) -> Any:
            result = original_read(con, *args, **kwargs)
            alter(con)
            return result

        monkeypatch.setattr(history, "read", inject_replay)
    with (
        unit_of_work(engine, write=True) as con,
        pytest.raises(
            writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_UNAVAILABLE$"
        ),
    ):
        writer.save(con, UUID(scope["owner"]["id"]), first, request_id=request)
    assert changed and database_snapshot(engine) == before


async def test_writer_requires_explicit_write_transaction_and_supported_driver(
    engine: Engine, scope: dict[str, Any]
) -> None:
    first, owner = proposal(scope), UUID(scope["owner"]["id"])
    with (
        unit_of_work(engine) as con,
        pytest.raises(writer.DeclarationWriteError, match="^WRITE_UNIT_OF_WORK_REQUIRED$"),
    ):
        writer.save(con, owner, first, request_id=uuid4())
    fake = SimpleNamespace(
        in_transaction=lambda: True,
        get_execution_options=lambda: {"writer": True},
        connection=SimpleNamespace(driver_connection=object()),
    )
    with pytest.raises(
        writer.DeclarationWriteError, match="^DIVIDEND_DECLARATION_REVIEW_UNAVAILABLE$"
    ):
        writer.save(fake, owner, first, request_id=uuid4())  # type: ignore[arg-type]
