"""Offline retrieval evidence, budget, and no-result semantics."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from patchloop.evaluation.retrieval_experiment import (
    EvidenceAlternative,
    EvidenceGroup,
    EvidenceHit,
    OfflineGold,
    OfflineTask,
    load_snapshot,
    run_offline_task,
    score_hits,
    summarize_offline_results,
    verify_gold,
)
from patchloop.intelligence.search import RepositorySearch


def _task() -> OfflineTask:
    return OfflineTask(
        id="example",
        repository_id="patchloop",
        revision="fixed",
        family_id="example",
        split="development",
        category="cross_file",
        language="en",
        prompt="find feature",
        queries=["feature"],
    )


def _gold(root: Path) -> OfflineGold:
    alternatives = []
    for relative, text in (("src/a.py", "feature"), ("tests/test_a.py", "feature")):
        alternatives.append(
            EvidenceGroup(
                alternatives=[
                    EvidenceAlternative(
                        path=relative,
                        start_line=1,
                        end_line=1,
                        text=text,
                        content_sha256=hashlib.sha256((root / relative).read_bytes()).hexdigest(),
                    )
                ]
            )
        )
    return OfflineGold(
        id="example",
        expected_behavior="found",
        required_evidence_groups=alternatives,
        review_record="fixture reviewed",
    )


def test_evidence_coverage_requires_every_group_and_visible_text(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "a.py").write_text("feature = 1\n", encoding="utf-8")
    (tmp_path / "tests" / "test_a.py").write_text("feature = 2\n", encoding="utf-8")
    task, gold = _task(), _gold(tmp_path)
    verify_gold(tmp_path, gold)
    hit = EvidenceHit(
        path="src/a.py", start_line=1, end_line=1, snippet="feature = 1", source="fixture"
    )
    result = score_hits(
        task,
        gold,
        [hit],
        arm="A",
        query_mode="controlled",
        candidate_count=1,
        duplicate_count=0,
        budget_truncated=False,
        estimated_tokens=20,
    )
    assert result.file_hit_at_1 is True
    assert result.evidence_coverage == 0.5
    assert result.complete_evidence is False
    assert result.reciprocal_rank_at_10 == 1

    wrong_text = hit.model_copy(update={"snippet": "unrelated"})
    result = score_hits(
        task,
        gold,
        [wrong_text],
        arm="A",
        query_mode="controlled",
        candidate_count=1,
        duplicate_count=0,
        budget_truncated=False,
        estimated_tokens=20,
    )
    assert result.file_hit_at_1 is True
    assert result.evidence_coverage == 0


def test_real_baseline_index_cache_and_no_result(tmp_path: Path) -> None:
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "sample.py").write_text("def feature():\n    return 1\n", encoding="utf-8")
    cache = tmp_path / "cache"
    snapshot = load_snapshot(repository, "corpus-hash", cache)
    assert load_snapshot(repository, "corpus-hash", cache).indexed_at == snapshot.indexed_at
    search = RepositorySearch(repository, snapshot)
    task = _task().model_copy(update={"prompt": "nonexistent phrase", "queries": ["nonexistent"]})
    gold = OfflineGold(
        id=task.id,
        expected_behavior="not_found",
        required_evidence_groups=[],
        review_record="fixture reviewed",
    )
    baseline = run_offline_task(task, gold, repository, arm="A", query_mode="controlled")
    indexed = run_offline_task(
        task,
        gold,
        repository,
        arm="B",
        query_mode="controlled",
        search=search,
    )
    assert baseline.false_positive is False
    assert indexed.false_positive is True  # Current constant Python-file preference.
    assert indexed.hits[0].features is not None
    assert indexed.hits[0].score is not None
    assert indexed.returned_bytes >= len(indexed.hits[0].model_dump_json(exclude_none=True))
    assert baseline.evidence_coverage is None

    (repository / "sample.py").write_text("def changed():\n    return 2\n", encoding="utf-8")
    refreshed = load_snapshot(repository, "corpus-hash", cache)
    assert refreshed.indexed_at != snapshot.indexed_at
    assert any(symbol.name == "changed" for item in refreshed.files for symbol in item.symbols)


def test_budget_excludes_later_evidence(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src" / "a.py").write_text("feature = 1\n", encoding="utf-8")
    (tmp_path / "tests" / "test_a.py").write_text("feature = 2\n", encoding="utf-8")
    result = run_offline_task(
        _task(),
        _gold(tmp_path),
        tmp_path,
        arm="A",
        query_mode="controlled",
        max_tokens=1,
    )
    assert result.budget_truncated
    assert result.hits == []
    assert result.evidence_coverage == 0

    with pytest.raises(ValueError, match="task/gold"):
        score_hits(
            _task(),
            _gold(tmp_path).model_copy(update={"id": "wrong"}),
            [],
            arm="A",
            query_mode="controlled",
            candidate_count=0,
            duplicate_count=0,
            budget_truncated=False,
            estimated_tokens=0,
        )


def test_summary_uses_positive_and_negative_denominators_separately() -> None:
    positive = _task()
    negative = positive.model_copy(update={"id": "empty", "category": "no_result_or_ambiguity"})
    positive_result = score_hits(
        positive,
        OfflineGold(
            id=positive.id,
            expected_behavior="found",
            required_evidence_groups=[
                EvidenceGroup(
                    alternatives=[
                        EvidenceAlternative(
                            path="a.py",
                            start_line=1,
                            end_line=1,
                            text="answer",
                            content_sha256="fixed",
                        )
                    ]
                )
            ],
            review_record="fixture",
        ),
        [EvidenceHit(path="a.py", start_line=1, end_line=1, snippet="answer", source="test")],
        arm="A",
        query_mode="controlled",
        candidate_count=1,
        duplicate_count=0,
        budget_truncated=False,
        estimated_tokens=20,
    )
    negative_result = score_hits(
        negative,
        OfflineGold(
            id=negative.id,
            expected_behavior="not_found",
            required_evidence_groups=[],
            review_record="fixture",
        ),
        [],
        arm="A",
        query_mode="controlled",
        candidate_count=0,
        duplicate_count=0,
        budget_truncated=False,
        estimated_tokens=0,
    )
    rows = summarize_offline_results([positive_result, negative_result], [positive, negative])[
        "rows"
    ]
    overall = next(row for row in rows if row["repository_id"] == row["category"] == "all")
    assert overall["task_count"] == 2
    assert overall["file_hit_at_1"] == 1
    assert overall["false_positive_rate"] == 0
