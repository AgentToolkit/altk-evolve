# Automatic Langfuse ingestion

The administrator constructs `LangfuseSourceConfig`, `LangfuseSource`, a shared
`PostgresSourceStore(connect)`, and `SourceIngestor(source, store, learning_service,
client)` before admitting requests. Register the same source in `SourceRegistry`.
Run `ingestor.run_once(worker_id)` periodically; provide one exclusively owned,
preinitialized Evolve client for each ingestor. Close the source HTTP client at
shutdown. Multiple replicas share the same database and configuration. This is
an external-history connector, not a managed conversation archive.

Configuration requires a fixed `source_id`, `base_url`, `project_id`, server-only
`public_key`/`secret_key`, `processing_profile: {id, revision?}`, and `bindings`.
Each binding maps one `source_user_id` to all four trusted fields `tenant_id`,
`namespace_id`, `subject_id`, `application_id`. The mapping is an administrative
assertion about the authenticated source's identity conventions; arbitrary
metadata never chooses an Evolve scope. Protect Langfuse ingestion credentials
and arrange upstream identity attribution accordingly. Keys must not be exposed
in management UI responses. HTTPS with normal certificate verification is the
default; `allow_http` is an explicit local deployment exception. Redirects are
not followed. A binding/configuration change under the same source ID requires
an explicit migration; credential rotation alone does not change the binding.

Canonical messages come only from v2 root observation `output.messages`, with
stable native message IDs. Completed turns already present in root input are
context. Input must be an exact prefix of output. Child CHAIN/GENERATION/TOOL
observations are never concatenated. Assistant tool calls, their matching tool
results and final assistant response stay together. A partial unit waits; an
oversized unit produces operational failure rather than truncation. A root can
become ready on `endTime`, inactivity, maximum age, or maximum event count. The
unit of durable learning is a completed turn with bounded prior-turn context;
root completion does not imply task success.

The optional `outcome_score_name` selects exactly one Boolean **trace** score
from Langfuse v4's `/api/public/v3/scores`. Without an explicit score, outcome is
unknown. Late scores change the contribution revision. Ambiguous scores and
missing previously observed scores are retryable operational failures. No
success is inferred from `endTime`, tool execution or a final response.

PostgreSQL leases use database time and a fencing epoch. Each learning job is
durably accepted before its event checkpoint is written. A crash between those
steps redelivers the same deterministic identity to the idempotent job queue.
Only accepted events, hashes, source identifiers and operational cursors are
stored in connector tables; raw input belongs to the queue's bounded retention.
An incomplete observation is durably watched before discovery progresses.
Discovery pages preserve opaque cursors even for empty pages, and pin the scan
window across pages. Overlap catches recent late arrivals; all discovered
observations are also revisited by ID in a fair bounded watch rotation, so
continuations and corrections are not restricted to that lookback. Previously
undiscovered backdated imports older than the discovery overlap require an
explicit administrative rescan; Langfuse listing is not a complete changefeed.

Evidence readback independently fetches the original root observation and
selects exactly the referenced contributing and context event IDs in original
order. Appending unrelated events does not change its canonical range digest.
Transient outage, a missing row, or a missing event returns `unavailable`; the
verification service preserves previously verified memories according to its
outage policy. Operational health is available from `store.state(source_id)`;
expose only error code/check times to ordinary management clients.

Deletion needs an authoritative signal. A trusted administrative changefeed
handler can call `store.record_deletion(source_id, scope, observation_id,
conversation_id, receipt_id)` after authenticating the source receipt. There is
no public caller-controlled deletion URL or automatic tombstone from listing
absence. The ingestor wires the source adapter to this durable receipt store;
verification then receives `deleted` for the exact scoped observation. A
correction with existing referenced events is detected from current content.
Missing referenced events without a receipt remain unavailable. Receipt
reversal/restoration and source identity migrations require explicit admin
handling; they are intentionally not inferred from eventual-consistency reads.

Run tests against a **disposable** PostgreSQL database:

```sh
EVOLVE_SOURCE_TEST_DSN=postgresql://... uv run pytest -v tests/test_learning_sources.py -m 'unit or e2e'
```

The tests truncate their source and learning queue tables. Never point this DSN
at a deployed Evolve database.

## Application partition and source operations

Source application attribution is required by default. A binding's optional
`source_application_id` defaults to its target `application_id`; together with
`source_user_id` it identifies one mapping. `application_metadata_key` defaults
to `application_id`. Root metadata must contain that exact source application.
The connector requests the full configured metadata value and enforces it for
admission, evidence readback, and deletion. To declare that an entire Langfuse
project belongs to one application, an administrator must explicitly configure
`project_application_id`; missing metadata is otherwise denied. Two
applications sharing a project, user and conversation cannot cross this mapping.
Default polling is 30 seconds with 10 watched observations per round; tune
`poll_seconds` and `watch_limit` to the source's rate limits. Operational errors
back off at least 60 seconds. IDs/hashes are retained for deduplication and old
observation revalidation; no connector message-body archive is created.

`source.delete_reference(scope, reference, receipt_id, confirmer=callback)` is
an **administrator-only host action**, also restricted to the caller's exact
mapped scope. `receipt_id` is an idempotency key, not caller-supplied evidence.
The source resolves the registered observation's trace and checks every current
root for known, matching user/application ownership. It persists the verified
intent before making a real Langfuse DELETE request. Retries recheck roots,
reject new/foreign roots, and can safely retry the fixed trace ID after a lost
response. A non-success response leaves a pending operation and never creates a
confirmed tombstone. Successful DELETE acknowledgement is authoritative even
while Langfuse performs asynchronous physical deletion. Uncertain requests are
retried from the durable intent; listing absence is never substituted for an
acknowledgement. Preflight and remote deletion are not a distributed transaction;
source ingestion credentials must enforce trusted trace ownership conventions.

The per-call `confirmer(operation)` must integrate the serving host's
`EvidenceService.confirm_deletion`: for each verified `operation['roots']`
(`id`, `sessionId`), use `store.write_deletion(conn, source_id, scope, id,
sessionId, operation_id)` as its `on_delete` callback. This records the source
receipt while withdrawing matching memory supports and purging/fencing queued
input in the same namespace transaction. After all affected roots complete,
call `store.confirm_deletion(operation)` to finalize the operation. An ingestor
accepts `deletion_confirmer=` bound to its own exclusively owned client for
pending-operation retries; an HTTP handler passes a callback bound to its
borrowed request client. Do not mutate a global callback or share those clients
concurrently. Library-only callers without a confirmer get a tombstone but must
arrange serving withdrawal separately.

`source.assert_current(scope, reference, conn)` performs SQL only inside evidence
publication. It shares a source-row lock with confirmed deletion and observed-range writes,
so a slow model cannot publish after a committed deletion receipt or a known
correction. Source fetch registers exact range IDs/digests; ingestion recomputes
those ranges before accepting corrected jobs. Older observed timestamps cannot
roll that fence backward. Raw message bodies are not retained. Unknown remote
corrections are detected on later source reads; no atomic transaction across Langfuse and
Evolve is claimed. Source deletion operation records contain trusted identifiers
and may be projected as operation ID/status/affected count, not raw internal rows.

The opt-in `tests/test_learning_langfuse_live.py` additionally uses an explicit
`EVOLVE_LANGFUSE_TEST_CONFIG` JSON path. It creates a unique synthetic OTLP trace,
completes a missing tool result, corrects root output, adds a late Boolean score,
and deletes only that trace through the source operation. Langfuse v4 can return
multiple physical rows before background merges and can briefly lag IO reads;
exact-ID reads follow pagination and select the latest consistent revision.
The test waits for observable source updates rather than assuming linearizable
read-after-write behavior. Keep the config file private and outside git.

## Immediate known-correction withdrawal

Serving hosts must supply `SourceIngestor(..., correction_handler=callback)`.
The callback receives `(scope, source_id, conversation_id, source_ref,
invalidated_digests, on_change)` and calls
`EvidenceService.confirm_correction(..., invalidated_digests=invalidated_digests,
client=exclusive_worker_client, on_change=on_change)`. Old exact-range digests
identify the affected supports and queued input; unrelated appended context does
not invalidate unchanged evidence ranges. The source SQL callback checks the
expected prior root version/digest, records the new range fence and acknowledges
pending invalidations inside the same namespace transaction as serving-state
withdrawal. Corrected evidence may contain counterevidence, so alternate verified
support does not automatically keep the aggregate serving before reassessment.
Model reassessment remains outside that transaction.

Admission registers evidence ranges before durable acceptance, including ranges
whose candidates have not yet been verified. This lets the correction transition
purge and fence old queued input. Evidence readback that discovers a correction
persists the old digest in a content-free pending table. The ingestion worker
retries those correction callbacks before making source network calls, including
after a crash or during a later outage. A failed namespace commit leaves the
invalidation pending. Confirmed deletion supersedes pending corrections. Clients
without this callback retain SQL publication fencing but must not advertise
immediate serving withdrawal; periodic revalidation alone is insufficient.
