# Verified learning and managed history

The learning worker stages candidates. `EvidenceService` is the independent publication
worker: it fetches current source evidence, checks versions and semantic support,
and publishes only accepted assessments. Both workers borrow exclusively owned,
preinitialized clients. Neither constructs an EvolveClient per job.

## Registered sources

An administrator registers a `SourceAdapter` in `SourceRegistry`. The adapter's
`fetch(scope, reference)` must authorize the source against all trusted identity
fields before returning a `SourceSnapshot`. Submitted source references are opaque
identifiers, never URLs for arbitrary network fetching. Registry responses are
bounded to 1 MiB. Credentials and source mapping stay in adapter configuration.

A snapshot contains `status` (`available`, `deleted`, `unavailable`), source and
conversation IDs, the current range revision, ordered `SourceEvent` objects, and an
optional explicit `TrajectoryOutcome`. Each event carries an ID, native message
(role/content/tool calls/results), and a source pointer. `snapshot_digest(events,
outcome)` hashes canonical JSON with exactly `events` and `outcome` keys, including
all message fields and pointers. It excludes snapshot status/revision. A digest is
an identity check, not an authenticity or semantic-support proof. Unrelated appended
events must not change a previously referenced range's digest.

Missing observations and request failures are unavailable, not deletion. Only an
authoritative tombstone/deletion receipt establishes deletion. Optional adapter
`assert_current(scope, reference, conn)` runs **SQL only** on the same database inside
the entity commit transaction; it can fence local snapshots/deletion receipts. No
remote source transaction or globally instantaneous correction detection is claimed.
External corrections are observed by the next source poll/current-range fetch.

## Semantic assessment and publication

`ModelSupportJudge(model, custom_llm_provider=...)` uses the native model transport
and LLM-egress hooks. The configured provider must support JSON-object response mode;
it first extracts source actors, actions and targets without seeing the candidate. A second
call compares every candidate clause with these relationships and the original events.
This separates source extraction from candidate evaluation and explicitly checks for
changed identifier roles and invented recovery steps. Malformed extraction fails closed;
malformed final assessments retry at most three times. Its structured assessment must cover the entire claim, classify
it as direct or inferred, and cite exact quotes from specific events. The service
independently checks each quote's verbatim presence. Personal facts require newly
contributed user-authored evidence; assistant assertions and supporting context alone
cannot establish another independent personal-fact contribution. Inferred lessons
require an explicit source outcome. A completed response does not imply success.

This is a model assessment with checked source spans, not a mathematical proof of
truth. A model can still make semantic mistakes; real-model adversarial evaluation
is distinct from deterministic transaction/validation tests. Unsupported, incomplete,
invalid-quote, corrected and deleted evidence cannot publish a candidate. New
candidates with unavailable sources remain pending. An outage preserves previously
verified support and serving without an unavailable label or an invented grace
period. Source/assessment failures are operational errors, not fabricated deletion.

Only event IDs, source references, revisions, span offsets, quote hashes, classification
and decision times are retained in support metadata. `inspect` separately authorizes
and fetches current sources before returning exact quote text. Stale or unavailable
snapshots return no quote text. Derived-memory ownership never bypasses source
permission checks. The inspection result includes the candidate claim and entity
type; ordinary retrieval excludes candidates.

Publication uses the existing namespace transaction and optimistic entity comparison.
Network reads, model calls, policy hooks and embedding preparation finish outside
that transaction. Content editing resets supports to pending atomically with the
new content/embedding. New publication invokes native conflict resolution against
bounded scoped vector neighbors plus every exact duplicate. Embeddings and model
work occur outside SQL; the identical candidate probe is repeated under the namespace
lock to reject concurrent publication changes. Unrelated total memory counts do not
stop learning; oversized exact-duplicate/reconciliation input requires review. Any
proposed merged claim is assessed again, never inheriting verification from a different
claim. Consolidation reassesses imported evidence against the full
target claim, retains support/processing lineage, and withdraws source records in
the same transaction; it never blindly transfers a source's previous decision to a
different target. Corrected source snapshots remain available as counterevidence in
combined assessment, so an old surviving reference cannot automatically override a
contradiction. Without explicit source-internal causal ordering, contradictory branches
remain withdrawn for review. Administrative records remain available for review.

`run_once(worker_id, client=..., limit=10, interval_seconds=60, lease_seconds=300)`
leases bounded periodic work from durable job receipts. Scopes come from immutable
receipt identity, not candidate metadata. It skips model reassessment for unchanged,
previously verified or unsupported claim/range pairs under the same judge policy version, but still checks current source availability
and revision. ModelSupportJudge versions include its policy, configured model and provider;
a changed version triggers reassessment of support and combined verdicts on the next
available-source check. Custom judges without a version retain the existing cache behavior.
A policy upgrade does not withdraw previously verified memories during a source outage.
Terminal negative verdicts are cached too: periodic polling cannot retry the same
evidence until the model eventually accepts it. A changed claim, source or version
requires a fresh assessment; pending work and operational failures remain retryable. Prior combined verdicts survive source outages; incomplete evidence
cannot revive a previously withdrawn claim. Slow duplicate poll work is harmless at publication because entity
comparison rejects stale decisions. Content-free worker error codes record forbidden
sources and unavailable model/source reads without stopping unrelated learning.

Administrator-only `confirm_deletion(..., on_delete=sql_callback)` and
`confirm_correction(..., invalidated_digests=old_range_digests, on_change=sql_callback)`
commit source receipts, affected serving withdrawals, and matching temporary-input
purge/claim fencing together. Callbacks use only the supplied connection. The lock
order is namespace then source; no model/network call runs there. Correction forces
review even with alternate previously verified support until combined current evidence
is assessed. An unchanged appended range has no invalidated digest and is not withdrawn.

Job `status` remains processing status. `result_states` records each result's validity;
`result_status` is `pending_evidence`, `verified`, `withdrawn`, `mixed`, or `empty`.
Those projections update atomically with evidence publication/edit/consolidation.
Additive schema initialization upgrades earlier job tables with `ALTER TABLE ... ADD
COLUMN IF NOT EXISTS`; it does not discard receipts or contribution bindings.

## Managed history without a tracing service

`ManagedHistoryService(store, learning, evidence, source_id="managed")` registers
itself as the authoritative source adapter. `save(scope, submission, client=...)`
archives normalized source events and accepts the job in one PostgreSQL transaction.
It overwrites source identity/reference/digest with server-derived values. Event IDs
must map one-to-one, in order, to new messages and supporting context. The same
processing profiles/checkpoints/worker run in managed and external modes.

`get(scope, conversation_id)` returns the current archived ranges; `list(scope,
limit=50, offset=0)` returns content-free conversation summaries. `delete(scope,
conversation_id, client=...)` atomically tombstones/clears source payloads, purges and
fences retained matching job inputs, and withdraws unsupported derived memories.
Other verified evidence can preserve serving. Minimal tombstones and job receipts
remain for deduplication; replaying a deleted accepted submission does not resurrect
history. Source correction and affected serving withdrawal also commit atomically.
Concurrent memory changes cause an explicit conflict and require retry.

Managed archives intentionally retain conversations until explicitly deleted (or
an administrator invokes the same delete operation under its retention policy).
They are plaintext JSONB at the application layer and distinct from bounded external
job inputs. No application encryption, backup/WAL erasure, or automatic history
retention duration is implied. Mutations are bounded to 10,000 scoped learning
memories and fail explicitly beyond that bound; a larger deployment needs a paged
maintenance protocol. A local Docker Compose runtime with PostgreSQL uses this same
durable engine without Langfuse, Kubernetes or enterprise authentication. Existing
native filesystem/SQLite library compatibility is unchanged; there is no claim of
atomic cross-store durable jobs on those backends.

The built-in `evolve.facts` processor reuses native fact extraction and protection
hooks for new nonempty user messages only. Its captured profile config pins model,
provider and categorization settings. `evolve.guidelines` remains the existing
outcome-aware guideline processor. Hosts may combine both in an authorized profile.
Known memory-retrieval tool results and their assistant echoes are excluded from
fresh evidence. Supporting context alone cannot count as a new fact contribution.
Native fact recall returns additive entity IDs/revisions and `attribution="retrieved"`;
that describes retrieval, not subsequent use by a model. `schema.core.content_revision`
hashes type/content only; fact and guideline attribution share that stable revision
without depending on access timestamps or missing legacy revision metadata.
