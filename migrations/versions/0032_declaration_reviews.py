"""Add inert, revision-scoped storage for cited declaration reviews."""

from datetime import UTC, datetime
from hashlib import sha256
from uuid import uuid4

from alembic import op

revision = "0032_declaration_reviews"
down_revision = "0031_dividend_rebuild"
branch_labels = None
depends_on = None


def _uuid(value: str) -> str:
    return f"""(typeof({value})='text' AND instr({value},char(0))=0 AND length({value})=36
        AND substr({value},9,1)='-' AND substr({value},14,1)='-'
        AND substr({value},19,1)='-' AND substr({value},24,1)='-'
        AND length(replace({value},'-',''))=32
        AND replace({value},'-','') NOT GLOB '*[^0-9a-f]*')"""


def _hash(value: str) -> str:
    return f"""(typeof({value})='text' AND instr({value},char(0))=0
        AND length({value})=64 AND {value} NOT GLOB '*[^0-9a-f]*')"""


def _day(value: str) -> str:
    return f"""(typeof({value})='text' AND instr({value},char(0))=0 AND length({value})=10
        AND substr({value},1,4)!='0000' AND date({value},'+0 days') IS {value})"""


def _utc(value: str) -> str:
    return f"""(typeof({value})='text' AND instr({value},char(0))=0 AND length({value})=27
        AND {_day(f"substr({value},1,10)")} AND substr({value},11,1)='T'
        AND substr({value},20,1)='.' AND substr({value},27,1)='Z'
        AND substr({value},21,6) NOT GLOB '*[^0-9]*'
        AND time(substr({value},12,8)) IS substr({value},12,8)
        AND substr({value},12,2) BETWEEN '00' AND '23')"""


def _reason(value: str) -> str:
    return f"""(typeof({value})='text' AND instr({value},char(0))=0
        AND length({value}) BETWEEN 10 AND 1000
        AND {value}=trim({value},char(9)||char(10)||char(11)||char(12)||char(13)||' '))"""


def _citation(value: str) -> str:
    return f"""(typeof({value})='text' AND instr({value},char(0))=0
        AND length({value}) BETWEEN 1 AND 300
        AND {value}=trim({value},char(9)||char(10)||char(11)||char(12)||char(13)||' ')
        AND {value} NOT GLOB ('*['||char(1)||'-'||char(31)||char(127)||']*'))"""


def _url(value: str) -> str:
    return f"""(typeof({value})='text' AND instr({value},char(0))=0
        AND length({value}) BETWEEN 1 AND 2048
        AND (lower(substr({value},1,7))='http://' OR lower(substr({value},1,8))='https://')
        AND instr({value},' ')=0 AND {value} NOT GLOB ('*['||char(1)||'-'||char(31)||']*'))"""


def _keys(value: str, names: tuple[str, ...]) -> str:
    allowed = ",".join(f"'{name}'" for name in names)
    return f"""((SELECT count(*) FROM json_each({value}))={len(names)}
        AND (SELECT count(DISTINCT key) FROM json_each({value}))={len(names)}
        AND NOT EXISTS(SELECT 1 FROM json_each({value}) WHERE key NOT IN ({allowed})))"""


def upgrade() -> None:
    con = op.get_bind()
    con.exec_driver_sql(f"""
        CREATE TABLE dividend_declaration_reviews (
            id TEXT NOT NULL PRIMARY KEY CHECK({_uuid("id")}),
            owner_id TEXT NOT NULL REFERENCES owners(id) ON DELETE RESTRICT
                CHECK({_uuid("owner_id")}),
            event_id TEXT NOT NULL REFERENCES dividend_events(id) ON DELETE RESTRICT
                CHECK({_uuid("event_id")}),
            revision_id TEXT NOT NULL REFERENCES dividend_event_revisions(id) ON DELETE RESTRICT
                CHECK({_uuid("revision_id")}),
            revision_no INTEGER NOT NULL
                CHECK(typeof(revision_no)='integer' AND revision_no BETWEEN 1 AND 2147483647),
            review_no INTEGER NOT NULL CHECK(typeof(review_no)='integer' AND review_no>0),
            previous_id TEXT REFERENCES dividend_declaration_reviews(id) ON DELETE RESTRICT
                CHECK(previous_id IS NULL OR {_uuid("previous_id")}),
            request_id TEXT NOT NULL CHECK({_uuid("request_id")}),
            audit_id TEXT NOT NULL UNIQUE REFERENCES audit_events(id) ON DELETE RESTRICT
                CHECK({_uuid("audit_id")}),
            input_json TEXT NOT NULL CHECK(typeof(input_json)='text'
                AND length(CAST(input_json AS BLOB))<=2097152 AND json_valid(input_json)),
            input_sha256 TEXT NOT NULL CHECK({_hash("input_sha256")}),
            reason TEXT NOT NULL CHECK({_reason("reason")}),
            created_at TEXT NOT NULL CHECK({_utc("created_at")}),
            UNIQUE(event_id,revision_id,review_no),
            UNIQUE(owner_id,request_id)
        )
    """)
    con.exec_driver_sql("""
        CREATE INDEX idx_declaration_reviews_scope
        ON dividend_declaration_reviews(owner_id,event_id,revision_id,review_no)
    """)
    citation = "json_extract(claim.value,'$.citation')"
    source = "json_extract(claim.value,'$.source')"
    source_id = f"json_extract({source},'$.observation_id')"
    source_hash = f"json_extract({source},'$.source_sha256')"
    citation_id = f"json_extract({citation},'$.id')"
    reference = f"json_extract({citation},'$.citation')"
    reason = f"json_extract({citation},'$.reason')"
    link = f"json_extract({citation},'$.url')"
    input_keys = _keys("NEW.input_json", ("event_id", "revision_id", "revision_no", "claims"))
    con.exec_driver_sql(f"""
        CREATE TRIGGER trg_declaration_reviews_insert
        BEFORE INSERT ON dividend_declaration_reviews
        WHEN EXISTS(SELECT 1 FROM dividend_declaration_reviews old
                    WHERE old.id=NEW.id OR old.audit_id=NEW.audit_id
                       OR (old.owner_id=NEW.owner_id AND old.request_id=NEW.request_id)
                       OR (old.event_id=NEW.event_id AND old.revision_id=NEW.revision_id
                           AND old.review_no=NEW.review_no))
          OR EXISTS(SELECT 1 FROM dividend_event_rejections rejected
                    WHERE rejected.revision_id=NEW.revision_id)
          OR NOT EXISTS(
              SELECT 1 FROM dividend_events event
              JOIN dividend_event_controls ctl ON ctl.event_id=event.id
              JOIN owners owner ON owner.id=ctl.owner_id AND owner.is_active=1
              JOIN dividend_event_revisions rev ON rev.id=NEW.revision_id
                   AND rev.event_id=event.id AND rev.revision_no=NEW.revision_no
              JOIN dividend_revision_decisions decision ON decision.revision_id=rev.id
                   AND decision.event_id=event.id AND decision.owner_id=ctl.owner_id
              JOIN audit_events source_audit ON source_audit.entity_type='dividend_event_revision'
                   AND source_audit.entity_id=rev.id
                   AND source_audit.action='DIVIDEND_EVENT_REVISED'
                   AND source_audit.owner_id=ctl.owner_id
                   AND source_audit.request_id=decision.request_id
              JOIN audit_events review_audit ON review_audit.id=NEW.audit_id
              WHERE event.id=NEW.event_id AND event.provenance_version=1
                AND event.current_revision_id=rev.id AND event.version=rev.revision_no
                AND event.workflow_status=rev.review_status AND rev.review_status!='WITHDRAWN'
                AND ctl.owner_id=NEW.owner_id
                AND {_hash("source_audit.after_sha256")} AND {_utc("source_audit.created_at")}
                AND source_audit.reason=rev.reason
                AND NEW.created_at>=rev.created_at AND NEW.created_at>=source_audit.created_at
                AND (SELECT count(*) FROM audit_events a
                     WHERE a.entity_type='dividend_event_revision' AND a.entity_id=rev.id
                       AND a.action='DIVIDEND_EVENT_REVISED')=1
                AND review_audit.owner_id=NEW.owner_id
                AND review_audit.entity_type='dividend_declaration_review'
                AND review_audit.entity_id=NEW.id
                AND review_audit.action='DIVIDEND_DECLARATION_REVIEW_RECORDED'
                AND review_audit.request_id=NEW.request_id AND review_audit.reason=NEW.reason
                AND review_audit.created_at=NEW.created_at AND {_hash("review_audit.after_sha256")}
                AND ((NEW.review_no=1 AND review_audit.before_sha256 IS NULL) OR
                     (NEW.review_no>1 AND {_hash("review_audit.before_sha256")}))
                AND (SELECT count(*) FROM audit_events a
                     WHERE a.entity_type='dividend_declaration_review' AND a.entity_id=NEW.id
                       AND a.action='DIVIDEND_DECLARATION_REVIEW_RECORDED')=1)
          OR NOT ((NEW.review_no=1 AND NEW.previous_id IS NULL AND NOT EXISTS(
              SELECT 1 FROM dividend_declaration_reviews old
              WHERE old.event_id=NEW.event_id AND old.revision_id=NEW.revision_id)) OR EXISTS(
              SELECT 1 FROM dividend_declaration_reviews previous
              WHERE previous.id=NEW.previous_id AND previous.owner_id=NEW.owner_id
                AND previous.event_id=NEW.event_id AND previous.revision_id=NEW.revision_id
                AND previous.revision_no=NEW.revision_no AND previous.review_no=NEW.review_no-1
                AND previous.created_at<=NEW.created_at AND NOT EXISTS(
                    SELECT 1 FROM dividend_declaration_reviews later
                    WHERE later.event_id=NEW.event_id AND later.revision_id=NEW.revision_id
                      AND later.review_no>=NEW.review_no)))
          OR CASE WHEN typeof(NEW.input_json) IS NOT 'text'
                    OR length(CAST(NEW.input_json AS BLOB))>2097152
                    OR json_valid(NEW.input_json) IS NOT 1 THEN 1
              WHEN json_type(NEW.input_json) IS NOT 'object' THEN 1
              ELSE NOT {input_keys}
                OR json_type(NEW.input_json,'$.event_id') IS NOT 'text'
                OR json_extract(NEW.input_json,'$.event_id') IS NOT NEW.event_id
                OR json_type(NEW.input_json,'$.revision_id') IS NOT 'text'
                OR json_extract(NEW.input_json,'$.revision_id') IS NOT NEW.revision_id
                OR json_type(NEW.input_json,'$.revision_no') IS NOT 'integer'
                OR json_extract(NEW.input_json,'$.revision_no') IS NOT NEW.revision_no
                OR CASE WHEN json_type(NEW.input_json,'$.claims') IS NOT 'array' THEN 1
                    WHEN json_array_length(NEW.input_json,'$.claims')>100 THEN 1
                    ELSE
                        (SELECT count(DISTINCT json_extract(value,'$.citation.id'))
                         FROM json_each(NEW.input_json,'$.claims') WHERE type='object')
                            !=json_array_length(NEW.input_json,'$.claims')
                        OR EXISTS(SELECT 1 FROM json_each(NEW.input_json,'$.claims') claim
                            WHERE CASE WHEN claim.type IS NOT 'object' THEN 1 ELSE
                                NOT {_keys("claim.value", ("kind", "citation", "source"))}
                                OR json_type(claim.value,'$.kind') IS NOT 'text'
                                OR json_extract(claim.value,'$.kind')
                                    NOT IN ('DECLARED','ESTIMATED','UNKNOWN')
                                OR CASE WHEN json_type(claim.value,'$.citation') IS NOT 'object'
                                    THEN 1 ELSE
                                        NOT {_keys(citation, ("id", "citation", "reason", "url"))}
                                        OR NOT {_uuid(citation_id)} OR NOT {_citation(reference)}
                                        OR NOT {_reason(reason)}
                                        OR CASE WHEN json_type({citation},'$.url')='null' THEN 0
                                            WHEN json_type({citation},'$.url') IS NOT 'text' THEN 1
                                            ELSE NOT {_url(link)} END
                                    END
                                OR CASE WHEN json_type(claim.value,'$.source')='null' THEN 0
                                    WHEN json_type(claim.value,'$.source') IS NOT 'object' THEN 1
                                    ELSE NOT {_keys(source, ("observation_id", "source_sha256"))}
                                        OR NOT {_uuid(source_id)} OR NOT {_hash(source_hash)}
                                        OR NOT EXISTS(
                                            SELECT 1 FROM dividend_observations observation
                                            JOIN dividend_events parent ON parent.id=NEW.event_id
                                              AND parent.security_id=observation.security_id
                                            JOIN provider_observation_sightings sight
                                              ON sight.dividend_observation_id=observation.id
                                            JOIN provider_runs run ON run.id=sight.run_id
                                            WHERE observation.id={source_id}
                                              AND observation.normalized_sha256={source_hash}
                                              AND observation.provenance_version=1
                                              AND run.owner_id=NEW.owner_id
                                              AND run.provenance_version=1
                                              AND run.operation='DIVIDENDS'
                                              AND run.status='OK_WITH_DATA'
                                              AND run.security_id=observation.security_id
                                              AND run.provider_id=observation.provider_id
                                              AND run.origin_group=observation.origin_group)
                                    END
                                END)
                    END
              END
        BEGIN SELECT RAISE(ABORT,'INVALID_DIVIDEND_DECLARATION_REVIEW'); END
    """)
    for operation in ("UPDATE", "DELETE"):
        con.exec_driver_sql(f"""
            CREATE TRIGGER trg_declaration_reviews_{operation.lower()}
            BEFORE {operation} ON dividend_declaration_reviews
            BEGIN SELECT RAISE(ABORT,'IMMUTABLE_DIVIDEND_DECLARATION_REVIEW'); END
        """)
    for owner in con.exec_driver_sql("SELECT id FROM owners").scalars():
        con.exec_driver_sql(
            "INSERT INTO audit_events(id,owner_id,entity_type,entity_id,action,before_sha256,"
            "after_sha256,reason,created_at) "
            "VALUES (?,?,'schema',?,'MIGRATE_DIVIDEND_DECLARATION_REVIEWS',?,?,?,?)",
            (
                str(uuid4()),
                owner,
                revision,
                sha256(down_revision.encode()).hexdigest(),
                sha256(revision.encode()).hexdigest(),
                "Local operator upgrade; retain cited reviews without inferring declarations",
                datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z"),
            ),
        )


def downgrade() -> None:
    raise RuntimeError("Restore a validated pre-upgrade backup instead of deleting reviews")
