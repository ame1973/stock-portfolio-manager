# Review-only dividend candidate suggestions

`spm_api.dividend_candidates.suggest` prepares **one separate candidate seed per
supplied immutable source observation** and bounded pairwise hints for human review.
It does not merge sources, mint stable event IDs, persist matches, verify documents,
adopt dividend terms, create income or write any ledger facts. The calculation is
also available through the protected, explicit-selection endpoint described below;
neither interface completes the dividend workflow.

## Explicit input and separate seeds

Each `CandidateObservation` contains an observation UUID and the original typed
`DividendObservation`. A production caller must load the original validated v1
source content and fingerprint, authorize its actor and recheck any relevant
persisted decision before writing. A caller-provided UUID, citation or normalized
hash is not that authorization or proof that the source row exists. Never rebuild
an original hash from a redacted public DTO.

The function validates the typed source and frozen internal copies, including the
manual/official attribution rules already used by source capture. It rejects
duplicate observation IDs and duplicate `(provider, security, source fingerprint)`
identities, matching the existing source-store uniqueness boundary. No source row,
DPS, event currency, date or basis is changed or filled. Each frozen seed retains
its exact observation ID, computed original fingerprint, provider/origin metadata
and frozen `DividendTerms`. These terms are proposed **source terms**, not a
canonical event revision. Yahoo/yfinance still share one YAHOO origin; manual and
official labels are not extra vendor votes or independently verified documents.

At most 100 observations are accepted, bounding the worst-case output to 100 seeds
and 4,950 hints. Seeds and hint endpoints are sorted by original UUID; input order
does not determine identity, priority or the eventual financial decision. Empty
input produces no seeds or hints, not confirmed zero distributions. Invalid input
fails with `INVALID_DIVIDEND_CANDIDATE_INPUT` without dumping source content.

## Hints are not matches

Hints only relate two observations for the **same security UUID**. The function
never guesses a provider alias, casts a ticker, uses quote currency, infers a
missing date or compares securities based on display symbols. It emits a hint if:

- explicit ex-dates are identical (`SAME_EX_DATE`), or differ by at most three
  calendar days (`POSSIBLE_DATE_MISMATCH`); or
- the same provider reports the same explicit provider event ID for both sources
  (`POSSIBLE_SOURCE_REVISION`), even when dates are unknown or farther apart.
  ID reuse is a reason to review, not proof of one underlying distribution.

Known differing event types and event currencies are surfaced as
`DIFFERENT_EVENT_TYPES` and `DIFFERENT_CURRENCIES`. `DIFFERENT_REPORTED_DPS` means
only that the two original non-null decimal strings differ exactly. It is not an
amount conflict or comparability conclusion: currencies and adjustment bases may
be different, and this suggestion step does not apply the comparison tolerance.
On the same ex-date, a raw DPS difference with an UNKNOWN event type also emits
`AMBIGUOUS_MULTIPLE`. Regular and special distributions on the same date remain
separate seeds; two unknown-type amounts are never summed into one event.

Calendar arithmetic uses the explicit local dates, including year 1/year 9999 and
leap-day boundaries. No retrieval date, NAS clock or payment-date guess is used.
Source-period labels, source currency and incomplete fields remain distinct from
canonical terms. A hint is neither an `EvidenceMatch` nor a request to book income.
Only an explicit, authorized association may later be evaluated by
[the exact evidence comparison](EVIDENCE.md), including its adjustment-basis,
currency and conservative tolerance rules.

## Protected selected-source suggestions

`POST /api/v1/dividends/observations/suggestions` compares 2–100 explicitly
selected, distinct source UUIDs for one security. Each selection must include the
original lowercase 64-character `source_sha256`; the request cannot include
association reasons, proposed terms or decisions. The endpoint validates each
original v1 observation and its fingerprint rather than reconstructing the hash
from the public redacted DTO. A source is visible only if a matching successful v1
DIVIDENDS sighting is linked to a provider run for the signed-in owner. That
link limits visibility; it does not establish ownership of securities or the
accuracy or completeness of a source.

The response lists exactly those selected sources in UUID order, with their hashes,
provider/origin and explicit `source_currency`. Unsupported source currency, such
as `EUR`, is preserved rather than replaced by the security's quote currency.
Pairwise hints are also sorted and bounded to 4,950. A missing hint, an empty hint
list, a same-day hint or a reused provider ID does not prove that events are
separate or identical. No raw source payload, citation, source URL or unselected source
is returned. The fixed `SOURCE_SUGGESTIONS_ONLY`, `UNVERIFIED`,
`REVALIDATION_REQUIRED` and `NOT_ESTABLISHED` scope labels are not document
verification, a canonical event match, eligibility or income. The caller must
make an independent decision; suggestions never add an association or merge rows.

The request requires the normal session, matching Origin, CSRF and
`Idempotency-Key` header shape; session and CSRF are rechecked in the read
transaction. The key is **not** stored or replayed: even with the same key, every
request is recomputed from its explicit selection. No source, candidate, event,
financial, audit or idempotency record is written and no provider configuration
or network is accessed. As with other authenticated routes, the shared session
dependency may refresh an idle session's `last_seen_at` separately. Responses are
private and `no-store`.

Malformed selections return 422, missing or foreign sources 404, and a stale hash
or different security 409. Unsafe source reads return a fixed 503 without source
content. The SQLite read rejects counted same-connection row changes before a
result, missing-source response or stale-scope response, even if those changes were
rolled back; it does not detect schema changes or writes on another connection.
The ordinary read transaction provides its own WAL snapshot and this check grants
no authority to use the sources economically.

## Inert candidate revision storage

Migration `0015_dividend_candidates` adds one initially empty
`dividend_candidate_revisions` table, for 53 business tables in total. It preserves
all prior facts and does not create candidates from old observations or install a
public candidate workflow. Each append-only revision carries a stable candidate ID,
owner/security scope, contiguous revision number, `OPEN` or `DISMISSED` state,
nullable proposed dates/DPS/currency, original adjustment basis, an explicit
bounded list of observation/hash/basis/reason associations, a change reason,
request UUID and canonical UTC creation time. These states are not canonical
`VERIFIED` or `WITHDRAWN` statuses.

The SQLite INSERT fence requires an active owner, unchanged owner/security across
a candidate's revisions, contiguous version and nondecreasing creation time. It
rejects reusing an ID or replacing an existing version; same-security same-date
candidates with distinct IDs are allowed. Dates and scaled INT64 values are
constrained without rounding. An association list may be explicitly empty or have
at most 100 entries, bounded to 128 KiB in **bytes**. Duplicate IDs, malformed or
extra/missing JSON keys, mismatched security/hash, legacy provenance, missing first
sightings and foreign basis references reject. An optional basis reference must
belong to the same owner, security and original observation/hash. Corrections to
later actions do not rewrite earlier candidate or basis history.

This SQL schema is **not** actor/session authorization, a recorded creation audit,
cryptographic recomputation of the source or association hash, or proof that a
basis declaration still matches current actions. Bare SQL rows without a validated
matching audit must not be treated as accepted decisions. The protected API below
uses the controller explicitly; no worker automatically writes or consumes the
candidate table.

Upgrade retains prior rows and adds one schema audit per existing owner; a repeated
upgrade is a no-op. Late DDL/audit failures roll back the upgrade. Downgrade refuses
to delete candidate history: restore a validated backup instead.

## Internal audited decisions

`spm_api.dividend_candidate_service` provides an internal `save`, historical `get`
and writer-only `require_current`. A caller explicitly supplies the candidate and
revision UUIDs, observed next version, proposed terms, each source/hash and reason,
optional owned basis ID, owner UUID, request UUID and aware creation time. The
controller revalidates these inputs, sorts and bounds the distinct associations,
loads the original v1 source content and hash, and requires the exact current owned
basis/action scope for every basis used in a new revision. It appends the revision
and a request-correlated audit with before/after decision fingerprints in one short
writer transaction. It does not infer any association from a hint or ex-date.

The internal owner UUID is **not HTTP authentication**. The protected route below
mints the IDs, rechecks the current session and CSRF inside its writer, fences the
observed version, and commits the serialized idempotency response with the audit.
The internal controller itself is not an API or an idempotency-key receipt. A
replay of the exact same already-audited internal revision returns its original
historical comparison without writes after later action changes; different content,
owner, request or creation time cannot reuse its revision identity.

Reads validate every retained revision's canonical stored fields and exact audit
chain, and validate the selected revision's original source and retained basis.
The candidate's revisions must have one owner/security and a contiguous version
sequence; a corrupt earlier audit cannot be hidden by a later revision, nor can a
corrupt later audit revive an earlier version. New current use and idempotent
historical replay also check the whole audit chain. A corrupt or unaudited row
fails closed without repair or disclosure. This currently scans all retained
revisions for each candidate read, so a history page can repeat that work; use
verified checkpoints or batched validation if measured history sizes warrant it,
not a shortcut that skips audits. The returned
comparison is **historical**, not a claim that the basis is still current or that a
payment exists. `require_current` checks the latest explicit version, OPEN state,
source and full current basis/action scope inside a writer; it does not by itself
verify or adopt terms. A new DISMISSED revision also checks any basis references it
contains. If an old basis has become stale, a caller may explicitly omit that
reference from the dismissal while retaining the original historical revision.
No source sync, financial ledger, event, entitlement or receipt is changed.

## Protected candidate review API

All operations require an owner session and return `Cache-Control: no-store`:

- `POST /api/v1/dividends/candidates` creates one review candidate and returns 201,
  a stable candidate `Location` and version `ETag`.
- `GET /api/v1/dividends/candidates` lists the latest version per owned candidate,
  with optional `security_id`, `state`, literal search and bounded keyset pagination.
- `GET /api/v1/dividends/candidates/{id}` reads the current owned revision;
  `GET /api/v1/dividends/candidates/{id}/revisions` lists retained versions newest
  first with bounded version keyset pagination.
- `PATCH /api/v1/dividends/candidates/{id}` appends a full explicit revision. It
  requires the observed quoted `If-Match`; stale versions return 412. A candidate
  cannot move to another security. There is no delete or automatic adoption on the
  candidate resource; the separate protected event endpoints require an explicit
  distinct-event or existing-event choice.

Create and revise bodies require `state`, explicit `terms`, `matches` and
`change_reason`. Each match supplies the existing observation UUID, its original
`source_sha256`, an optional owned `basis_assertion_id` and an association reason.
An explicitly empty list is allowed. Caller-supplied owner, candidate/revision ID,
version, confidence, verification or receipt fields are rejected. Amounts are
nonnegative exact decimal strings with up to eight places; null currency/date/DPS
remain unknown, and known zero remains zero. The API never fills dividend currency
from a security quote. Same-day distributions require separate explicit candidates.

Writes require `X-CSRF-Token` and `Idempotency-Key`; session and CSRF are rechecked
inside the writer before both a new decision and cached replay. Revision fingerprints
include `If-Match`; unchanged source associations are sorted before fingerprinting.
A completed retry returns its original body, candidate ID and ETag even after a
later action correction, provided the original audited history remains intact.
Before replay, the server checks that the cached DTO and normalized request still
match that owned historical record; it does not repair tampered receipts. A new
revision referencing a stale basis instead returns `CANDIDATE_BASIS_CHANGED` (409).
To dismiss without reusing a stale basis, explicitly omit that match in the new
reasoned revision; old revisions and evidence remain available.

Responses distinguish the stable candidate `id` from physical `revision_id`, and
include exact proposed terms, explicit matches, review reasons and a field-level
historical `assessment`. `CANDIDATE_REVIEW_ONLY`, `NOT_ADOPTED` and
`REVALIDATION_REQUIRED` are explicit: an assessment is not a current action-scope
check, official verification, canonical event, entitlement or payment. The additional
`canonical_adoption_scope=RESPONSE_ONLY_NOT_LINKAGE` means that `NOT_ADOPTED`
describes the review response, not a lookup of current or historical event use. An
older cached response receives the fixed scope label on replay without changing its
original decision or retained idempotency record. Source
payloads, private URLs, owner/request IDs, provider credentials and raw association
JSON are not returned. A malformed or unaudited retained candidate fails safely
with 503 rather than silently falling back or repairing history.

## Read-only candidate workspace

The authenticated `/dividends/candidates` workspace is linked from `/dividends`.
It reads the owner's latest candidate revisions with server-side search, security
and state filters, and bounded keyset pages. Selecting a candidate exposes its
stable candidate ID, distinct physical revision ID, proposed terms, explicit
source/hash associations and historical field-level comparison. A separate,
on-demand paginated read shows retained revisions. Both the list and history
validate the returned identities, value shapes and review-scope markers before
rendering; a history response for a different candidate or security is refused.
History is a separate read and may include a revision newer than the list; it is
not a single snapshot or a current-use authorization.

Unknown date, currency and DPS remain unknown; an explicit zero remains zero.
The list is not a document-verification, ownership, income or linkage lookup.
In particular, `NOT_ADOPTED` describes only the review response and cannot be
used to conclude that a candidate has never been associated with an event. Reads
are private and no-store; search and filters remain in login-session memory, not
browser storage or the URL. The read-only views do not themselves adopt events,
calculate eligibility or write receipts.

The isolated `npm run test:e2e:dividend-candidates` fixture uses a new synthetic
application root, a synthetic manually cited source and real browser to check
both entry and deep link, no-store reads, filters, exact maximum DPS, unknowns,
explicit historical zero, source association/hash, physical revision history,
keyboard use, mobile/tablet/desktop widths and an unchanged complete database
after viewing. The fixture links the original candidate revision to an event,
then revises the candidate and confirms that its response still carries the
response-only `NOT_ADOPTED` marker. It does not use a deployment database,
network provider, worker or screenshot.

## Candidate decision forms

The candidate workspace also provides explicit creation and revision sheets when
its list read is usable. A revision freezes the displayed candidate, physical
revision and version; the request uses the observed version as `If-Match` and the
server rechecks its retained chain. The stable security cannot be changed on a
revision. A failed or paused list read, or an exhausted candidate version,
prevents starting a revision. Each form requires a fresh change reason and a
separate acknowledgment that this is review only. Choosing `DISMISSED` records an
append-only decision, not deletion, event withdrawal or a receipt reversal.

A user may browse bounded pages of recorded v1 observations for the explicitly
selected security, then add a source only by an explicit choice. The picker copies
only the observation UUID and original `source_sha256`; it never fills candidate
terms, a basis declaration or the required individual association reason. Unknown
values remain unknown and an explicit source zero is displayed as zero, not copied
into the candidate. Duplicate observation identities, including different UUID
letter case, cannot be selected twice. A stale, paused, malformed or foreign-security
source page cannot be used for a new selection. Old-source omission counts are not
coverage claims. Alternatively, the user can enter observation UUID and hash
manually; a link opens the source-observation workspace in another tab for review.
For each source, the owner can also browse retained basis declarations scoped to
the exact security, observation UUID and source hash, and explicitly select one
physical declaration ID. The picker shows the owner's citation, declared dates and
exact split-ratio strings, but does not establish that the declaration remains
current or prove complete market history. It rejects inconsistent scope, action
identity/date/direction or duplicate declarations; the server rechecks the actual
source and action chain on a new write. The legacy declaration DTO exposes observed
action versions as JSON numbers that can exceed JavaScript's safe integer range;
the picker deliberately neither displays those versions as exact nor sends them
back. Selecting a declaration never fills the candidate's terms or the association
reason. IDs may still be entered manually. Both source and basis picker reads keep
their form-derived scopes and results only in mounted component memory, not query
caches or browser storage; changing scope aborts the old request, and reconnecting
requires a fresh successful read before selection. If the user later changes the security,
observation or hash, previously entered data is retained for review rather than
silently removed, and the server rejects a stale or mismatched basis.

After at least two distinct valid source/hash pins are listed, the owner may
explicitly open a source comparison. It sends only the selected security and pins
to the protected suggestion endpoint; it does not change proposed terms, basis IDs
or association reasons. The browser validates the exact selected identities,
hashes, provider lineage, bounded ordered hint graph and review-only scope before
display. It preserves unsupported `source_currency`, displays at most 25 hints per
local page, and does not interpret a missing hint as a complete history. Source
selection changes immediately close the result and abort an in-flight request;
closing the panel also aborts it. The form-derived request, results and temporary
header stay in component/request memory, not local/session storage, IndexedDB or
query/mutation caches; the normal session and CSRF cookies still apply. Offline,
loading and error states hide old results, and reconnecting rechecks the same
explicit selection. The comparison is not a match, document verification,
eligibility or payment.

Old associations are displayed for explicit review and can be edited or removed. A stale or
mismatched source/basis is rejected by the server; to dismiss after a basis has
become stale, explicitly remove that reference. An empty match list requires its
own confirmation, which is reset after removing the final association. Duplicate
observations or basis-declaration IDs, including differently cased UUID spellings,
invalid UUIDs, oversized UTF-8 association payloads and invalid
amounts are rejected before writing. Empty dates, amount and currency stay unknown;
zero must be entered explicitly. No quote currency or guessed date is inserted.

Requests use the authenticated session, CSRF and idempotency headers already
required by the candidate API; this form does not claim server-enforced recent
password reauthentication. An uncertain retry keeps the same in-memory intent key;
normalization for comparing equivalent exact decimal spellings uses strings only,
and the entered decimal string is still sent unchanged. Changing the actual
submitted intent generates a new key. The returned stable/physical IDs, version,
terms, source pins and review-only labels are checked before closing. A successful
response may be an old idempotent replay, not the current version. Form input and
keys are not placed in browser storage or mutation caches; do not close an
uncertain form without checking history.

The separate `npm run test:e2e:candidate-write` fixture runs a new isolated
application and real browser. It uses one synthetic manually cited source, tests
create/revise/dismiss, exact source/hash pins, unknown currency, explicit zero,
pending-close protection, a held/lost response and historical zero-write replay,
a 412 competing revision, and zero-write replay after an equivalent decimal
reformat. It checks unchanged event, entitlement, receipt, projection, cash,
trade, job and upstream-attempt tables and uses no network provider, worker,
deployment data or screenshot.

`npm run test:e2e:candidate-source-picker` uses a fresh synthetic application and
real browser to check same-security no-store source reads, exact observation/hash
selection, explicit association reason, preserved unknown candidate terms,
responsive and busy-close behavior, and a held/lost response followed by
zero-write historical replay. Changing the selected security preserves the entered
pins; the server rejects the mismatched source without writes. Financial and
reference-FX tables start and remain empty. The test uses no network provider,
worker, deployment data or screenshot.

`npm run test:e2e:candidate-basis-picker` uses a new isolated synthetic application
and real browser. It checks a manually cited split-adjusted observation, an explicit
basis declaration with a real synthetic action and exact INT64-limit ratio strings,
no-store scoped reads, withheld private citation URL, responsive/busy-close behavior
and unchanged-key zero-write replay after a later action revision made through the
actual action editor with its exact If-Match pin. Selecting that
historical declaration for a new candidate after the action changes returns 409
without writing and preserves the form. Synthetic cash, trade, receipt, projection
and reference-FX tables start and remain empty. The test uses no network provider,
worker, deployment data or screenshot.

## Create a distinct event from a candidate

For an `OPEN` candidate with an explicit ex-date, DPS and event currency, the
workspace offers a separate, reauthenticated decision to create a **new distinct**
event. Zero DPS is accepted only when explicitly recorded. The sheet freezes the
candidate's stable ID, physical revision ID, version and displayed terms. Before
opening it, the browser checks that the historical comparison's observations and
basis IDs correspond to the explicit matches; the server remains authoritative
and revalidates the current candidate, source and basis inside the writer. Conflict
or incomplete comparison is displayed as such and is not silently promoted to
verification. The owner supplies a reason and separately confirms both the distinct
event choice and the absence of document verification or financial eligibility.

The form links to the event workspace for a manual review of existing events:
`NOT_ADOPTED` is not a linkage lookup. The server rejects an attempt to link the
same stable candidate to a different event, including after later candidate
revisions. A stale or dismissed candidate is rejected without replacing the owner's
input. The event response is checked against the frozen candidate, physical source
revision, complete terms and historical comparison. A lost response keeps the same
body and in-memory idempotency key for an unchanged retry; the response may be a
historical replay, not the current event state. No password, decision input or key
is placed in browser storage or mutation caches. Creating an event neither confirms
source documents nor grants ownership, income, projection or receipt authority.

`npm run test:e2e:candidate-event-create` uses an isolated synthetic application,
manually cited source and real browser to verify password confirmation, exact
candidate/source pins, responsive and busy-close behavior, a held/lost response,
zero-write historical replay after dismissal, an already-associated candidate's
409, and a competing revision's 412. The synthetic financial and reference-FX
tables start and remain empty; no worker, network provider, deployment data or
screenshot is used.

## Associate a candidate with an existing event

In `/dividends`, an unlocked, non-withdrawn event with valid terms and a separately
loaded matching rejection state offers an explicit candidate-association sheet.
A failed, paused or refreshing event-list read prevents starting this action. The
sheet freezes the event ID, physical revision, version and any observed rejection;
it then loads bounded pages of `OPEN` candidates for the same security. A candidate
is never selected automatically. Each choice shows its exact terms and physical
identity, with expandable source UUID/hash/basis/reason and historical comparison.
The response-only `NOT_ADOPTED` label is not a linkage lookup. Incomplete candidates
and inconsistent source/comparison graphs cannot be selected. A failed, paused or
refreshing candidate read disables selection. Event, rejection and candidate are
separate reads, not one snapshot; the server rechecks all relevant scopes on write.

After a choice, the sheet freezes the selected candidate and shows old and new
terms. The owner supplies a reason and independently confirms the association, the
no-grant boundary and, if applicable, explicit resolution of the displayed rejection.
The request pins the event revision and `If-Match` version, candidate stable and
physical IDs and version, and the observed rejection ID or null. It uses the
protected recent-password, CSRF and idempotency workflow. The returned event must
match the same stable event, a new physical revision, the exact candidate terms,
source comparison and no-grant labels. The new revision uses candidate source
associations instead of copying the old event citation; the earlier citation remains
in history. Locked or withdrawn events cannot be replaced this way. A later rejection,
candidate change or existing entitlement/projection history can block the decision;
input remains available and financial history is not rewritten.

An unconfirmed response keeps the original body and key in memory for an unchanged
retry. A successful replay can be historical even after later candidate or event
revisions; read the event and independent rejection again for current state. No
password, association input or key is placed in browser storage or mutation caches.
This records an owner decision, not document verification, proof of ownership,
confirmed income or a receipt.

`npm run test:e2e:candidate-event-match` uses an isolated synthetic application,
manually cited source and real Chromium to exercise explicit source review,
reauthentication, physical event/candidate/rejection pins, held/lost response and
historical zero-write replay after later revisions. It also checks a competing
rejection 409, a competing candidate revision 412, input retention, busy-close,
responsive widths and synthetic financial/reference-FX tables that start and remain
empty. No network provider, worker, deployment data or screenshot is used.

## Checks and remaining work

`uv run pytest tests/test_dividend_candidates.py tests/test_dividend_evidence.py`
checks same-day multiple distributions, nearby-date review, possible provider-ID
revisions, exact amount/currency preservation, UNKNOWN basis, Yahoo lineage,
permutations, frozen-copy validation and the 100-source bound. An actual captured
v1 EODHD mock response is also reloaded from SQLite and passed through the pure
function while the complete database remains unchanged and no provider HTTP client
is constructed by suggestion. This is not a live provider request.

`uv run pytest tests/test_dividend_observation_suggestions_api.py` exercises the
protected explicit-selection API against synthetic captured sources, including the
100-source bound, private scope errors and rolled-back same-connection changes.
It does not perform a live provider request.

`uv run pytest tests/test_dividend_candidate_migration.py` checks empty upgrade,
preservation/rollback, version fencing, immutable history, source/basis scope,
nullable/exact financial values, malformed JSON and the byte/entry limits.
`uv run pytest tests/test_dividend_candidate_service.py` additionally exercises the
internal audited writer, historical replay, stale action fences, cross-owner and
corrupt-history rejection, concurrent revisions, exact comparison, 100 explicit
matches and an actual mock-HTTP source capture. It does not claim a live request.
`uv run pytest tests/test_candidate_api.py` checks owner/session/CSRF protection,
server-minted identities, exact terms, CAS, concurrent idempotency, historical
replay, tamper rejection, scope corruption, limits and physical keyset pages.

The [protected candidate-adoption endpoints](EVENTS.md#protected-candidate-adoption)
let the owner create a distinct event or explicitly associate the current candidate
with one selected existing event. Both candidate identity and physical revision are
pinned and revalidated; the review response's `NOT_ADOPTED` label is still not a
linkage query. Adoption records an owner decision, not verified market history,
eligible shares, confirmed income or a receipt. The source workspace separately
supports [explicit basis declaration creation](BASIS.md#create-a-declaration-in-the-browser).
Atomic entitlement rebuilding, verification and the actual receipt workflow remain
unfinished.
