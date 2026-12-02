"""Cluster guideline entities by the similarity of their task descriptions or of their own text."""

from __future__ import annotations

import hashlib
import json
import logging
from functools import lru_cache
from pathlib import Path
from typing import Literal, get_args

import numpy as np
from jinja2 import Template
from litellm import completion, get_supported_openai_params, supports_response_schema
from altk_evolve.embeddings import EmbeddingModel, get_embedding_model

from altk_evolve.config.evolve import evolve_config
from altk_evolve.config.llm import llm_settings
from altk_evolve.hooks.manager import dispatch_llm_pre_call
from altk_evolve.llm.guidelines.trigger_rule import TRIGGER_MERGE_RULE
from altk_evolve.schema.core import RecordedEntity
from altk_evolve.schema.exceptions import EvolveException
from altk_evolve.schema.guidelines import (
    DEFAULT_GUIDELINE_CATEGORY,
    ConsolidatedGuideline,
    ConsolidatedGuidelineResponse,
    Evidence,
    Guideline,
    resolve_guideline_category,
)
from altk_evolve.hooks.plugins.identity import is_merged_from_entry
from altk_evolve.utils.utils import clean_llm_response, serialize_content

logger = logging.getLogger(__name__)

MAX_CLUSTER_ENTITIES = 5000

# What clustering embeds: the task a guideline was learned on (the default), or the
# guideline's own text, so the same advice learned on dissimilar tasks can merge.
ClusteringKey = Literal["task_description", "guideline_text"]
CLUSTERING_KEYS: tuple[str, ...] = get_args(ClusteringKey)

_COMBINE_GUIDELINES_TEMPLATE = Template((Path(__file__).parent / "prompts/combine_guidelines.jinja2").read_text())


@lru_cache(maxsize=4)
def _get_sentence_transformer(model_name: str) -> EmbeddingModel:
    return get_embedding_model(model_name)


def _union_find(n: int, pairs: list[tuple[int, int]]) -> list[list[int]]:
    """Group indices into connected components using union-find with path compression.

    Args:
        n: Total number of elements.
        pairs: Index pairs (i, j) to union together.

    Returns:
        List of groups, where each group is a list of indices.
    """
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, j in pairs:
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[ri] = rj

    groups: dict[int, list[int]] = {}
    for i in range(n):
        root = find(i)
        groups.setdefault(root, []).append(i)

    return list(groups.values())


def cluster_entities(
    entities: list[RecordedEntity],
    threshold: float = 0.80,
    embedding_model: str | None = None,
    key: ClusteringKey = "task_description",
    max_cluster_size: int | None = None,
) -> list[list[RecordedEntity]]:
    """Cluster entities by cosine similarity of their task descriptions or of their own text.

    Args:
        entities: Guideline entities with optional ``task_description`` in metadata.
        threshold: Cosine similarity threshold for clustering (0-1).
        embedding_model: SentenceTransformer model name. Defaults to the model
            configured in ``evolve.config.milvus``.
        key: ``"task_description"`` clusters on ``metadata.task_description`` and leaves out
            entities without one. ``"guideline_text"`` clusters on the entity's content.
        max_cluster_size: Split any cluster larger than this into chunks of at most this
            many entities (see ``_split_oversized``). ``None`` leaves clusters whole.

    Returns:
        List of clusters (each a list of ``RecordedEntity``), excluding
        single-entity clusters.

    Raises:
        ValueError: If ``key`` is not a clustering key or ``max_cluster_size`` is below 2.
    """
    if key not in CLUSTERING_KEYS:
        raise ValueError(f"Unknown clustering key {key!r} (expected one of {', '.join(CLUSTERING_KEYS)})")
    if max_cluster_size is not None and max_cluster_size < 2:
        raise ValueError(f"max_cluster_size must be at least 2, not {max_cluster_size}")

    if embedding_model is None:
        from altk_evolve.config.milvus import milvus_other_settings

        embedding_model = milvus_other_settings.embedding_model

    # Filter to entities that have the text being clustered on
    filtered: list[tuple[int, RecordedEntity]] = []
    texts: list[str] = []
    for idx, entity in enumerate(entities):
        text = _clustering_text(entity, key)
        if text:
            filtered.append((idx, entity))
            texts.append(text)

    if len(filtered) < 2:
        return []

    if len(filtered) > MAX_CLUSTER_ENTITIES:
        logger.warning(
            "Too many entities for clustering (%d > %d). Truncating to first %d.",
            len(filtered),
            MAX_CLUSTER_ENTITIES,
            MAX_CLUSTER_ENTITIES,
        )
        filtered = filtered[:MAX_CLUSTER_ENTITIES]
        texts = texts[:MAX_CLUSTER_ENTITIES]

    model = _get_sentence_transformer(embedding_model)
    embeddings = model.encode(texts, normalize_embeddings=True)
    similarity_matrix = np.asarray(embeddings) @ np.asarray(embeddings).T

    # Find pairs meeting threshold (vectorized upper-triangle extraction)
    n = len(filtered)
    mask = np.triu(similarity_matrix >= threshold, k=1)
    rows, cols = np.where(mask)
    pairs: list[tuple[int, int]] = list(zip(rows.tolist(), cols.tolist()))

    groups = _union_find(n, pairs)
    if max_cluster_size is not None:
        groups = [chunk for group in groups for chunk in _split_oversized(group, similarity_matrix, max_cluster_size, threshold)]

    # Convert index groups back to entity clusters, excluding singletons
    clusters: list[list[RecordedEntity]] = []
    for group in groups:
        if len(group) < 2:
            continue
        clusters.append([filtered[i][1] for i in group])

    return clusters


def _clustering_text(entity: RecordedEntity, key: ClusteringKey) -> str:
    """The text an entity is clustered on; empty when it has none and is left out."""
    if key == "guideline_text":
        return str(entity.content).strip()
    return (entity.metadata or {}).get("task_description") or ""


def _split_oversized(group: list[int], similarity: np.ndarray, max_size: int, threshold: float) -> list[list[int]]:
    """Split a connected group into chunks of at most ``max_size`` indices.

    Union-find is transitive, so a chain of pairwise matches (A~B, B~C, ...) can join
    entities that are not similar to each other into one group too large for a single
    merge call. Each chunk is the group's first remaining index plus up to
    ``max_size - 1`` of its nearest remaining neighbours at or above ``threshold``, so
    every member of a chunk is similar to its seed; a seed with no such neighbour left
    is a chunk of its own. Once the remainder fits, it is split into its connected
    components, since taking chunks out can disconnect it. A group within the limit is
    returned as is. Duplicates that land in different chunks can still meet in a later
    consolidation round.
    """
    if len(group) <= max_size:
        return [list(group)]
    remaining = list(group)
    chunks: list[list[int]] = []
    while len(remaining) > max_size:
        seed, others = remaining[0], np.asarray(remaining[1:])
        sims = similarity[seed, others]
        close = np.flatnonzero(sims >= threshold)
        # A stable sort keeps ties in the group's (input) order, so the split is deterministic.
        nearest = others[close[np.argsort(-sims[close], kind="stable")][: max_size - 1]].tolist()
        chunk = sorted([seed, *nearest])
        chunks.append(chunk)
        taken = set(chunk)
        remaining = [i for i in remaining if i not in taken]
    pairs = [
        (a, b) for a in range(len(remaining)) for b in range(a + 1, len(remaining)) if similarity[remaining[a], remaining[b]] >= threshold
    ]
    chunks.extend([remaining[i] for i in component] for component in _union_find(len(remaining), pairs))
    return chunks


def stored_support(entity: RecordedEntity) -> int:
    """A stored guideline's support count: ``metadata.support``, at least 1.

    A missing or unusable value (``"high"``, a list) counts as 1, so one bad record can't
    keep its cluster from merging or fail retrieval.
    """
    try:
        return max(1, int((entity.metadata or {}).get("support", 1) or 1))
    except (TypeError, ValueError):
        return 1


def stored_tasks(entity: RecordedEntity) -> list[str]:
    """A stored guideline's distinct source tasks: its ``source_tasks``, then its ``task_description``.

    Both are kept because a cross-task merge can later be given a new ``task_description``
    (a conflict-resolution update or a metadata patch) without losing its earlier tasks.
    ``source_tasks`` is read only when it is a list, so a malformed value (an int, or a
    string that would split into characters) is ignored rather than breaking retrieval
    or consolidation.
    """
    md = entity.metadata or {}
    raw = md.get("source_tasks")
    tasks = [str(task) for task in raw if task] if isinstance(raw, (list, tuple)) else []
    if description := md.get("task_description"):
        tasks.append(str(description))
    return list(dict.fromkeys(tasks))


def content_digest(entity: RecordedEntity) -> str:
    """SHA-256 of an entity's serialized content, to tell whether it changed since a merge read it."""
    return hashlib.sha256(serialize_content(entity.content).encode()).hexdigest()


def _merged_from(entity: RecordedEntity) -> list[dict]:
    """The well-formed entries of ``metadata.merged_from``; anything else is ignored.

    Well-formed is the shape redactors leave alone, so a redacted entry never counts.
    """
    value = (entity.metadata or {}).get("merged_from")
    if not isinstance(value, list):
        return []
    return [entry for entry in value if is_merged_from_entry(entry)]


def merged_from_record(members: list[RecordedEntity], stored_ids: set[str]) -> list[dict]:
    """The ``metadata.merged_from`` of a guideline merged from ``members``.

    Each member is recorded with the digest of the content the merge read. Entries the
    members themselves carry (from earlier merges) are carried forward only while the
    original they name is still stored: a deleted original cannot be merged again, and IDs
    are not reused, so its entry would only grow the record.
    """
    record: dict[str, dict] = {str(member.id): {"id": str(member.id), "content_sha256": content_digest(member)} for member in members}
    for member in members:
        for entry in _merged_from(member):
            if entry["id"] in stored_ids:
                record.setdefault(entry["id"], {"id": entry["id"], "content_sha256": entry["content_sha256"]})
    return list(record.values())


def absorbed_originals(entities: list[RecordedEntity]) -> dict[str, set[str]]:
    """The originals that stored merge outputs record as already merged.

    Maps an original's ID to the content digests recorded for it. A merge never crosses
    scopes, so the carrier was in the original's scope when it recorded it; matching on
    the ID alone keeps the record valid after the carrier's scope changes (it is
    published, say). IDs are not reused, and callers cannot write ``merged_from``.
    """
    absorbed: dict[str, set[str]] = {}
    for entity in entities:
        for entry in _merged_from(entity):
            if entry["id"] != str(entity.id):
                absorbed.setdefault(entry["id"], set()).add(entry["content_sha256"])
    return absorbed


def _normalize_steps(raw: object) -> list[str]:
    if raw is None or raw == []:
        return []
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, list):
        return [str(x) for x in raw]
    return [str(raw)]


def _merge_evidence(evidences: list[Evidence | None]) -> Evidence | None:
    """Merge evidence markers: any success+failure (or an existing 'both') -> 'both'."""
    present = {e for e in evidences if e}
    if not present:
        return None
    if "both" in present or ("success" in present and "failure" in present):
        return "both"
    return "success" if "success" in present else "failure"


def _attribute_support(
    entities: list[RecordedEntity],
    consolidated: list[ConsolidatedGuideline],
    member_support: list[int],
    member_evidence: list[Evidence | None],
) -> list[tuple[Guideline, list[int]]]:
    """Map consolidated guidelines back to their source members, conserving total support.

    Each input index is attributed to exactly one output guideline (the first that claims
    it via ``source_indices``). An output that claims no valid, unclaimed index is dropped.
    Any index the model failed to cover is carried through unchanged as its own guideline,
    so no advice is ever dropped and ``sum(support)`` is preserved.

    Returns:
        ``(guideline, member_indices)`` pairs. The member index lists partition
        ``range(len(entities))``, so callers can carry per-member data (such as source
        provenance) onto exactly one output.
    """
    n = len(entities)
    assigned = [False] * n
    out: list[tuple[Guideline, list[int]]] = []

    for cg in consolidated:
        # Dedupe within a single guideline's source_indices so a repeated index (e.g.
        # [0, 0, 1]) can't double-count its member's support.
        seen: set[int] = set()
        idxs: list[int] = []
        for i in cg.source_indices:
            if isinstance(i, int) and 0 <= i < n and not assigned[i] and i not in seen:
                seen.add(i)
                idxs.append(i)
        if not idxs:
            continue
        for i in idxs:
            assigned[i] = True
        out.append(
            (
                Guideline(
                    content=cg.content,
                    rationale=cg.rationale,
                    category=cg.category,
                    trigger=cg.trigger,
                    implementation_steps=cg.implementation_steps,
                    support=sum(member_support[i] for i in idxs),
                    evidence=_merge_evidence([member_evidence[i] for i in idxs]),
                ),
                idxs,
            )
        )

    # Fail-safe: any uncovered member survives unchanged as its own guideline (lossless).
    for i in range(n):
        if assigned[i]:
            continue
        md = entities[i].metadata or {}
        out.append(
            (
                Guideline(
                    content=str(entities[i].content),
                    rationale=str(md.get("rationale", "")),
                    # A stored entity cannot be regenerated, so an unrecoverable label falls back
                    # rather than failing the member out of the cluster.
                    category=resolve_guideline_category(md.get("category")) or DEFAULT_GUIDELINE_CATEGORY,
                    trigger=str(md.get("trigger", "")),
                    implementation_steps=_normalize_steps(md.get("implementation_steps")),
                    support=member_support[i],
                    evidence=member_evidence[i],
                ),
                [i],
            )
        )

    total_in, total_out = sum(member_support), sum(g.support for g, _ in out)
    if total_out != total_in:
        logger.warning("Support not conserved during consolidation (in=%d, out=%d).", total_in, total_out)
    return out


def combine_cluster(
    entities: list[RecordedEntity], mode: str = "lossless", clustering_key: ClusteringKey = "task_description"
) -> list[Guideline]:
    """Combine guidelines from a cluster of related entities into consolidated guidelines.

    Uses an LLM to merge related guidelines while conserving each guideline's ``support``
    count (number of source guidelines behind it) and merging ``evidence`` polarity.

    Args:
        entities: Cluster of related entities to combine.
        mode: Merge style — ``"lossless"`` (merge only equivalent advice; default) or
            ``"lossy"`` (merge more aggressively). Support is conserved either way; no
            advice is dropped in this step.
        clustering_key: What the cluster was formed on. With ``"guideline_text"`` the
            prompt says the guidelines share advice, not a task.

    Returns:
        Consolidated list of guidelines with ``support``/``evidence`` populated.

    Raises:
        EvolveException: If the LLM call fails after 3 attempts.
    """
    return [guideline for guideline, _ in combine_cluster_with_members(entities, mode=mode, clustering_key=clustering_key)]


def combine_cluster_with_members(
    entities: list[RecordedEntity], mode: str = "lossless", clustering_key: ClusteringKey = "task_description"
) -> list[tuple[Guideline, list[RecordedEntity]]]:
    """Like :func:`combine_cluster`, but also return the members each guideline was built from.

    Every entity in ``entities`` is attributed to exactly one returned guideline.

    Raises:
        EvolveException: If the LLM call fails after 3 attempts.
    """
    is_groq = llm_settings.custom_llm_provider == "groq" or llm_settings.guidelines_model.startswith("groq/")
    supported_params = get_supported_openai_params(
        model=llm_settings.guidelines_model,
        custom_llm_provider=llm_settings.custom_llm_provider,
    )
    supports_response_format = bool(supported_params and "response_format" in supported_params)
    response_schema_enabled = supports_response_schema(
        model=llm_settings.guidelines_model,
        custom_llm_provider=llm_settings.custom_llm_provider,
    )
    constrained_decoding_supported = not is_groq and supports_response_format and response_schema_enabled

    # Deduplicate task descriptions
    task_descriptions = list(
        dict.fromkeys((e.metadata or {}).get("task_description", "") for e in entities if (e.metadata or {}).get("task_description"))
    )

    # Per-member support/evidence carried in metadata (defaults: support 1, evidence unknown).
    member_support = [stored_support(e) for e in entities]
    member_evidence: list[Evidence | None] = [(e.metadata or {}).get("evidence") for e in entities]

    guidelines = [
        {
            "content": str(e.content),
            "rationale": (e.metadata or {}).get("rationale", ""),
            # Coerced on the way in as well: a stored multi-valued label shown back to the
            # model is an invitation to echo it in the merged guideline.
            "category": resolve_guideline_category((e.metadata or {}).get("category")) or DEFAULT_GUIDELINE_CATEGORY,
            "trigger": (e.metadata or {}).get("trigger", ""),
            "implementation_steps": _normalize_steps((e.metadata or {}).get("implementation_steps")),
        }
        for e in entities
    ]

    prompt = _COMBINE_GUIDELINES_TEMPLATE.render(
        task_descriptions=task_descriptions,
        clustering_key=clustering_key,
        guidelines=guidelines,
        constrained_decoding_supported=constrained_decoding_supported,
        merge_style="aggressive" if mode == "lossy" else "conservative",
        target_count=evolve_config.lossy_target_num_guidelines,
        trigger_merge_rule=TRIGGER_MERGE_RULE if evolve_config.trigger_as_condition else "",
    )

    llm_messages = dispatch_llm_pre_call(
        [{"role": "user", "content": prompt}], purpose="guideline_combination", model=llm_settings.guidelines_model
    )

    last_error: Exception | None = None
    for attempt in range(3):
        try:
            # enable_json_schema_validation=False, passed explicitly: LiteLLM would raise on a reply the
            # parsing below can repair, and that parsing validates against the same model (#488). Left
            # out, the argument falls back to LiteLLM's process-wide flag, which a host app may turn on.
            if constrained_decoding_supported:
                content = (
                    completion(
                        model=llm_settings.guidelines_model,
                        messages=llm_messages,
                        response_format=ConsolidatedGuidelineResponse,
                        custom_llm_provider=llm_settings.custom_llm_provider,
                        enable_json_schema_validation=False,
                    )
                    .choices[0]
                    .message.content
                )
                if content is None:
                    raise EvolveException("LLM returned None content for combine_cluster")
                clean_response = content
            else:
                content = (
                    completion(
                        model=llm_settings.guidelines_model,
                        messages=llm_messages,
                        custom_llm_provider=llm_settings.custom_llm_provider,
                        enable_json_schema_validation=False,
                    )
                    .choices[0]
                    .message.content
                )
                if content is None:
                    raise EvolveException("LLM returned None content for combine_cluster")
                clean_response = clean_llm_response(content)

            consolidated = ConsolidatedGuidelineResponse.model_validate_reply(json.loads(clean_response), "consolidation").guidelines
            attributed = _attribute_support(entities, consolidated, member_support, member_evidence)
            return [(guideline, [entities[i] for i in members]) for guideline, members in attributed]
        except Exception as e:
            last_error = e
            if attempt < 2:
                continue

    raise EvolveException("Failed to combine cluster guidelines after 3 attempts") from last_error
