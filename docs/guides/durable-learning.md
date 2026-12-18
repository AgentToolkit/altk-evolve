# Durable learning jobs (PostgreSQL preview)

`altk_evolve.learning` wraps the existing processing manager with durable acceptance,
scoped receipts, bounded retries, captured input and fenced commits. It is a Python
service contract; applications can expose it through their authenticated transports.
This increment does not add a connector, a management UI, a new processing engine,
or a complete local filesystem/SQLite job store.

## Host integration

Construct `PostgresLearningStore(connect)` with a callable returning a fresh
psycopg connection. The jobs and the entity backend must use the **same PostgreSQL
database**. Initialize the store before admitting requests. Supply a server-owned
`allowed_profiles` collection; unknown/disallowed profile IDs are rejected before
lookup. Profiles are currently database-global, so hosts must authorize their use.

```python
from altk_evolve.learning import LearningScope, LearningService, PostgresLearningStore

store = PostgresLearningStore(connect)
service = LearningService(store, allowed_profiles={"approved-learning"})
scope = LearningScope("tenant", "namespace", "trusted-user", "configured-application")
receipt = service.submit(scope, validated_submission, client=exclusive_request_client)
job = service.get(scope, receipt.job_id)
```

`submit(..., client=...)` and `run_once(worker_id, client=...)` borrow an exclusive,
preinitialized host-owned EvolveClient without closing it. The host must initialize
clients before serving because construction can alter process-global hooks. Use a
dedicated client per worker; never concurrently share a client with request handlers.
An optional `client_factory(scope)` is available for standalone callers that want
the service to create and close each client. Do not use that fallback in a serving
host with shared hook state.

The host supervises a bounded poll loop calling `run_once` independently of agents.
Each execution renews its own lease. Stop admitting new polls during shutdown; model
calls are not forcibly interrupted. A lost/expired claim cannot publish even if
its model request eventually returns. Database connectivity and the host's worker
health must be surfaced by the deployment's own health policy.

`get`, `list`, `cancel`, and `retry` always receive trusted scope. Cancellation and
explicit retry require the latest `expected_revision`. The receipt contains no
raw input, worker token, credential or provider response. `run_once` is a trusted
worker method and is never a public transport operation.

## Submission identity and plans

A `LearningSubmission` contains `submission_id`, `trajectory` (the existing
`Trajectory` format with a mandatory `TrajectoryBatch`), `processing_profile`
(`ProfileReference`), and `evidence` (`EvidenceReference`). Evidence must match the
batch's source, conversation and revision. Contributing event IDs are nonempty,
unique and disjoint from supporting-context event IDs. `source_ref` is opaque;
the service never fetches an arbitrary URL from the submission.

The host supplies tenant, namespace, subject and application. It must not derive
those privileges from the request body. Batch scope is overwritten from that trusted
identity before hashing/checkpointing. Input metadata cannot override identity,
protection or learning provenance. Output ownership is stamped from trusted scope.

Durable submissions currently reject batch aliases and alias revisions; adapters must
supply one canonical contribution identity. The existing synchronous processing
manager's alias support is unchanged.

A contribution binds trusted scope plus source, conversation, batch ID and revision
to a canonical input/evidence digest excluding delivery ID and requested profile.
A new delivery ID for identical input returns the original receipt and result refs,
even if the profile changed. Changed input for that contribution conflicts. Every
secondary delivery ID is also retained and cannot later be reused with other input.
Bindings survive payload purge. Intentional replay requires a new server-authorized
application/replay scope; changing delivery or profile does not replay a contribution.

A canonical SHA-256 digest of the normalized request detects ID reuse with changed
input. Identical requests return the first receipt, including after profile updates
or payload expiry. The captured profile manifest/revision remains immutable. A new
profile revision does not replay completed contributions; existing per-processor
checkpoint semantics are retained. Source correction requires a new revision and
submission ID. The caller-declared evidence digest is a source identifier, not proof
of authenticity or semantic support.

Existing experimental queues created before contribution bindings must undergo an
explicit migration before startup; the store fails closed for unbound jobs rather
than silently admitting duplicates. There is no automatic reconstruction from an
expired raw-input snapshot. Fresh databases initialize all bindings atomically.

## Commit and recovery guarantees

Generation, hooks and embedding preparation remain outside SQL commit transactions.
The existing short namespace transaction locks and checks the current job epoch,
worker, running state, lease deadline and input expiry using database time. It then
atomically publishes each processor's outputs, checkpoint and job progress. Claim,
cancellation and takeover serialize against that job row. Lock ordering is namespace
commit lock followed by job row; job maintenance never takes the namespace lock.

A crash after one processor commits is recovered through its checkpoint. Final job
completion is recoverable independently; it is not evidence that an LLM ran only
once. Automatic transient retries are bounded; terminal failures can be explicitly
retried while input remains retained. Each explicit retry grants a fresh bounded
attempt budget without discarding completed checkpoints. Cancellation does not undo
already committed processor contributions.

## Pending evidence and serving

The learning worker records lineage and stages candidate memories. It does **not** itself verify
that a source passage supports a generated claim. The optional [evidence service](evidence-history.md)
performs independent current-source and semantic verification before publication. New outputs have
`metadata.learning.verification="pending"`, and receipts initially report
`result_status="pending_evidence"`. `succeeded` means processing completed, not that
a memory became authoritative.

Candidates are append-only: a processor's request for conflict resolution is disabled
during staging so it cannot modify or delete an existing verified memory. Normal
backend `search_entities` excludes learning records unless verification is explicitly
`verified`; native MCP reads using that method inherit the guard. Administrative
`scan_entities` retains access for authorized review. Legacy records lacking learning
metadata keep their previous behavior; that is compatibility, not a provenance
assurance. The authorized evidence service validates support, preserves lineage and consolidates candidates. Manually flipping metadata is not
that workflow. Its source correction/deletion and outage behavior are documented in the evidence/history guide.

## Input lifecycle and encryption limitation

Input snapshots are **plaintext JSONB at the application layer**. This service does
not encrypt them with an application key. Deployments must explicitly configure
appropriate database, volume, network and backup protection; do not present this
preview as encrypted-input storage. PostgreSQL TLS settings remain the host's
responsibility.

Default TTL is 24 hours, configurable from one second through seven days. Maximum
request bytes default to 1 MiB, capped at 16 MiB; messages/context and evidence IDs
are separately bounded. Expiry removes the payload column's raw messages/context,
fences active work, and marks unfinished eligible jobs `expired`. Finished receipts, bounded source evidence references
and deduplication digests survive (including jobs that generated no output). Polling and status reads perform expiry maintenance;
a stopped service needs a supervised maintenance invocation to enforce its wall-clock
purge schedule. TTL is not a promise of deletion from backups, WAL, logs or external
tracing systems. Retry after payload purge is rejected; no implicit source refetch
reconstructs potentially changed input.

## Validation

The PostgreSQL tests create and drop their own dedicated database from
`EVOLVE_LEARNING_TEST_DSN`, which must identify a **disposable** administrator server.
They use deterministic processors and embeddings to inspect real transaction behavior:
concurrent duplicate acceptance, cross-scope denial, stale-worker return, checkpoint
recovery, cancellation, expiry/purge, bounded retries, and pending-output serving.
The processing regression suite remains the existing engine's compatibility check.
A real model, connector ingestion, multiple cluster replicas and local durable
storage require additional end-to-end qualification.
