"""Independent declaration-review storage must not relax financial history guards."""

import json
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from threading import Barrier
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic import command
from sqlalchemy import Connection, Engine
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy.exc import IntegrityError

from spm_api.audit import audit, canonical, digest, stamp
from spm_api.cli import migrate
from spm_api.config import Settings
from spm_api.db import migration_config, schema_head, unit_of_work
from tests.helpers import database_snapshot
from tests.provider_evidence_helpers import insert, seed_evidence
from tests.test_action_opening_migration import schema
from tests.test_dividend_event_migration import OTHER, OWNER, REASON
from tests.test_dividend_event_migration import old_engine as old_engine
from tests.test_dividend_event_migration import source as source
from tests.test_dividend_event_writer import manual, next_intent, submit, terms
from tests.test_schedule_migration import upgrade_to

PREVIOUS = "0031_dividend_rebuild"
HEAD = "0032_declaration_reviews"
TABLE = "dividend_declaration_reviews"
MIGRATION_ACTION = "MIGRATE_DIVIDEND_DECLARATION_REVIEWS"
REVIEW_ACTION = "DIVIDEND_DECLARATION_REVIEW_RECORDED"
AT = datetime(2026, 11, 9, 12, tzinfo=UTC)


@pytest.fixture
def previous_engine(old_engine: Engine) -> Iterator[Engine]:
    upgrade_to(old_engine, PREVIOUS)
    yield old_engine


@pytest.fixture
def event(engine: Engine, source: dict[str, Any]) -> Any:
    intent = manual()
    submit(engine, intent, at=AT)
    return intent


def cited(kind: str = "DECLARED") -> dict[str, Any]:
    return {
        "kind": kind,
        "citation": {
            "id": str(uuid4()),
            "citation": "Synthetic document reference",
            "reason": "Synthetic cited interpretation for testing.",
            "url": "https://example.test/document?private=synthetic-secret",
        },
        "source": None,
    }


def values(
    con: Connection,
    event: Any,
    *,
    previous: dict[str, Any] | None = None,
    claims: list[dict[str, Any]] | None = None,
    created_at: datetime | None = None,
) -> dict[str, Any]:
    identifier, request = str(uuid4()), str(uuid4())
    number = 1 if previous is None else previous["review_no"] + 1
    source_stamp = con.exec_driver_sql(
        "SELECT created_at FROM audit_events WHERE entity_type='dividend_event_revision' "
        "AND entity_id=? AND action='DIVIDEND_EVENT_REVISED'",
        (str(event.revision_id),),
    ).scalar_one()
    created = created_at or max(
        AT, datetime.fromisoformat(source_stamp.replace("Z", "+00:00"))
    ) + timedelta(seconds=number)
    body = canonical(
        {
            "event_id": str(event.event_id),
            "revision_id": str(event.revision_id),
            "revision_no": event.revision_no,
            "claims": [] if claims is None else claims,
        }
    )
    audit(
        con,
        str(OWNER),
        "dividend_declaration_review",
        identifier,
        REVIEW_ACTION,
        request_id=request,
        before={"synthetic": "prior review"} if previous else None,
        after={"synthetic": "unverified cited interpretation"},
        reason=REASON,
        at=created,
    )
    audit_id = con.exec_driver_sql(
        "SELECT id FROM audit_events WHERE entity_type='dividend_declaration_review' "
        "AND entity_id=? AND action=?",
        (identifier, REVIEW_ACTION),
    ).scalar_one()
    return {
        "id": identifier,
        "owner_id": str(OWNER),
        "event_id": str(event.event_id),
        "revision_id": str(event.revision_id),
        "revision_no": event.revision_no,
        "review_no": number,
        "previous_id": None if previous is None else previous["id"],
        "request_id": request,
        "audit_id": audit_id,
        "input_json": body,
        "input_sha256": digest(body),
        "reason": REASON,
        "created_at": stamp(created),
    }


def altered_body(record: dict[str, Any], **changes: Any) -> dict[str, Any]:
    wire = canonical({**json.loads(record["input_json"]), **changes})
    return {**record, "input_json": wire, "input_sha256": digest(wire)}


def pinned_case(engine: Engine, source_owner: UUID) -> tuple[Any, dict[str, str]]:
    security = uuid4()
    ticker = f"R{security.hex[:10].upper()}"
    with unit_of_work(engine, write=True) as con:
        insert(
            con,
            "securities",
            {
                "id": str(security),
                "exchange_code": "NASDAQ",
                "display_ticker": ticker,
                "name": "Synthetic declaration source security",
                "quote_currency": "USD",
                "created_at": stamp(AT),
            },
        )
        evidence = seed_evidence(
            con, str(source_owner), str(security), identifier=str(uuid4()), symbol=ticker
        )
    event = manual(terms=terms(security_id=security))
    submit(engine, event, at=AT)
    return event, {
        "observation_id": evidence["observation"]["id"],
        "source_sha256": evidence["observation"]["normalized_sha256"],
    }


def test_declaration_store_starts_empty_without_inferring_a_classification(engine: Engine) -> None:
    assert schema_head() == HEAD
    with unit_of_work(engine) as con:
        assert con.exec_driver_sql(f"SELECT count(*) FROM {TABLE}").scalar_one() == 0
        assert con.exec_driver_sql("PRAGMA foreign_key_check").all() == []


def test_upgrade_adds_empty_store_and_preserves_legacy_data_and_guards(
    previous_engine: Engine,
) -> None:
    before, definitions = database_snapshot(previous_engine), schema(previous_engine)
    assert before["dividend_receipts"] and before["cash_ledger_entries"] and before["audit_events"]
    upgrade_to(previous_engine, HEAD)
    after = database_snapshot(previous_engine)
    assert set(after) == {*before, TABLE} and after[TABLE] == []
    for name, rows in before.items():
        if name not in {"alembic_version", "audit_events"}:
            assert after[name] == rows
    assert after["audit_events"][: len(before["audit_events"])] == before["audit_events"]
    assert all(item in schema(previous_engine) for item in definitions)
    with unit_of_work(previous_engine) as con:
        owners = con.exec_driver_sql("SELECT id FROM owners ORDER BY id").scalars().all()
        audit_rows = con.exec_driver_sql(
            "SELECT owner_id,entity_type,entity_id,before_sha256,after_sha256 "
            "FROM audit_events WHERE action=? ORDER BY owner_id",
            (MIGRATION_ACTION,),
        ).all()
        assert [tuple(row) for row in audit_rows] == [
            (
                owner,
                "schema",
                HEAD,
                sha256(PREVIOUS.encode()).hexdigest(),
                sha256(HEAD.encode()).hexdigest(),
            )
            for owner in owners
        ]
        assert con.exec_driver_sql("PRAGMA integrity_check").scalar_one() == "ok"
        assert con.exec_driver_sql("PRAGMA foreign_key_check").all() == []
    upgrade_to(previous_engine, HEAD)
    assert database_snapshot(previous_engine) == after


def test_failed_upgrade_restores_old_schema_and_all_facts(previous_engine: Engine) -> None:
    before, definitions = database_snapshot(previous_engine), schema(previous_engine)

    def abort_ddl(
        connection: Any, cursor: Any, statement: str, parameters: Any, context: Any, many: bool
    ) -> None:
        if "CREATE TRIGGER trg_declaration_reviews_delete" in statement:
            raise RuntimeError("synthetic declaration upgrade failure")

    sqlalchemy_event.listen(previous_engine, "before_cursor_execute", abort_ddl)
    try:
        with pytest.raises(RuntimeError, match="synthetic declaration upgrade failure"):
            upgrade_to(previous_engine, HEAD)
    finally:
        sqlalchemy_event.remove(previous_engine, "before_cursor_execute", abort_ddl)
    assert database_snapshot(previous_engine) == before and schema(previous_engine) == definitions


@pytest.mark.parametrize("after_first", [False, True])
def test_schema_audit_failure_rolls_back_all_new_storage(
    previous_engine: Engine, after_first: bool
) -> None:
    with previous_engine.begin() as con:
        con.exec_driver_sql(
            "INSERT INTO owners(id,password_hash,password_changed_at,created_at) "
            "VALUES (?,'synthetic-only',?,?)",
            (str(uuid4()), stamp(AT), stamp(AT)),
        )
        condition = (
            f"AND EXISTS(SELECT 1 FROM audit_events WHERE action='{MIGRATION_ACTION}')"
            if after_first
            else ""
        )
        con.exec_driver_sql(f"""
            CREATE TRIGGER synthetic_declaration_audit_failure BEFORE INSERT ON audit_events
            WHEN NEW.action='{MIGRATION_ACTION}' {condition}
            BEGIN SELECT RAISE(ABORT,'SYNTHETIC_AUDIT_FAILURE'); END
        """)
    before, definitions = database_snapshot(previous_engine), schema(previous_engine)
    with pytest.raises(IntegrityError, match="SYNTHETIC_AUDIT_FAILURE"):
        upgrade_to(previous_engine, HEAD)
    assert database_snapshot(previous_engine) == before and schema(previous_engine) == definitions


def test_cli_backup_is_private_and_exact_before_the_additive_upgrade(
    previous_engine: Engine, settings: Settings
) -> None:
    before = database_snapshot(previous_engine)
    migrate(settings)
    backups = list(settings.data_dir.glob("pre-migration-*.sqlite3"))
    assert len(backups) == 1 and backups[0].stat().st_mode & 0o777 == 0o600
    with closing(sqlite3.connect(f"file:{backups[0]}?mode=ro", uri=True)) as con:
        assert con.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert con.execute("PRAGMA foreign_key_check").fetchall() == []
        for table, rows in before.items():
            escaped = table.replace('"', '""')
            assert con.execute(f'SELECT * FROM "{escaped}" ORDER BY rowid').fetchall() == rows
        assert con.execute("SELECT version_num FROM alembic_version").fetchone() == (PREVIOUS,)
    after = database_snapshot(previous_engine)
    migrate(settings)
    assert database_snapshot(previous_engine) == after
    assert list(settings.data_dir.glob("pre-migration-*.sqlite3")) == backups


def test_downgrade_requires_a_validated_backup_without_deleting_rows(
    previous_engine: Engine,
) -> None:
    upgrade_to(previous_engine, HEAD)
    before, definitions = database_snapshot(previous_engine), schema(previous_engine)
    with (
        pytest.raises(RuntimeError, match="validated pre-upgrade backup"),
        previous_engine.connect() as con,
    ):
        config = migration_config()
        config.attributes["connection"] = con
        command.downgrade(config, PREVIOUS)
    assert database_snapshot(previous_engine) == before and schema(previous_engine) == definitions


def test_empty_and_cited_reviews_are_distinct_immutable_snapshots(
    engine: Engine, event: Any
) -> None:
    before = database_snapshot(engine)
    with unit_of_work(engine, write=True) as con:
        empty = values(con, event)
        insert(con, TABLE, empty)
        reviewed = values(con, event, previous=empty, claims=[cited()])
        insert(con, TABLE, reviewed)
    after = database_snapshot(engine)
    assert {name: rows for name, rows in before.items() if name not in {TABLE, "audit_events"}} == {
        name: rows for name, rows in after.items() if name not in {TABLE, "audit_events"}
    }
    assert len(after[TABLE]) == 2 and len(after["audit_events"]) == len(before["audit_events"]) + 2
    assert json.loads(empty["input_json"])["claims"] == []
    assert json.loads(reviewed["input_json"])["claims"][0]["kind"] == "DECLARED"
    for statement in (
        f"UPDATE {TABLE} SET input_json=input_json WHERE id=?",
        f"DELETE FROM {TABLE} WHERE id=?",
    ):
        with (
            pytest.raises(IntegrityError, match="IMMUTABLE"),
            unit_of_work(engine, write=True) as con,
        ):
            con.exec_driver_sql(statement, (empty["id"],))
    with pytest.raises(IntegrityError), unit_of_work(engine, write=True) as con:
        columns = ",".join(empty)
        marks = ",".join("?" for _ in empty)
        con.exec_driver_sql(
            f"INSERT OR REPLACE INTO {TABLE} ({columns}) VALUES ({marks})", tuple(empty.values())
        )
    assert database_snapshot(engine) == after


def test_successor_requires_exact_predecessor_contiguity_and_nondecreasing_time(
    engine: Engine, event: Any
) -> None:
    with unit_of_work(engine, write=True) as con:
        first = values(con, event, claims=[cited()])
        insert(con, TABLE, first)
    before = database_snapshot(engine)
    preceding_time = datetime.fromisoformat(first["created_at"].replace("Z", "+00:00"))
    for variant in ("gap", "predecessor", "time"):
        with pytest.raises(IntegrityError), unit_of_work(engine, write=True) as con:
            record = values(
                con,
                event,
                previous=first,
                created_at=preceding_time - timedelta(microseconds=1)
                if variant == "time"
                else None,
            )
            if variant == "gap":
                record["review_no"] = 3
            elif variant == "predecessor":
                record["previous_id"] = str(uuid4())
            insert(con, TABLE, record)
        assert database_snapshot(engine) == before
    with unit_of_work(engine, write=True) as con:
        insert(con, TABLE, values(con, event, previous=first, claims=[cited("ESTIMATED")]))


def test_source_pins_require_owned_v1_sighting_same_security_and_original_hash(
    engine: Engine, source: dict[str, Any]
) -> None:
    own_event, own_pin = pinned_case(engine, OWNER)
    foreign_event, foreign_pin = pinned_case(engine, OTHER)
    with unit_of_work(engine, write=True) as con:
        accepted = {**cited(), "source": own_pin}
        first = values(con, own_event, claims=[accepted])
        insert(con, TABLE, first)
    before = database_snapshot(engine)
    invalid = [
        (own_event, {**own_pin, "observation_id": str(uuid4())}, first),
        (own_event, {**own_pin, "source_sha256": "a" * 64}, first),
        (foreign_event, foreign_pin, None),
        (foreign_event, own_pin, None),
        (own_event, {"observation_id": own_pin["observation_id"]}, first),
    ]
    for target, pin, previous in invalid:
        with pytest.raises(IntegrityError), unit_of_work(engine, write=True) as con:
            insert(
                con,
                TABLE,
                values(con, target, previous=previous, claims=[{**cited(), "source": pin}]),
            )
        assert database_snapshot(engine) == before


def test_competing_first_reviews_commit_only_one_snapshot_and_audit(
    engine: Engine, event: Any
) -> None:
    before = database_snapshot(engine)
    barrier = Barrier(2)

    def attempt() -> bool:
        barrier.wait()
        try:
            with unit_of_work(engine, write=True) as con:
                insert(con, TABLE, values(con, event, claims=[cited()]))
            return True
        except IntegrityError:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: attempt(), range(2))) == [False, True]
    after = database_snapshot(engine)
    assert len(after[TABLE]) == len(before[TABLE]) + 1
    assert len(after["audit_events"]) == len(before["audit_events"]) + 1
    assert {name: rows for name, rows in before.items() if name not in {TABLE, "audit_events"}} == {
        name: rows for name, rows in after.items() if name not in {TABLE, "audit_events"}
    }


def test_new_event_revision_preserves_old_review_and_fences_new_old_revision_write(
    engine: Engine, event: Any
) -> None:
    with unit_of_work(engine, write=True) as con:
        first = values(con, event, claims=[cited()])
        insert(con, TABLE, first)
    successor = next_intent(event, "MANUAL", terms=terms(dps="1.10000000"))
    submit(engine, successor, at=AT + timedelta(seconds=2))
    before = database_snapshot(engine)
    with pytest.raises(IntegrityError), unit_of_work(engine, write=True) as con:
        insert(con, TABLE, values(con, event, previous=first, claims=[cited("ESTIMATED")]))
    assert database_snapshot(engine) == before
    with unit_of_work(engine) as con:
        assert (
            con.exec_driver_sql(
                f"SELECT input_json FROM {TABLE} WHERE id=?", (first["id"],)
            ).scalar_one()
            == first["input_json"]
        )


def test_rejection_blocks_new_review_without_erasing_the_old_snapshot(
    engine: Engine, event: Any
) -> None:
    with unit_of_work(engine, write=True) as con:
        first = values(con, event, claims=[cited()])
        insert(con, TABLE, first)
        rejected_at = datetime.fromisoformat(
            first["created_at"].replace("Z", "+00:00")
        ) + timedelta(seconds=1)
        identifier, request = str(uuid4()), str(uuid4())
        audit(
            con,
            str(OWNER),
            "dividend_event_rejection",
            identifier,
            "DIVIDEND_EVENT_REVISION_REJECTED",
            request_id=request,
            before={"synthetic": "prior decision"},
            after={"synthetic": "rejection"},
            reason=REASON,
            at=rejected_at,
        )
        audit_id = con.exec_driver_sql(
            "SELECT id FROM audit_events WHERE entity_type='dividend_event_rejection' "
            "AND entity_id=?",
            (identifier,),
        ).scalar_one()
        insert(
            con,
            "dividend_event_rejections",
            {
                "id": identifier,
                "owner_id": str(OWNER),
                "event_id": str(event.event_id),
                "revision_id": str(event.revision_id),
                "revision_no": event.revision_no,
                "citation": "Synthetic rejection reference",
                "source_url": None,
                "reason": REASON,
                "request_id": request,
                "audit_id": audit_id,
                "created_at": stamp(rejected_at),
            },
        )
    before = database_snapshot(engine)
    with pytest.raises(IntegrityError), unit_of_work(engine, write=True) as con:
        insert(con, TABLE, values(con, event, previous=first, claims=[cited("ESTIMATED")]))
    assert database_snapshot(engine) == before
    with unit_of_work(engine) as con:
        assert (
            con.exec_driver_sql(
                f"SELECT input_json FROM {TABLE} WHERE id=?", (first["id"],)
            ).scalar_one()
            == first["input_json"]
        )


def test_inactive_owner_cannot_insert_a_new_review(engine: Engine, event: Any) -> None:
    with unit_of_work(engine, write=True) as con:
        con.exec_driver_sql("UPDATE owners SET is_active=0 WHERE id=?", (str(OWNER),))
    before = database_snapshot(engine)
    with pytest.raises(IntegrityError), unit_of_work(engine, write=True) as con:
        insert(con, TABLE, values(con, event, claims=[cited()]))
    assert database_snapshot(engine) == before


def test_withdrawn_revision_cannot_receive_a_new_review(engine: Engine, event: Any) -> None:
    withdrawn = next_intent(event, "WITHDRAW")
    submit(engine, withdrawn, at=AT + timedelta(seconds=2))
    before = database_snapshot(engine)
    with pytest.raises(IntegrityError), unit_of_work(engine, write=True) as con:
        insert(con, TABLE, values(con, withdrawn, claims=[cited()]))
    assert database_snapshot(engine) == before


def test_shape_guards_do_not_prove_the_supplied_digest_or_citation(
    engine: Engine, event: Any
) -> None:
    with unit_of_work(engine, write=True) as con:
        record = values(con, event, claims=[cited()])
        forged_hash = "a" * 64
        assert digest(record["input_json"]) != forged_hash
        insert(con, TABLE, {**record, "input_sha256": forged_hash})
    with unit_of_work(engine) as con:
        assert (
            con.exec_driver_sql(
                f"SELECT input_sha256 FROM {TABLE} WHERE id=?", (record["id"],)
            ).scalar_one()
            == forged_hash
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"owner_id": str(OTHER)},
        {"event_id": str(uuid4())},
        {"revision_id": str(uuid4())},
        {"revision_no": 2},
        {"review_no": 2},
        {"previous_id": str(uuid4())},
        {"request_id": str(uuid4())},
        {"audit_id": str(uuid4())},
        {"input_sha256": "z" * 64},
        {"reason": "Synthetic\x00invalid reason"},
        {"created_at": stamp(AT - timedelta(seconds=1))},
    ],
)
def test_scope_chain_and_audit_shape_fail_closed(
    engine: Engine, event: Any, changes: dict[str, Any]
) -> None:
    before = database_snapshot(engine)
    with pytest.raises(IntegrityError), unit_of_work(engine, write=True) as con:
        record = values(con, event)
        insert(con, TABLE, {**record, **changes})
    assert database_snapshot(engine) == before


def test_invalid_or_duplicate_json_is_rejected_without_partial_audit(
    engine: Engine, event: Any
) -> None:
    before = database_snapshot(engine)
    for variant in ("invalid", "duplicate-top", "duplicate-citation", "oversized"):
        with pytest.raises(IntegrityError), unit_of_work(engine, write=True) as con:
            record = values(con, event, claims=[cited()])
            body = record["input_json"]
            if variant == "invalid":
                body = "{"
            elif variant == "duplicate-top":
                body = body[:-1] + f',"event_id":"{event.event_id}"}}'
            elif variant == "duplicate-citation":
                body = body.replace(
                    '"citation":"Synthetic document reference"',
                    '"citation":"Synthetic document reference",'
                    '"citation":"Synthetic document reference"',
                )
            else:
                body = canonical({"padding": "x" * 2_097_153})
            insert(con, TABLE, {**record, "input_json": body, "input_sha256": digest(body)})
        assert database_snapshot(engine) == before


@pytest.mark.parametrize(
    "mutation",
    [
        {"event_id": str(uuid4())},
        {"revision_id": str(uuid4())},
        {"revision_no": 2},
        {"claims": "not-an-array"},
        {"claims": [None]},
        {"claims": [123]},
        {"claims": [{"kind": "DECLARED", "citation": "not-an-object", "source": None}]},
        {
            "claims": [
                {
                    "kind": "DECLARED",
                    "citation": {
                        "id": str(uuid4()),
                        "citation": "bad\x01control",
                        "reason": REASON,
                        "url": None,
                    },
                    "source": None,
                }
            ]
        },
        {
            "claims": [
                {
                    "kind": "DECLARED",
                    "citation": {
                        "id": str(uuid4()),
                        "citation": "Reference",
                        "reason": REASON,
                        "url": "file:///private",
                    },
                    "source": None,
                }
            ]
        },
        {"claims": [cited("AS_DECLARED")]},
        {"claims": [cited()] * 2},
        {"claims": [cited()] * 101},
        {"unexpected": "extra field"},
    ],
)
def test_malformed_or_different_cited_input_cannot_be_inserted(
    engine: Engine, event: Any, mutation: dict[str, Any]
) -> None:
    before = database_snapshot(engine)
    with pytest.raises(IntegrityError), unit_of_work(engine, write=True) as con:
        record = altered_body(values(con, event), **mutation)
        insert(con, TABLE, record)
    assert database_snapshot(engine) == before
