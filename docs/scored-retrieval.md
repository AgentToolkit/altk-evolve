# Opt-in scored retrieval

The existing `search_entities`, `retrieve_user_facts`, `get_guidelines`, and
`get_guidelines_with_attribution` behavior remains unchanged when new options are
omitted. In particular, CUGA's existing calls and fact-response shape are preserved.
No default threshold is introduced.

PostgreSQL adds `EvolveClient.search_entities_scored(namespace_id, query,
filters=None, limit=10, min_similarity=None)`. It returns `ScoredEntity` objects
with an `entity` and query-dependent cosine `similarity` in [-1, 1]. Scores are
not persisted as entity metadata and are not confidence or factual accuracy.
Other storage backends explicitly reject scored retrieval until they implement
this capability; they do not invent scores or silently ignore thresholds.

The native MCP `retrieve_user_facts` and personal REST `GET /api/memory/facts`
accept optional `include_scores` and `min_similarity`. Either option selects the
scored path and requires a nonblank query. Responses retain the usual fields and
add `similarity_metric: "cosine"` and `entity_scores: {entity_id: score}`. A threshold
implicitly returns scores, even without `include_scores=true`. REST rejects invalid
arguments with 422 and an unsupported store with 501.

The standalone runtime also exposes these options on `retrieve_guidelines`
through its existing MCP tool and REST action. Caller identity/application filters
remain host-controlled. No new operator CRD or private hub responsibility is added.

`limit` is a ceiling. The minimum is inclusive; results below it are omitted, and
zero results stay empty. The opt-in fact path never retries without a query or
falls back to another user. The legacy fallback remains only for legacy calls.
PostgreSQL ranks within the authorized, evidence-servable population before taking
the limit. Read hooks see only qualified results and may further redact/remove them;
removed results are not refilled. Scores describe the indexed content before any
read-time redaction. Scores themselves are returned only for surviving entities.

Choose thresholds empirically for the embedding model, query formulation and
memory population. A high cutoff can remove the most useful guideline. Do not
interpret a value such as 0.7 as a 70% probability of relevance.

Validation: unit coverage for old response/fallback compatibility, invalid inputs,
scoped empty results, hook redaction, and REST behavior; standalone transport tests
for scoped scores; deterministic live pgvector checks for exact scores, threshold,
limit, evidence eligibility and user/application isolation. The PoC's query and
agent experiments are documented in its `docs/bookshop-query-experiment.md`.
