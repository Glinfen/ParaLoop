import json

import pytest

from patchloop.context.fragments import (
    build_catalog,
    segment_source,
    verify_catalog,
    verify_fragment,
    visible_catalog_records,
)
from patchloop.context.history import content_hash
from patchloop.context.reduction import visible_text_units
from patchloop.context.summary_evidence import Source


def source(text, *, version="v1", index=0, entry=None):
    return Source(
        source_id=f"s{index:04d}",
        source_index=index,
        source_kind="tool_result",
        visible_text=text,
        visible_sha256=content_hash(text),
        history_refs=[entry.ref] if entry else [],
        ref_hashes={entry.ref: entry.content_sha256} if entry else {},
        origin={"path": "src/example.py", "version": version, "start_line": 3},
        capture_incomplete=False,
        readable=True,
        body_in_next_context=False,
    )


@pytest.mark.parametrize(
    "text",
    [
        "short\nrecord\n",
        '中😀\\"' * 800,
        "\n".join(f"def item_{i}(): return {i}" for i in range(400)),
        json.dumps({"a/b": ["中文" * 800, "second"], "~escaped": "value"}, ensure_ascii=False),
    ],
)
def test_deterministic_contiguous_unicode_source_ranges(text):
    fragments = segment_source(source(text))
    assert fragments == segment_source(source(text))
    assert "".join(fragment.visible_text for fragment in fragments) == text
    for index, fragment in enumerate(fragments):
        verify_fragment(fragment)
        assert visible_text_units(fragment.visible_text) <= 512
        assert text[fragment.start : fragment.end] == fragment.visible_text
        assert fragment.previous == (fragments[index - 1].identity if index else None)
        if index:
            assert fragments[index - 1].end == fragment.start
    if "a/b" in text:
        assert any(fragment.json_pointer == "/a~1b" for fragment in fragments)
    if "😀" in text:
        assert any(fragment.partial_line for fragment in fragments)


def test_version_and_source_identity_do_not_collapse_equal_text():
    a = segment_source(source("same", version="a"))[0]
    b = segment_source(source("same", version="b"))[0]
    assert a.identity != b.identity
    assert a.visible_sha256 == b.visible_sha256


def test_small_exception_block_stays_intact_between_large_log_records():
    traceback = (
        "Traceback (most recent call last):\n"
        + '  File "example.py", line 1, in test_example\n' * 24
        + "ValueError: invalid fixture\n\n"
    )
    text = "setup log\n" * 300 + traceback + "next log\n" * 300
    fragments = segment_source(source(text))
    assert "".join(fragment.visible_text for fragment in fragments) == text
    block = next(fragment for fragment in fragments if fragment.visible_text == traceback)
    assert not block.partial_structure
    assert visible_text_units(block.visible_text) <= 512


def test_fragment_protocol_checks_visibility_without_semantic_inference():
    from patchloop.context.fragments import (
        FragmentEvidenceState,
        render_fragment_summary,
        validate_fragment_candidate,
        verify_fragment_state,
    )
    from patchloop.context.summary_evidence import FragmentCandidate

    derived = source("historical summary observation").model_copy(
        update={"source_kind": "prior_summary"}
    )
    catalog, fragments = build_catalog("task", [derived])
    state = FragmentEvidenceState(
        catalog=catalog, fragments=fragments, sources=[derived], allowed_evidence_ids=["E000001"]
    )
    verify_fragment_state(state)
    candidate = FragmentCandidate.model_validate(
        {
            "status": "summary",
            "items": [
                {"kind": "finding", "text": "a wrong interpretation", "evidence_ids": ["E000001"]},
                {"kind": "decision", "text": "another statement", "evidence_ids": ["E000001"]},
            ],
            "open_questions": [],
        }
    )
    assert validate_fragment_candidate(candidate, state) == []
    text = json.dumps(render_fragment_summary(candidate, state), ensure_ascii=False)
    assert text.count("history_ref") == 1
    assert "prior_summary" in text and "verified" not in text
    assert derived.visible_text not in text
    unseen = state.model_copy(update={"allowed_evidence_ids": []})
    issues = validate_fragment_candidate(candidate, unseen)
    assert issues[0]["code"] == "unknown_evidence_id"
    assert issues[0]["pointer"] == "/items/0/evidence_ids/0"
    with pytest.raises(ValueError):
        FragmentCandidate.model_validate({**candidate.model_dump(), "tier": "small"})
    with pytest.raises(ValueError, match="metadata changed"):
        verify_fragment_state(
            state.model_copy(
                update={
                    "fragments": [fragments[0].model_copy(update={"source_kind": "tool_result"})]
                }
            )
        )


def test_catalog_aliases_are_scoped_and_visible_ids_are_explicit():
    first, fragments = build_catalog("a", [source("first")])
    second, other = build_catalog("a", [source("second")])
    assert first.entries[0].alias == second.entries[0].alias == "E000001"
    assert first.history_ref != second.history_ref
    with pytest.raises(ValueError, match="manifest"):
        verify_catalog(first, other)
    assert visible_catalog_records(first, fragments, set()) == []
    with pytest.raises(ValueError, match="unknown evidence"):
        visible_catalog_records(first, fragments, {"E999999"})
    with pytest.raises(ValueError, match="hash"):
        verify_fragment(fragments[0].model_copy(update={"visible_text": "tampered"}))


def test_sparse_publication_preserves_facts_warnings_and_reference_identity():
    from patchloop.context.compaction import measure_summary
    from patchloop.context.fragments import FragmentEvidenceState, render_fragment_summary
    from patchloop.context.summary_evidence import FragmentCandidate

    observed = source("a fact").model_copy(
        update={"capture_incomplete": True, "origin": {"prior_evidence_refs": ["history:original"]}}
    )
    catalog, fragments = build_catalog("task", [observed])
    legacy = FragmentEvidenceState(
        catalog=catalog,
        fragments=fragments,
        sources=[observed],
        allowed_evidence_ids=["E000001"],
    )
    # Existing checkpoints do not grow a field, and still render byte-for-byte.
    payload = legacy.model_dump(mode="json")
    assert "render_version" not in payload
    restored = FragmentEvidenceState.model_validate(payload)
    candidate = FragmentCandidate.model_validate(
        {
            "status": "summary",
            "items": [{"kind": "finding", "text": "a fact", "evidence_ids": ["E000001"]}],
            "open_questions": [],
        }
    )
    full = render_fragment_summary(candidate, legacy)
    assert render_fragment_summary(candidate, restored) == full
    sparse_state = legacy.model_copy(update={"render_version": "sparse_metadata_v2"})
    sparse = render_fragment_summary(candidate, sparse_state)
    assert sparse["decisions"][:-1] == full["decisions"][:-1]
    assert {k: v for k, v in sparse.items() if k != "decisions"} == {
        k: v for k, v in full.items() if k != "decisions"
    }
    old = json.loads(full["decisions"][-1].partition("=")[2])["E000001"]
    new = json.loads(sparse["decisions"][-1].partition("=")[2])["E000001"]
    assert new["history_ref"] == old["history_ref"]
    assert new["start"] == 0 and new["end"] == len("a fact")
    assert new["capture_incomplete"] is True
    assert new["prior_evidence_refs"] == ["history:original"]
    assert {**old, **new} == old
    assert all(
        old[key] is None or old[key] is False or old[key] == [] for key in old.keys() - new.keys()
    )
    assert FragmentEvidenceState.model_validate(sparse_state.model_dump()).render_version == (
        "sparse_metadata_v2"
    )

    def units(value):
        measured = measure_summary(json.dumps(value), epoch_id="epoch", limit=12288)
        return measured.published_estimated_units

    assert units(sparse) < units(full)


def test_fragment_store_atomic_quota_idempotency_and_task_scope(tmp_path, monkeypatch):
    import patchloop.persistence.history as persistence
    from patchloop.domain import Task
    from patchloop.persistence import SQLiteStore

    store = SQLiteStore(tmp_path / "state.db")
    task = store.create_task(Task(goal="fragments", repository=str(tmp_path)))
    entry = store.append_history(
        task.id, source_key="observed", kind="tool_result", content="中文" * 1400
    )
    sources = [source(entry.content, entry=entry)]
    catalog, fragments = build_catalog(task.id, sources)
    cursor = store.get_history_cursor(task.id)
    used = sum(len((e.content or "").encode()) for e in store.list_task_history(task.id))
    with monkeypatch.context() as patch:
        patch.setattr(persistence, "HISTORY_BODY_QUOTA_BYTES", used + 1)
        with pytest.raises(ValueError, match="evidence_storage_unavailable"):
            store.store_evidence_catalog(task.id, catalog, fragments, sources)
    assert store.get_history_cursor(task.id) == cursor
    assert store.store_evidence_catalog(task.id, catalog, fragments, sources) == catalog.history_ref
    committed_cursor = store.get_history_cursor(task.id)
    store.store_evidence_catalog(task.id, catalog, fragments, sources)
    assert store.get_history_cursor(task.id) == committed_cursor
    # Re-open the database as a fresh process would; old references remain readable.
    store = SQLiteStore(tmp_path / "state.db")
    ref = catalog.entries[0].history_ref
    page = store.read_history(task.id, ref, offset=0, limit=7)
    assert page.content == fragments[0].visible_text[:7]
    assert page.next_offset == 7
    assert page.evidence_metadata["version"] == "v1"
    other = store.create_task(Task(goal="other", repository=str(tmp_path)))
    with pytest.raises(KeyError):
        store.read_history(other.id, ref)
    with pytest.raises(ValueError, match="source manifest"):
        store.store_evidence_catalog(other.id, catalog, fragments, sources)


def test_fragment_store_keeps_redacted_json_slices_byte_stable(tmp_path):
    from patchloop.domain import Task
    from patchloop.persistence import SQLiteStore

    store = SQLiteStore(tmp_path / "state.db")
    task = store.create_task(Task(goal="fragments", repository=str(tmp_path)))
    text = json.dumps({"output": "prefix " * 500 + 'secret=[REDACTED]", invoked=True)'})
    entry = store.append_history(task.id, source_key="observed", kind="tool_result", content=text)
    sources = [source(entry.content, entry=entry)]
    catalog, fragments = build_catalog(task.id, sources)
    assert len(fragments) > 1
    assert store.store_evidence_catalog(task.id, catalog, fragments, sources) == catalog.history_ref
    for record, fragment in zip(catalog.entries, fragments, strict=True):
        page = store.read_history(task.id, record.history_ref, offset=0, limit=8000)
        assert page.content == fragment.visible_text


def test_reduced_view_reuses_original_fragment_without_recursive_wrappers(tmp_path):
    from patchloop.context.fragments import freeze_fragment_sources, verify_frozen_sources
    from patchloop.domain import Task
    from patchloop.persistence import SQLiteStore
    from patchloop.providers.base import ModelMessage

    store = SQLiteStore(tmp_path / "state.db")
    task = store.create_task(Task(goal="reuse fragments", repository=str(tmp_path)))
    original = store.append_history(
        task.id, source_key="observed", kind="tool_result", content="中文" * 1400
    )
    sources = [source(original.content, entry=original)]
    catalog, fragments = build_catalog(task.id, sources)
    store.store_evidence_catalog(task.id, catalog, fragments, sources)
    kept = fragments[1]
    ref = catalog.entries[1].history_ref
    message = ModelMessage(
        role="tool",
        tool_call_id="call",
        content=json.dumps(
            {
                "tool_name": "read_file",
                "call_id": "call",
                "success": True,
                "history_ref": original.ref,
                "history_reduced": True,
                "output": {
                    "fragments": [
                        {"ref": ref, "text": kept.visible_text},
                        {"ref": catalog.entries[0].history_ref, "omitted": True},
                    ]
                },
            },
            ensure_ascii=False,
        ),
    )
    for _ in range(3):
        frozen = freeze_fragment_sources(
            [message], store.list_task_history(task.id), task_id=task.id
        )
        next_catalog, next_fragments = build_catalog(task.id, frozen)
        verify_frozen_sources(next_catalog, next_fragments, frozen)
        assert next_fragments == [kept]
        assert next_catalog.entries[0].history_ref == ref
        assert frozen[0].visible_text == kept.visible_text
        store.store_evidence_catalog(task.id, next_catalog, next_fragments, frozen)
    records = [
        e for e in store.list_task_history(task.id) if e.source_key.startswith("evidence-fragment:")
    ]
    assert len(records) == len(fragments)
    corrupt = frozen[0].model_copy(update={"visible_text": "fabricated"})
    with pytest.raises(ValueError, match="reused fragment source changed"):
        build_catalog(task.id, [corrupt])


def test_folded_logs_keep_original_refs_and_are_derived_on_next_cycle(tmp_path):
    from patchloop.compaction_config import tiered_experiment_profile
    from patchloop.context.fragments import freeze_fragment_sources
    from patchloop.context.reduction import plan_reduction
    from patchloop.domain import Task, ToolCall
    from patchloop.persistence import SQLiteStore
    from patchloop.providers.base import ModelMessage, ProviderRequest

    store = SQLiteStore(tmp_path / "state.db")
    task = store.create_task(Task(goal="log provenance", repository=str(tmp_path)))
    text = "diagnostic observation repeated without semantic inference\n" * 50
    original = store.append_history(task.id, source_key="command", kind="tool_result", content=text)
    observed = source(text, index=1, entry=original)
    observed = observed.model_copy(update={"origin": {**observed.origin, "tool_name": "run_tests"}})
    catalog, fragments = build_catalog(task.id, [observed])
    store.store_evidence_catalog(task.id, catalog, fragments, [observed])
    request = ProviderRequest(
        request_id="r",
        task_id=task.id,
        step_index=0,
        purpose="agent_step",
        messages=(
            ModelMessage(
                role="assistant",
                content="",
                tool_calls=[ToolCall(id="c", name="run_tests", arguments={})],
            ),
            ModelMessage(
                role="tool",
                tool_call_id="c",
                content=json.dumps(
                    {
                        "tool_name": "run_tests",
                        "call_id": "c",
                        "output": text,
                        "success": False,
                        "exit_code": 1,
                        "history_ref": original.ref,
                    }
                ),
            ),
        ),
    )
    plan = plan_reduction(
        request, tiered_experiment_profile("fragment-framework-v1"), catalog, fragments, [observed]
    )
    frozen = freeze_fragment_sources(
        plan.messages, store.list_task_history(task.id), task_id=task.id
    )
    folded = [item for item in frozen if item.origin.get("body_transform")]
    assert folded
    assert all(item.source_kind == "prior_summary" for item in folded)
    assert all(item.origin["prior_evidence_refs"] for item in folded)
    next_catalog, next_fragments = build_catalog(task.id, frozen)
    store.store_evidence_catalog(task.id, next_catalog, next_fragments, frozen)
    changed = json.loads(plan.messages[1].content)
    piece = next(p for p in changed["output"]["fragments"] if p.get("log_folds"))
    piece["log_folds"][0]["count"] += 1
    tampered = [
        plan.messages[0],
        plan.messages[1].model_copy(update={"content": json.dumps(changed)}),
    ]
    with pytest.raises(ValueError, match="log fold changed"):
        freeze_fragment_sources(tampered, store.list_task_history(task.id), task_id=task.id)


@pytest.mark.parametrize("shared", [False, True])
def test_prior_summary_preserves_reference_chain_without_expanding_source_bodies(tmp_path, shared):
    from patchloop.context.builder import context_block
    from patchloop.context.fragments import freeze_fragment_sources
    from patchloop.domain import Task
    from patchloop.persistence import SQLiteStore

    store = SQLiteStore(tmp_path / "state.db")
    task = store.create_task(Task(goal="summary chain", repository=str(tmp_path)))
    original = store.append_history(
        task.id,
        source_key="observed",
        kind="tool_result",
        content="original observation must not be expanded",
    )
    sources = [source(original.content, entry=original)]
    catalog, fragments = build_catalog(task.id, sources)
    store.store_evidence_catalog(task.id, catalog, fragments, sources)
    reference = catalog.entries[0].history_ref
    summary = {
        "paths": ["src/example.py"],
        "decisions": [
            "historical derived assertion",
            "evidence_references="
            + json.dumps(
                {
                    "E000001": {"history_ref": reference, "prior_evidence_refs": [original.ref]},
                }
            ),
        ],
    }
    if shared:
        table = {"E000001": {"history_ref": reference, "prior_evidence_group": "P000001"}}
        summary["decisions"][-1] = "evidence_references=" + json.dumps(table)
        summary["decisions"].insert(
            0, "evidence_reference_groups=" + json.dumps({"P000001": [original.ref]})
        )
    message = context_block("summary", "epoch-1", 1, {"text": json.dumps(summary)})
    store.append_history(
        task.id, source_key="summary", kind="program_publication", content=message.content
    )
    frozen = freeze_fragment_sources([message], store.list_task_history(task.id), task_id=task.id)
    assert len(frozen) == 1 and frozen[0].source_kind == "prior_summary"
    assert frozen[0].origin["prior_evidence_refs"] == [reference, original.ref]
    assert original.content not in frozen[0].visible_text
    assert "summary_paths" not in frozen[0].origin
    summary["decisions"][summary["decisions"].index("historical derived assertion")] = (
        "[finding] historical derived assertion [E000001]"
    )
    projected_message = context_block("summary", "epoch-1", 1, {"text": json.dumps(summary)})
    store.append_history(
        task.id,
        source_key="projected-summary",
        kind="program_publication",
        content=projected_message.content,
    )
    projected = freeze_fragment_sources(
        [projected_message],
        store.list_task_history(task.id),
        task_id=task.id,
        project_prior_facts=True,
        preserve_path_index=True,
    )
    assert len(projected) == 1
    assert projected[0].visible_text == "[finding] historical derived assertion"
    assert projected[0].source_kind == "prior_summary"
    assert projected[0].origin["summary_paths"] == ["src/example.py"]
    assert projected[0].origin["prior_evidence_refs"] == [reference, original.ref]
    projected_catalog, projected_fragments = build_catalog(task.id, projected)
    store.store_evidence_catalog(task.id, projected_catalog, projected_fragments, projected)
    assert store.read_history(task.id, projected_catalog.entries[0].history_ref).content
    next_catalog, next_fragments = build_catalog(task.id, frozen)
    assert all(f.source_kind == "prior_summary" and f.prior_evidence_refs for f in next_fragments)
    store.store_evidence_catalog(task.id, next_catalog, next_fragments, frozen)
    page = store.read_history(task.id, next_catalog.entries[0].history_ref)
    assert page.evidence_metadata["source_kind"] == "prior_summary"
    assert page.evidence_metadata["prior_evidence_refs"] == [reference, original.ref]
    missing = message.model_copy(
        update={"content": message.content.replace(reference, "history:h-" + "f" * 64)}
    )
    with pytest.raises(ValueError, match="reference unreadable"):
        freeze_fragment_sources([missing], store.list_task_history(task.id), task_id=task.id)
    if shared:
        bad_table = {"E000001": {"history_ref": reference, "prior_evidence_group": "missing"}}
        summary["decisions"][-1] = "evidence_references=" + json.dumps(bad_table)
        missing_group = context_block("summary", "epoch-1", 1, {"text": json.dumps(summary)})
        with pytest.raises(ValueError, match="group unreadable"):
            freeze_fragment_sources(
                [missing_group], store.list_task_history(task.id), task_id=task.id
            )


def test_shared_reference_groups_preserve_expanded_mapping_without_repeated_chains():
    from patchloop.context.compaction import measure_summary
    from patchloop.context.fragments import FragmentEvidenceState, render_fragment_summary
    from patchloop.context.summary_evidence import FragmentCandidate

    chain = ["history:h-" + str(index).zfill(64) for index in range(30)]
    observed = source("observed line\n" * 200).model_copy(
        update={"source_kind": "prior_summary", "origin": {"prior_evidence_refs": chain}}
    )
    catalog, fragments = build_catalog("task", [observed])
    aliases = [entry.alias for entry in catalog.entries[:3]]
    assert len(aliases) == 3
    state = FragmentEvidenceState(
        render_version="shared_provenance_v3",
        catalog=catalog,
        fragments=fragments,
        sources=[observed],
        allowed_evidence_ids=aliases,
    )
    candidate = FragmentCandidate.model_validate(
        {
            "status": "summary",
            "items": [
                {"kind": "finding", "text": "observed fact", "evidence_ids": [alias]}
                for alias in aliases
            ],
            "open_questions": [],
        }
    )
    shared = render_fragment_summary(candidate, state)
    sparse = render_fragment_summary(
        candidate, state.model_copy(update={"render_version": "sparse_metadata_v2"})
    )
    groups = json.loads(shared["decisions"][-2].split("=", 1)[1])
    assert groups == {"P000001": chain}
    expanded = json.loads(shared["decisions"][-1].split("=", 1)[1])
    for metadata in expanded.values():
        metadata["prior_evidence_refs"] = groups[metadata.pop("prior_evidence_group")]
    assert expanded == json.loads(sparse["decisions"][-1].split("=", 1)[1])
    assert shared["decisions"][:-2] == sparse["decisions"][:-1]
    assert all(f.prior_evidence_refs == chain for f in fragments)
    compact = render_fragment_summary(
        candidate, state.model_copy(update={"render_version": "compact_links_v4"})
    )
    lookup = json.loads(compact["decisions"][-1].split("=", 1)[1])
    for alias, metadata in lookup.items():
        assert metadata["history_ref"] == expanded[alias]["history_ref"]
        assert metadata["source_kind"] == "prior_summary"
        assert "prior_evidence_refs" not in metadata
    assert compact["decisions"][:-1] == sparse["decisions"][:-1]
    minimal = render_fragment_summary(
        candidate, state.model_copy(update={"render_version": "lookup_links_v5"})
    )
    assert minimal["decisions"][:-1] == compact["decisions"][:-1]
    assert json.loads(minimal["decisions"][-1].split("=", 1)[1]) == {
        alias: {"history_ref": metadata["history_ref"]} for alias, metadata in lookup.items()
    }
    assert (
        measure_summary(
            json.dumps(minimal), epoch_id="epoch", limit=12288
        ).published_estimated_units
        < measure_summary(
            json.dumps(compact), epoch_id="epoch", limit=12288
        ).published_estimated_units
    )
    shared_units = measure_summary(
        json.dumps(shared), epoch_id="epoch", limit=12288
    ).published_estimated_units
    assert shared_units < (
        measure_summary(json.dumps(sparse), epoch_id="epoch", limit=12288).published_estimated_units
    )
    assert (
        measure_summary(
            json.dumps(compact), epoch_id="epoch", limit=12288
        ).published_estimated_units
        < shared_units
    )


def test_store_rejects_tampered_source_before_writing(tmp_path):
    from patchloop.domain import Task
    from patchloop.persistence import SQLiteStore

    store = SQLiteStore(tmp_path / "state.db")
    task = store.create_task(Task(goal="fragments", repository=str(tmp_path)))
    entry = store.append_history(task.id, source_key="observed", kind="tool_result", content="safe")
    sources = [source("safe", entry=entry)]
    catalog, fragments = build_catalog(task.id, sources)
    with pytest.raises(ValueError, match="hash or range"):
        store.store_evidence_catalog(
            task.id,
            catalog,
            [fragments[0].model_copy(update={"visible_sha256": "0" * 64})],
            sources,
        )


def test_path_index_keeps_exact_unique_paths_and_bounds_program_overhead():
    from patchloop.context.fragments import (
        FragmentCandidate,
        FragmentEvidenceState,
        render_fragment_summary,
    )

    sources = [
        source("def check(): pass", index=i).model_copy(
            update={
                "origin": {
                    "path": f"src/package_{i}/policy.py",
                    "start_line": 1,
                    "summary_paths": ["src/previous/runtime.py", "src/package_0/policy.py"],
                }
            }
        )
        for i in range(40)
    ]
    catalog, fragments = build_catalog("paths", sources)
    state = FragmentEvidenceState(
        render_version="lookup_paths_v6",
        catalog=catalog,
        fragments=fragments,
        sources=sources,
        allowed_evidence_ids=[e.alias for e in catalog.entries],
    )
    candidate = FragmentCandidate.model_validate(
        {
            "status": "summary",
            "items": [
                {
                    "kind": "finding",
                    "text": "The helper is in policy.py.",
                    "evidence_ids": [e.alias],
                }
                for e in catalog.entries
            ],
            "open_questions": [],
        }
    )
    rendered = render_fragment_summary(candidate, state)
    assert len(rendered["paths"]) == 32
    assert sum(map(len, rendered["paths"])) <= 2048
    assert rendered["paths"] == [s.origin["path"] for s in sources[:32]]
    small = candidate.model_copy(update={"items": candidate.items[:2]})
    paths = render_fragment_summary(small, state)["paths"]
    assert paths == [
        "src/package_0/policy.py",
        "src/package_1/policy.py",
        "src/previous/runtime.py",
    ]
    old = render_fragment_summary(
        small, state.model_copy(update={"render_version": "lookup_links_v5"})
    )
    assert old["paths"] == []
    assert old["decisions"] == render_fragment_summary(small, state)["decisions"]
