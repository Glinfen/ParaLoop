"""Offline P3-04 retrieval protocol; legacy Recall@K remains untouched."""

from __future__ import annotations

import hashlib
import os
from collections import Counter
from pathlib import Path
from time import perf_counter
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from patchloop.context.engine import ContextEngine
from patchloop.intelligence.index import RepositoryIndexer
from patchloop.intelligence.models import RepositorySnapshot
from patchloop.intelligence.search import RepositorySearch
from patchloop.providers.base import ModelMessage
from patchloop.tools.base import ToolContext
from patchloop.tools.readonly import SearchTextInput, SearchTextTool

INDEX_SCHEMA_VERSION = 2
OFFLINE_BUDGET = 4000


class OfflineTask(BaseModel):
    id: str
    repository_id: Literal["patchloop", "requests", "django"]
    revision: str
    family_id: str
    split: Literal["development", "holdout"]
    category: str
    language: Literal["zh", "en"]
    prompt: str
    queries: list[str] = Field(min_length=1, max_length=3)


class AgentTask(BaseModel):
    id: str
    repository_id: Literal["patchloop", "requests", "django"]
    revision: str
    family_id: str
    split: Literal["development", "holdout"]
    category: Literal["feature", "cross_file", "test_config"]
    language: Literal["zh", "en"]
    prompt: str


OFFLINE_DISTRIBUTION: dict[str, dict[str, int]] = {
    "exact_symbol": {"patchloop": 4, "requests": 3, "django": 3},
    "literal": {"patchloop": 4, "requests": 3, "django": 3},
    "natural_language": {"patchloop": 3, "requests": 3, "django": 4},
    "cross_file": {"patchloop": 2, "requests": 4, "django": 4},
    "test_config_docs": {"patchloop": 3, "requests": 4, "django": 3},
    "no_result_or_ambiguity": {"patchloop": 4, "requests": 3, "django": 3},
}


def validate_task_sets(
    offline: list[OfflineTask],
    agent: list[AgentTask],
    gold: list[OfflineGold],
    agent_gold: list[AgentGold],
    revisions: dict[str, str],
    *,
    development_only: bool = False,
) -> None:
    """Reject incomplete or leaking task inventories before any scored run."""
    expected_offline = [
        item for item in offline if not development_only or item.split == "development"
    ]
    expected_agent = [item for item in agent if not development_only or item.split == "development"]
    if (
        len(offline) != 60
        or len(agent) != 18
        or len(gold) != len(expected_offline)
        or len(agent_gold) != len(expected_agent)
    ):
        raise ValueError("P3-04 requires 60 offline and 18 agent tasks with matching gold")
    all_tasks: list[OfflineTask | AgentTask] = [*offline, *agent]
    ids = [item.id for item in all_tasks]
    if (
        len(set(ids)) != len(ids)
        or {item.id for item in expected_offline} != {item.id for item in gold}
        or {item.id for item in expected_agent} != {item.id for item in agent_gold}
    ):
        raise ValueError("task ids must be unique and match private gold")
    for task in all_tasks:
        if task.revision != revisions[task.repository_id]:
            raise ValueError(f"task revision mismatch: {task.id}")
    families: dict[tuple[str, str], tuple[str, str]] = {}
    task_sets: tuple[tuple[str, list[OfflineTask] | list[AgentTask]], ...] = (
        ("offline", offline),
        ("agent", agent),
    )
    for kind, items in task_sets:
        for item in items:
            key = (item.repository_id, item.family_id)
            assignment = (kind, item.split)
            if key in families and families[key] != assignment:
                raise ValueError(f"family crosses split or task kind: {key}")
            families[key] = assignment
    for category, per_repo in OFFLINE_DISTRIBUTION.items():
        for repository_id, expected in per_repo.items():
            actual = sum(
                task.category == category and task.repository_id == repository_id
                for task in offline
            )
            if actual != expected:
                raise ValueError(f"offline distribution: {category}/{repository_id}")
        by_split = Counter(task.split for task in offline if task.category == category)
        if by_split != {"development": 6, "holdout": 4}:
            raise ValueError(f"offline category split: {category}")
    if Counter(task.language for task in offline) != {"zh": 30, "en": 30}:
        raise ValueError("offline language split must be even")
    for repository_id in revisions:
        by_split = Counter(task.split for task in agent if task.repository_id == repository_id)
        if by_split != {"development": 2, "holdout": 4}:
            raise ValueError(f"agent repository split: {repository_id}")
    for category in {"feature", "cross_file", "test_config"}:
        by_split = Counter(task.split for task in agent if task.category == category)
        if by_split != {"development": 2, "holdout": 4}:
            raise ValueError(f"agent category split: {category}")
    behavior = Counter(item.expected_behavior for item in gold)
    special_count = 3 if development_only else 5
    if behavior["not_found"] != special_count or behavior["ambiguous"] != special_count:
        raise ValueError("expected split-specific not-found and ambiguous tasks")
    special = {task.id for task in expected_offline if task.category == "no_result_or_ambiguity"}
    if {item.id for item in gold if item.expected_behavior != "found"} != special:
        raise ValueError("special-task behavior/category mismatch")


class EvidenceAlternative(BaseModel):
    path: str
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    text: str = Field(min_length=1)
    content_sha256: str

    @model_validator(mode="after")
    def ordered_lines(self) -> EvidenceAlternative:
        if self.end_line < self.start_line:
            raise ValueError("end_line precedes start_line")
        return self


class EvidenceGroup(BaseModel):
    alternatives: list[EvidenceAlternative] = Field(min_length=1)


class OfflineGold(BaseModel):
    id: str
    expected_behavior: Literal["found", "not_found", "ambiguous"]
    required_evidence_groups: list[EvidenceGroup]
    review_record: str

    @model_validator(mode="after")
    def valid_groups(self) -> OfflineGold:
        if self.expected_behavior == "not_found" and self.required_evidence_groups:
            raise ValueError("not_found must have no evidence groups")
        if self.expected_behavior != "not_found" and not self.required_evidence_groups:
            raise ValueError("positive task requires evidence groups")
        return self


class AgentGold(BaseModel):
    id: str
    required_evidence_groups: list[EvidenceGroup] = Field(min_length=2)
    claim_rubric: str = Field(min_length=1)
    review_record: str = Field(min_length=1)


class EvidenceHit(BaseModel):
    path: str
    start_line: int
    end_line: int
    symbol: str | None = None
    symbol_kind: str | None = None
    snippet: str
    source: str
    score: float | None = None
    features: dict[str, float] | None = None
    reasons: list[str] = Field(default_factory=list)
    truncated: bool = False


class OfflineResult(BaseModel):
    task_id: str
    arm: Literal["A", "B"]
    query_mode: Literal["raw", "controlled"]
    hits: list[EvidenceHit]
    candidate_count: int
    duplicate_count: int
    budget_truncated: bool
    estimated_tokens: int
    returned_bytes: int
    file_hit_at_1: bool | None
    file_hit_at_5: bool | None
    file_hit_at_10: bool | None
    evidence_coverage: float | None
    complete_evidence: bool | None
    reciprocal_rank_at_10: float | None
    false_positive: bool | None
    ambiguity_complete: bool | None


def verify_gold(corpus: Path, gold: OfflineGold) -> None:
    root = corpus.resolve(strict=True)
    for group in gold.required_evidence_groups:
        for alternative in group.alternatives:
            path = (root / alternative.path).resolve(strict=True)
            path.relative_to(root)
            lines = path.read_text(encoding="utf-8").splitlines()
            selected = "\n".join(lines[alternative.start_line - 1 : alternative.end_line])
            if alternative.text not in selected:
                raise ValueError(f"gold text absent: {gold.id}/{alternative.path}")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest != alternative.content_sha256:
                raise ValueError(f"gold file hash drift: {gold.id}/{alternative.path}")


def load_snapshot(
    corpus: Path,
    corpus_hash: str,
    cache_directory: Path,
    measurements: dict[str, object] | None = None,
) -> RepositorySnapshot:
    corpus = corpus.resolve(strict=True)
    cache_directory.mkdir(parents=True, exist_ok=True)
    path = cache_directory / f"{corpus_hash}-v{INDEX_SCHEMA_VERSION}.json"
    indexer = RepositoryIndexer(corpus)
    started = perf_counter()
    reason = "missing"
    if path.is_file():
        try:
            snapshot = RepositorySnapshot.load(path)
            if snapshot.version == INDEX_SCHEMA_VERSION and indexer.is_current(snapshot):
                if measurements is not None:
                    measurements.update(
                        index_action="reused",
                        index_reason="current",
                        load_and_validate_ms=(perf_counter() - started) * 1000,
                        build_ms=0.0,
                        save_ms=0.0,
                    )
                return snapshot
            reason = "stale"
        except (OSError, ValueError):
            reason = "unreadable"
    validation_ms = (perf_counter() - started) * 1000
    build_started = perf_counter()
    snapshot = indexer.build()
    build_ms = (perf_counter() - build_started) * 1000
    save_started = perf_counter()
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        snapshot.save(temporary)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    if measurements is not None:
        measurements.update(
            index_action="built",
            index_reason=reason,
            load_and_validate_ms=validation_ms,
            build_ms=build_ms,
            save_ms=(perf_counter() - save_started) * 1000,
        )
    return snapshot


def _baseline_hits(corpus: Path, query: str) -> list[EvidenceHit]:
    context = ToolContext(corpus)
    tool = SearchTextTool()
    output = context._run_policy_checked(tool, SearchTextInput(query=query, max_results=50))
    results: list[EvidenceHit] = []
    for row in output.splitlines():
        if row.startswith("... truncated"):
            break
        path, number, content = row.split(":", 2)
        line = int(number)
        results.append(
            EvidenceHit(
                path=path,
                start_line=line,
                end_line=line,
                snippet=content,
                source="search_text",
            )
        )
    return results


def _indexed_hits(search: RepositorySearch, query: str) -> list[EvidenceHit]:
    return [
        EvidenceHit(
            path=hit.path,
            start_line=hit.start_line,
            end_line=hit.end_line,
            symbol=hit.symbol,
            symbol_kind=hit.symbol_kind,
            snippet=hit.snippet,
            source=hit.source,
            score=hit.score,
            features=hit.features,
            reasons=hit.reasons,
            truncated=len(hit.snippet) >= 2000,
        )
        for hit in search.search(query, limit=50)
    ]


def _interleave(groups: list[list[EvidenceHit]]) -> tuple[list[EvidenceHit], int, int]:
    merged: list[EvidenceHit] = []
    seen: set[tuple[str, int, int]] = set()
    duplicates = 0
    candidate_count = sum(map(len, groups))
    for position in range(max(map(len, groups), default=0)):
        for group in groups:
            if position >= len(group):
                continue
            hit = group[position]
            key = (hit.path, hit.start_line, hit.end_line)
            if key in seen:
                duplicates += 1
                continue
            seen.add(key)
            merged.append(hit)
    return merged, candidate_count, duplicates


def _budget(hits: list[EvidenceHit], max_tokens: int) -> tuple[list[EvidenceHit], int, bool]:
    accepted: list[EvidenceHit] = []
    used = 0
    for hit in hits:
        content = hit.model_dump_json(exclude_none=True)
        cost = ContextEngine.estimate_message(ModelMessage(role="tool", content=content))
        if used + cost > max_tokens:
            return accepted, used, True
        accepted.append(hit)
        used += cost
    return accepted, used, False


def _evidence_matches(hit: EvidenceHit, alternative: EvidenceAlternative) -> bool:
    return (
        hit.path == alternative.path
        and hit.start_line <= alternative.start_line
        and hit.end_line >= alternative.end_line
        and alternative.text in hit.snippet
    )


def score_hits(
    task: OfflineTask,
    gold: OfflineGold,
    hits: list[EvidenceHit],
    *,
    arm: Literal["A", "B"],
    query_mode: Literal["raw", "controlled"],
    candidate_count: int,
    duplicate_count: int,
    budget_truncated: bool,
    estimated_tokens: int,
) -> OfflineResult:
    if task.id != gold.id:
        raise ValueError("task/gold identity mismatch")
    expected_paths = {
        alt.path for group in gold.required_evidence_groups for alt in group.alternatives
    }
    unique_files = list(dict.fromkeys(hit.path for hit in hits))
    first_rank = next(
        (position for position, path in enumerate(unique_files, 1) if path in expected_paths),
        None,
    )
    covered = [
        any(_evidence_matches(hit, alt) for hit in hits for alt in group.alternatives)
        for group in gold.required_evidence_groups
    ]
    positive = gold.expected_behavior != "not_found"
    return OfflineResult(
        task_id=task.id,
        arm=arm,
        query_mode=query_mode,
        hits=hits,
        candidate_count=candidate_count,
        duplicate_count=duplicate_count,
        budget_truncated=budget_truncated,
        estimated_tokens=estimated_tokens,
        returned_bytes=sum(
            len(hit.model_dump_json(exclude_none=True).encode("utf-8")) for hit in hits
        ),
        file_hit_at_1=bool(first_rank and first_rank <= 1) if positive else None,
        file_hit_at_5=bool(first_rank and first_rank <= 5) if positive else None,
        file_hit_at_10=bool(first_rank and first_rank <= 10) if positive else None,
        evidence_coverage=sum(covered) / len(covered) if positive else None,
        complete_evidence=all(covered) if positive else None,
        reciprocal_rank_at_10=1 / first_rank
        if positive and first_rank and first_rank <= 10
        else (0.0 if positive else None),
        false_positive=bool(hits) if not positive else None,
        ambiguity_complete=all(covered) if gold.expected_behavior == "ambiguous" else None,
    )


def run_offline_task(
    task: OfflineTask,
    gold: OfflineGold,
    corpus: Path,
    *,
    arm: Literal["A", "B"],
    query_mode: Literal["raw", "controlled"],
    search: RepositorySearch | None = None,
    max_tokens: int = OFFLINE_BUDGET,
) -> OfflineResult:
    queries = [task.prompt] if query_mode == "raw" else task.queries
    if arm == "B" and search is None:
        raise ValueError("B requires an indexed searcher")
    if arm == "A":
        groups = [_baseline_hits(corpus, query) for query in queries]
    else:
        assert search is not None  # Validated above before any query is executed.
        groups = [_indexed_hits(search, query) for query in queries]
    merged, candidate_count, duplicate_count = _interleave(groups)
    visible, tokens, truncated = _budget(merged, max_tokens)
    return score_hits(
        task,
        gold,
        visible,
        arm=arm,
        query_mode=query_mode,
        candidate_count=candidate_count,
        duplicate_count=duplicate_count,
        budget_truncated=truncated,
        estimated_tokens=tokens,
    )


def summarize_offline_results(
    results: list[OfflineResult], tasks: list[OfflineTask]
) -> dict[str, object]:
    by_task = {task.id: task for task in tasks}
    if len(by_task) != len(tasks):
        raise ValueError("duplicate offline task ids")
    groups: dict[tuple[str, str, str, str], list[OfflineResult]] = {}
    for result in results:
        task = by_task[result.task_id]
        for repository, category in (
            ("all", "all"),
            (task.repository_id, "all"),
            ("all", task.category),
            (task.repository_id, task.category),
        ):
            key = (result.arm, result.query_mode, repository, category)
            groups.setdefault(key, []).append(result)

    def average(values: list[bool | float | int | None]) -> float | None:
        known = [float(value) for value in values if value is not None]
        return sum(known) / len(known) if known else None

    rows = []
    for (arm, mode, repository, category), items in sorted(groups.items()):
        rows.append(
            {
                "arm": arm,
                "query_mode": mode,
                "repository_id": repository,
                "category": category,
                "task_count": len(items),
                "file_hit_at_1": average([item.file_hit_at_1 for item in items]),
                "file_hit_at_5": average([item.file_hit_at_5 for item in items]),
                "file_hit_at_10": average([item.file_hit_at_10 for item in items]),
                "evidence_coverage": average([item.evidence_coverage for item in items]),
                "complete_evidence_rate": average([item.complete_evidence for item in items]),
                "mrr_at_10": average([item.reciprocal_rank_at_10 for item in items]),
                "false_positive_rate": average([item.false_positive for item in items]),
                "ambiguity_coverage": average([item.ambiguity_complete for item in items]),
                "mean_estimated_tokens": average([item.estimated_tokens for item in items]),
                "mean_returned_bytes": average([item.returned_bytes for item in items]),
                "budget_truncated_count": sum(item.budget_truncated for item in items),
            }
        )
    return {"protocol": "patchloop.retrieval-experiment.v1", "rows": rows}
