"""Immutable fragments of safety-filtered visible observations, never semantic verdicts."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from itertools import pairwise
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from patchloop.context.history import HistoryEntry, content_hash, history_id
from patchloop.context.reduction import visible_text_units
from patchloop.context.summary_evidence import (
    CONSTRAINTS,
    NEXT_STEP,
    FragmentCandidate,
    Source,
    digest,
)
from patchloop.providers.base import ModelMessage

SEGMENTER_VERSION = "structure_lines_v1"
SUMMARY_RENDER_VERSION: Final = "shared_provenance_v3"
MAX_CATALOG_ENTRIES = 4096
MAX_CATALOG_BYTES = 2 * 1024 * 1024


class EvidenceFragment(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["evidence_fragment_v1"] = "evidence_fragment_v1"
    segmenter_version: Literal["structure_lines_v1"] = SEGMENTER_VERSION
    identity: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_kind: str
    source_identity: str
    history_refs: list[str]
    ref_hashes: dict[str, str]
    source_visible_sha256: str
    visible_text: str
    visible_sha256: str
    start: int = Field(ge=0)
    end: int = Field(ge=0)
    path: str | None = None
    version: str | None = None
    qualified_symbol: str | None = Field(default=None, exclude_if=lambda v: v is None)
    line_start: int | None = None
    line_end: int | None = None
    json_pointer: str | None = None
    parent: str
    previous: str | None = None
    next: str | None = None
    partial_structure: bool = False
    partial_line: bool = False
    capture_incomplete: bool = False
    prior_evidence_refs: list[str] = Field(default_factory=list)


class CatalogEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    alias: str = Field(pattern=r"^E[0-9]{6}$")
    identity: str
    history_ref: str
    source_index: int = Field(ge=0)
    source_id: str


class FragmentCatalog(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["evidence_catalog_v1"] = "evidence_catalog_v1"
    task_id: str
    segmenter_version: Literal["structure_lines_v1"] = SEGMENTER_VERSION
    source_fingerprint: str
    entries: list[CatalogEntry] = Field(max_length=MAX_CATALOG_ENTRIES)
    catalog_hash: str

    @property
    def history_ref(self) -> str:
        return "history:" + history_id(self.task_id, "evidence-catalog:" + self.catalog_hash)


class FragmentEvidenceState(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    render_version: Literal[
        "full_metadata_v1", "sparse_metadata_v2", "shared_provenance_v3", "compact_links_v4",
        "lookup_links_v5", "lookup_paths_v6",
    ] = Field(
        default="full_metadata_v1", exclude_if=lambda value: value == "full_metadata_v1"
    )
    catalog: FragmentCatalog
    fragments: list[EvidenceFragment]
    sources: list[Source]
    allowed_evidence_ids: list[str]
    accepted_candidate: FragmentCandidate | None = None
    candidate_hash: str | None = None
    rendered_hash: str | None = None
    validation: dict[str, Any] = Field(default_factory=dict)


def verify_fragment_state(state: FragmentEvidenceState) -> None:
    verify_catalog(state.catalog, state.fragments)
    verify_frozen_sources(state.catalog, state.fragments, state.sources)
    allowed = set(state.allowed_evidence_ids)
    if len(allowed) != len(state.allowed_evidence_ids) or not allowed <= {
        entry.alias for entry in state.catalog.entries
    }:
        raise ValueError("allowed evidence IDs changed")
    if state.accepted_candidate is not None and (
        state.candidate_hash != digest(state.accepted_candidate.model_dump(mode="json"))
        or state.validation.get("semantic_validation") != "not_performed"
        or state.validation.get("structural_validation") != "passed"
        or validate_fragment_candidate(state.accepted_candidate, state)
    ):
        raise ValueError("accepted fragment candidate changed")


def verify_frozen_sources(catalog, fragments, sources) -> None:
    if digest([source.model_dump(mode="json") for source in sources]) != catalog.source_fingerprint:
        raise ValueError("fragment source fingerprint changed")
    expected = {
        fragment.identity: fragment for source in sources for fragment in segment_source(source)
    }
    actual = {fragment.identity: fragment for fragment in fragments}
    if expected != actual:
        raise ValueError("fragment source metadata changed")
    source_map = {source.source_id: source for source in sources}
    for entry in catalog.entries:
        source = source_map.get(entry.source_id)
        if (
            source is None
            or source.source_index != entry.source_index
            or actual[entry.identity].source_identity != source_identity(source)
            or actual[entry.identity] not in segment_source(source)
        ):
            raise ValueError("fragment catalog source changed")


def validate_fragment_candidate(
    candidate: FragmentCandidate,
    state: FragmentEvidenceState,
) -> list[dict[str, str]]:
    allowed = set(state.allowed_evidence_ids)
    source_map = {source.source_id: source for source in state.sources}
    entries = {entry.alias: entry for entry in state.catalog.entries}
    issues = []
    for field in ("items", "open_questions"):
        for index, item in enumerate(getattr(candidate, field)):
            for position, alias in enumerate(item.evidence_ids):
                pointer = f"/{field}/{index}/evidence_ids/{position}"
                if alias not in allowed:
                    issues.append(
                        {"code": "unknown_evidence_id", "pointer": pointer, "evidence_id": alias}
                    )
                elif not source_map[entries[alias].source_id].readable:
                    issues.append(
                        {"code": "evidence_unreadable", "pointer": pointer, "evidence_id": alias}
                    )
    return issues


def render_fragment_summary(candidate: FragmentCandidate, state: FragmentEvidenceState):
    if validate_fragment_candidate(candidate, state):
        raise ValueError("cannot render unseen or unreadable fragment evidence")
    selected = {
        alias
        for item in [*candidate.items, *candidate.open_questions]
        for alias in item.evidence_ids
    }
    mapping = {fragment.identity: fragment for fragment in state.fragments}
    references = {}
    groups = {}
    group_ids = {}
    for entry in state.catalog.entries:
        if entry.alias in selected:
            fragment = mapping[entry.identity]
            references[entry.alias] = {
                "history_ref": entry.history_ref,
                **fragment.model_dump(
                    include={
                        "source_kind",
                        "path",
                        "version",
                        "qualified_symbol",
                        "start",
                        "end",
                        "line_start",
                        "line_end",
                        "partial_structure",
                        "partial_line",
                        "capture_incomplete",
                        "prior_evidence_refs",
                    }
                ),
            }
            if state.render_version != "full_metadata_v1":
                # Missing optional metadata denotes the stored default. Keep zero
                # offsets, true warnings and reference chains; full records remain
                # available through history_ref. Old intents retain their renderer.
                references[entry.alias] = {
                    key: value
                    for key, value in references[entry.alias].items()
                    if value is not None and value is not False and value != []
                }
            if state.render_version == "shared_provenance_v3" and fragment.prior_evidence_refs:
                chain = tuple(fragment.prior_evidence_refs)
                if chain not in group_ids:
                    group_ids[chain] = f"P{len(group_ids) + 1:06}"
                    groups[group_ids[chain]] = list(chain)
                references[entry.alias].pop("prior_evidence_refs")
                references[entry.alias]["prior_evidence_group"] = group_ids[chain]
            if state.render_version == "compact_links_v4":
                # The immutable referenced fragment retains complete metadata and
                # its ancestor links. Publication needs only a useful lookup index.
                for key in ("start", "end", "version", "prior_evidence_refs"):
                    references[entry.alias].pop(key, None)
            if state.render_version in {"lookup_links_v5", "lookup_paths_v6"}:
                references[entry.alias] = {"history_ref": entry.history_ref}

    paths = []
    if state.render_version == "lookup_paths_v6":
        selected_sources = {entry.source_id for entry in state.catalog.entries
                            if entry.alias in selected}
        direct = [source.origin.get("path") for source in state.sources
                  if source.source_id in selected_sources]
        inherited = [path for source in state.sources if source.source_id in selected_sources
                     for path in source.origin.get("summary_paths", [])]
        # Orientation metadata, not proof of an edge or a complete repository inventory.
        # Preserve whole paths, deduplicate once, and bound program-owned overhead.
        for path in [*direct, *inherited]:
            if not isinstance(path, str) or not path or path == "." or path in paths:
                continue
            if len(paths) < 32 and sum(map(len, paths)) + len(path) <= 2048:
                paths.append(path)

    def render(item, label):
        return f"[{label}] {item.text} [{', '.join(dict.fromkeys(item.evidence_ids))}]"

    decisions = [render(item, item.kind) for item in candidate.items if item.kind != "failure"]
    if groups:
        decisions.append(
            "evidence_reference_groups="
            + json.dumps(groups, ensure_ascii=False, separators=(",", ":"))
        )
    if references:
        decisions.append(
            "evidence_references="
            + json.dumps(references, ensure_ascii=False, separators=(",", ":"))
        )
    return {
        "constraints": [CONSTRAINTS],
        "paths": paths,
        "decisions": decisions,
        "failures": [render(item, item.kind) for item in candidate.items if item.kind == "failure"],
        "tests": [],
        "unfinished": [render(item, "open_question") for item in candidate.open_questions],
        "next_step": NEXT_STEP,
    }


def is_evidence_record(source_key: str) -> bool:
    return source_key.startswith(
        ("evidence-fragment:", "evidence-catalog:", "tool-display:", "compaction-invalidated:")
    )


def reused_fragment(source: Source) -> EvidenceFragment | None:
    record = source.origin.get("reused_fragment")
    if record is None:
        return None
    fragment = EvidenceFragment.model_validate(record)
    verify_fragment(fragment)
    if (
        source.visible_text != fragment.visible_text
        or source.source_kind != fragment.source_kind
        or source.visible_sha256 != fragment.visible_sha256
        or len(source.history_refs) != 1
        or source.ref_hashes.get(source.history_refs[0]) != content_hash(fragment.model_dump_json())
    ):
        raise ValueError("reused fragment source changed")
    return fragment


def source_identity(source: Source) -> str:
    reused = reused_fragment(source)
    if reused is not None:
        return reused.source_identity
    return digest(
        {
            "kind": source.source_kind,
            "refs": source.history_refs,
            "ref_hashes": source.ref_hashes,
            "visible_hash": source.visible_sha256,
            "path": source.origin.get("path"),
            "version": source.origin.get("version"),
            "start_line": source.origin.get("start_line"),
            "start_offset": source.origin.get("start_offset"),
        }
    )


def freeze_fragment_sources(
    messages: Sequence[ModelMessage],
    entries: Sequence[HistoryEntry],
    *,
    task_id: str,
    next_messages: Sequence[ModelMessage] = (),
    partition: dict[str, Any] | None = None,
    project_prior_facts: bool = False,
    preserve_path_index: bool = False,
) -> list[Source]:
    """Extend the existing freezer with verified structured visible rows, never raw expansion."""
    from patchloop.context.builder import parse_context_block
    from patchloop.context.summary_evidence import freeze_sources

    frozen = freeze_sources(
        messages, entries, task_id=task_id, next_messages=next_messages, partition=partition
    )
    history = {entry.ref: entry for entry in entries if entry.task_id == task_id}
    sources = []
    for source in frozen.catalog:
        message = messages[source.source_index]
        try:
            visible = json.loads(message.content)
        except ValueError:
            visible = None
        if message.role == "tool" and isinstance(visible, dict) and visible.get("history_reduced"):
            output = visible.get("output", {})
            if isinstance(output, dict) and isinstance(output.get("output"), dict):
                output = output["output"]
            pieces = output.get("fragments", []) if isinstance(output, dict) else []
            for piece in pieces:
                entry = history.get(piece.get("ref"))
                if (
                    entry is None
                    or not entry.readable
                    or entry.content is None
                    or content_hash(entry.content) != entry.content_sha256
                ):
                    raise ValueError("reduced history fragment is unreadable")
                fragment = EvidenceFragment.model_validate_json(entry.content)
                verify_fragment(fragment)
                expected_text = fragment.visible_text
                derived = bool(piece.get("log_folds"))
                if derived:
                    from patchloop.context.reduction import fold_log_lines

                    expected_text, expected_folds = fold_log_lines(fragment.visible_text)
                    if piece["log_folds"] != expected_folds:
                        raise ValueError("reduced log fold changed")
                if "text" in piece and piece["text"] != expected_text:
                    raise ValueError("reduced history fragment text changed")
                if "text" not in piece:
                    continue
                sources.append(
                    source.model_copy(
                        update={
                            "source_id": f"s{len(sources):04d}",
                            "source_kind": "prior_summary" if derived else fragment.source_kind,
                            "visible_text": expected_text,
                            "visible_sha256": content_hash(expected_text),
                            "history_refs": [entry.ref],
                            "ref_hashes": {entry.ref: entry.content_sha256},
                            "readable": True,
                            "origin": {
                                **source.origin,
                                **(
                                    {
                                        "prior_evidence_refs": [entry.ref],
                                        "body_transform": "deterministic_log_fold_v1",
                                    }
                                    if derived
                                    else {"reused_fragment": fragment.model_dump(mode="json")}
                                ),
                            },
                        }
                    )
                )
            continue
        if (
            message.role == "tool"
            and isinstance(visible, dict)
            and visible.get("tool_name") == "read_history"
        ):
            page = visible.get("output")
            if isinstance(page, dict) and isinstance(page.get("evidence_metadata"), dict):
                entry = history.get(page.get("ref"))
                if (
                    entry is None
                    or entry.content is None
                    or content_hash(entry.content) != entry.content_sha256
                ):
                    raise ValueError("read_history evidence record changed")
                fragment = EvidenceFragment.model_validate_json(entry.content)
                verify_fragment(fragment)
                text = page["content"]
                offset = page.get("offset", 0)
                if text != fragment.visible_text[offset : offset + len(text)]:
                    raise ValueError("read_history evidence page changed")
                sources.append(
                    source.model_copy(
                        update={
                            "source_id": f"s{len(sources):04d}",
                            "source_kind": fragment.source_kind,
                            "visible_text": text,
                            "visible_sha256": content_hash(text),
                            "history_refs": [entry.ref],
                            "ref_hashes": {entry.ref: entry.content_sha256},
                            "readable": True,
                            "capture_incomplete": fragment.capture_incomplete,
                            "origin": {
                                **source.origin,
                                "path": fragment.path,
                                "version": fragment.version,
                                **({"qualified_symbol": fragment.qualified_symbol}
                                   if fragment.qualified_symbol else {}),
                                "prior_evidence_refs": fragment.history_refs,
                                "start_offset": offset,
                                "partial_line": fragment.partial_line,
                                **(
                                    {"reused_fragment": fragment.model_dump(mode="json")}
                                    if offset == 0 and text == fragment.visible_text
                                    else {}
                                ),
                            },
                        }
                    )
                )
                continue
        search_body = visible.get("output") if isinstance(visible, dict) else None
        if (
            message.role == "tool"
            and isinstance(search_body, dict)
            and search_body.get("schema_version") == "patchloop.search-evidence.v1"
        ):
            saved_hits = []
            verified_refs = {}
            refs = [visible["history_ref"]] if visible.get("history_ref") else source.history_refs
            for ref in refs:
                entry = history.get(ref)
                if (
                    entry is None
                    or not entry.readable
                    or entry.content is None
                    or entry.call_id != message.tool_call_id
                    or entry.kind != "tool_result"
                ):
                    raise ValueError("search evidence source unreadable")
                if content_hash(entry.content) != entry.content_sha256:
                    raise ValueError("search evidence source changed")
                verified_refs[entry.ref] = entry.content_sha256
                saved = json.loads(entry.content)
                result = saved.get("result", saved)
                body = result.get("output")
                if isinstance(body, str):
                    body = json.loads(body)
                if isinstance(body, dict):
                    saved_hits.extend(body.get("hits", []))
            for hit in search_body.get("hits", []):
                originals = [
                    item
                    for item in saved_hits
                    if item.get("symbol_id") == hit.get("symbol_id")
                    and item.get("path") == hit.get("path")
                    and item.get("source_digest") == hit.get("source_digest")
                ]
                for snippet in hit.get("snippets", []):
                    if (
                        not any(snippet in item.get("snippets", []) for item in originals)
                        or content_hash(snippet["text"]) != snippet["content_sha256"]
                    ):
                        raise ValueError("visible search snippet changed")
                    lines = snippet["text"].split("\n")
                    if len(lines) != snippet["end_line"] - snippet["start_line"] + 1:
                        raise ValueError("search snippet range changed")
                    for offset, text in enumerate(lines):
                        sources.append(
                            source.model_copy(
                                update={
                                    "source_id": f"s{len(sources):04d}",
                                    "visible_text": text,
                                    "visible_sha256": content_hash(text),
                                    "history_refs": list(verified_refs),
                                    "ref_hashes": verified_refs,
                                    "readable": bool(verified_refs),
                                    "capture_incomplete": any(
                                        history[ref].capture_incomplete for ref in verified_refs
                                    ),
                                    "origin": {
                                        **source.origin,
                                        "tool_name": visible.get("tool_name"),
                                        "path": hit["path"],
                                        "version": hit["source_digest"],
                                        "start_line": snippet["start_line"] + offset,
                                        "start_offset": 0,
                                        "symbol_id": hit.get("symbol_id"),
                                        "partial_line": offset == len(lines) - 1
                                        and not snippet.get("last_line_complete", True),
                                    },
                                }
                            )
                        )
            continue
        if (
            message.role == "tool"
            and isinstance(visible, dict)
            and visible.get("tool_name") in {"run_tests", "run_command"}
        ):
            body = visible.get("output")
            if isinstance(body, dict):
                body = body.get("output")
            if isinstance(body, str):
                sources.append(
                    source.model_copy(
                        update={
                            "source_id": f"s{len(sources):04d}",
                            "visible_text": body,
                            "visible_sha256": content_hash(body),
                            "origin": {
                                **source.origin,
                                "tool_name": visible["tool_name"],
                                "tool_success": visible.get("success"),
                            },
                        }
                    )
                )
                continue
        if (
            message.role == "tool"
            and isinstance(visible, dict)
            and (
                visible.get("schema_version") == "patchloop.bounded-observation.v2"
                or visible.get("read_presentation") == "numbered_v1"
            )
        ):
            entry = history.get(visible.get("history_ref"))
            if (
                entry is None
                or entry.call_id != message.tool_call_id
                or entry.kind != "tool_result"
                or not entry.readable
                or entry.content is None
                or content_hash(entry.content) != entry.content_sha256
            ):
                raise ValueError("evidence_storage_unavailable: visible source unreadable")
            saved = json.loads(entry.content)
            saved = saved.get("result", saved)
            body = json.loads(saved["output"])
            rows = visible.get("output", [])
            if visible.get("read_presentation") == "numbered_v1":
                from patchloop.context.read_presentation import verified_read_rows

                rows = verified_read_rows(visible, body)
            if not isinstance(rows, list):
                raise ValueError("invalid visible observation rows")
            grouped: list[tuple[list[dict[str, Any]], str | None]] = []
            contiguous = body["source"].get("line_grouping") == "contiguous_v1"
            for row in rows:
                if row not in body["rows"]:
                    raise ValueError("visible observation changed")
                scopes = [scope for scope in body["source"].get("code_scopes", [])
                          if scope["start_line"] <= row.get("line", 0) <= scope["end_line"]]
                scope = min(scopes, key=lambda s: s["end_line"] - s["start_line"]) if scopes else {}
                symbol = scope.get("symbol")
                previous = grouped[-1][0][-1] if grouped else None
                if (contiguous and previous is not None and symbol == grouped[-1][1]
                        and not previous.get("partial_line") and not row.get("partial_line")
                        and not previous.get("start_offset") and not row.get("start_offset")
                        and row["line"] == previous["line"] + 1):
                    grouped[-1][0].append(row)
                else:
                    grouped.append(([row], symbol))
            for group, symbol in grouped:
                row = group[0]
                text = "\n".join(item["text"] for item in group)
                origin = {
                    **source.origin,
                    **body["source"],
                    "path": row.get("path", body["source"].get("path")),
                    "version": row.get("version", body["source"].get("version")),
                    "start_line": row.get("line"),
                    "start_offset": row.get("start_offset", 0),
                    "row": row,
                    **({"qualified_symbol": symbol} if symbol else {}),
                    "tool_name": saved.get("tool_name"),
                    "partial_line": row.get("partial_line", False),
                }
                sources.append(
                    source.model_copy(
                        update={
                            "source_id": f"s{len(sources):04d}",
                            "visible_text": text,
                            "visible_sha256": content_hash(text),
                            "origin": origin,
                            "history_refs": [entry.ref],
                            "ref_hashes": {entry.ref: entry.content_sha256},
                            "readable": True,
                            "capture_incomplete": entry.capture_incomplete,
                        }
                    )
                )
        else:
            block = parse_context_block(message)
            if source.source_kind == "prior_summary" and block and block["kind"] == "summary":
                try:
                    summary = json.loads(block["payload"]["text"])
                except (ValueError, KeyError, TypeError):
                    summary = {}
                referenced = {}
                prior_aliases = set()
                groups = {}
                for decision in summary.get("decisions", []) if isinstance(summary, dict) else []:
                    if isinstance(decision, str) and decision.startswith(
                        "evidence_reference_groups="
                    ):
                        try:
                            parsed_groups = json.loads(decision.split("=", 1)[1])
                        except ValueError as exc:
                            raise ValueError("prior summary evidence groups malformed") from exc
                        if not isinstance(parsed_groups, dict) or any(
                            not isinstance(refs, list) or not refs
                            or any(not isinstance(ref, str) for ref in refs)
                            for refs in parsed_groups.values()
                        ) or set(groups) & set(parsed_groups):
                            raise ValueError("prior summary evidence groups malformed")
                        groups.update(parsed_groups)
                for decision in summary.get("decisions", []) if isinstance(summary, dict) else []:
                    if not isinstance(decision, str) or not decision.startswith(
                        "evidence_references="
                    ):
                        continue
                    try:
                        table = json.loads(decision[len("evidence_references=") :])
                    except ValueError:
                        continue
                    if not isinstance(table, dict):
                        continue
                    prior_aliases.update(table)
                    for metadata in table.values():
                        if not isinstance(metadata, dict):
                            continue
                        refs = [
                            metadata.get("history_ref"),
                            *metadata.get("prior_evidence_refs", []),
                        ]
                        if "prior_evidence_group" in metadata:
                            group_id = metadata["prior_evidence_group"]
                            if not isinstance(group_id, str) or group_id not in groups:
                                raise ValueError("prior summary evidence group unreadable")
                            refs.extend(groups[group_id])
                        for ref in refs:
                            if not isinstance(ref, str):
                                raise ValueError("prior summary evidence reference unreadable")
                            entry = history.get(ref)
                            if (
                                entry is None
                                or not entry.readable
                                or entry.content is None
                                or content_hash(entry.content) != entry.content_sha256
                            ):
                                raise ValueError("prior summary evidence reference unreadable")
                            referenced[entry.ref] = entry.content_sha256
                if referenced:
                    source = source.model_copy(
                        update={
                            "history_refs": list(
                                dict.fromkeys([*source.history_refs, *referenced])
                            ),
                            "ref_hashes": {**source.ref_hashes, **referenced},
                            "origin": {**source.origin, "prior_evidence_refs": list(referenced)},
                        }
                    )
                if preserve_path_index and isinstance(summary, dict):
                    paths = summary.get("paths", [])
                    if not isinstance(paths, list) or any(not isinstance(p, str) for p in paths):
                        raise ValueError("prior summary paths malformed")
                    if paths:
                        source = source.model_copy(update={
                            "origin": {**source.origin, "summary_paths": paths},
                        })
                if project_prior_facts and referenced:
                    # Publish only the previous digest's claims to the next
                    # compressor. Old local aliases and the lookup table are not
                    # facts, and cannot be compared with this cycle's catalog.
                    projected = []
                    for field in ("decisions", "failures", "unfinished"):
                        for index, text in enumerate(summary.get(field, [])):
                            if not isinstance(text, str) or text.startswith(
                                ("evidence_references=", "evidence_reference_groups=")
                            ):
                                continue
                            match = re.search(r" \[(E\d{6}(?:, E\d{6})*)\]$", text)
                            if match and set(match[1].split(", ")) <= prior_aliases:
                                text = text[:match.start()]
                            projected.append((f"/{field}/{index}", text))
                    if projected:
                        for pointer, text in projected:
                            sources.append(source.model_copy(update={
                                "source_id": f"s{len(sources):04d}",
                                "visible_text": text,
                                "visible_sha256": content_hash(text),
                                "origin": {**source.origin,
                                           "summary_projection": "facts_v1",
                                           "summary_pointer": pointer},
                            }))
                        continue
            sources.append(source.model_copy(update={"source_id": f"s{len(sources):04d}"}))
    return sources


def fragment_identity(source_id: str, visible_hash: str, start: int, end: int) -> str:
    return digest(
        {
            "source": source_id,
            "visible_hash": visible_hash,
            "start": start,
            "end": end,
            "segmenter_version": SEGMENTER_VERSION,
        }
    )


def _json_ranges(text: str) -> list[tuple[int, int, str]]:
    """Locate top-level values in the original JSON, without mixing decoded offsets."""
    decoder = json.JSONDecoder()
    try:
        parsed = json.loads(text)
        if not isinstance(parsed, (dict, list)):
            return []
        cursor = len(text) - len(text.lstrip()) + 1
        ranges = []
        for index in range(len(parsed)):
            while text[cursor].isspace() or text[cursor] == ",":
                cursor += 1
            pointer = f"/{index}"
            if isinstance(parsed, dict):
                key, cursor = decoder.raw_decode(text, cursor)
                pointer = "/" + key.replace("~", "~0").replace("/", "~1")
                while text[cursor].isspace() or text[cursor] == ":":
                    cursor += 1
            start = cursor
            _, cursor = decoder.raw_decode(text, cursor)
            ranges.append((start, cursor, pointer))
        return ranges
    except (ValueError, IndexError, TypeError):
        return []


def _text_ranges(text: str) -> list[tuple[int, int, None]]:
    """Recognize line-delimited blocks without claiming language-level semantics."""
    boundaries = [0]
    cursor = 0
    for line in text.splitlines(keepends=True):
        if cursor and re.match(
            r"^(?:def |class |async def |function |Traceback \(most recent call last\):|"
            r"={3,}|FAILED |ERROR |test_[^\s]+ .* (?:ok|FAIL|ERROR)\s*$)",
            line,
        ):
            boundaries.append(cursor)
        cursor += len(line)
        if not line.strip():
            boundaries.append(cursor)
    boundaries.append(len(text))
    boundaries = sorted(set(boundaries))
    return [(start, end, None) for start, end in pairwise(boundaries)]


def _line_ranges(text: str, start: int, end: int, target: int, maximum: int):
    """Prefer complete structures/lines; split one oversized Unicode line without overlap."""
    if visible_text_units(text[start:end]) <= maximum:
        yield start, end, False
        return
    cursor = start
    pending = start
    for line in text[start:end].splitlines(keepends=True):
        line_end = cursor + len(line)
        boundary = not line.strip() or bool(
            re.match(r"^(?:def |class |async def |function |Traceback |={3,}|FAILED |ERROR )", line)
        )
        if cursor > pending and (boundary or visible_text_units(text[pending:line_end]) > target):
            yield pending, cursor, False
            pending = cursor
        if visible_text_units(line) > maximum:
            while cursor < line_end:
                low, high = cursor + 1, line_end
                while low <= high:
                    middle = (low + high) // 2
                    if visible_text_units(text[cursor:middle]) <= maximum:
                        low = middle + 1
                    else:
                        high = middle - 1
                yield cursor, high, True
                cursor = high
            pending = cursor
        else:
            cursor = line_end
    if pending < end:
        yield pending, end, False


def segment_source(source: Source, *, target: int = 256, maximum: int = 512):
    if not 1 <= target <= maximum:
        raise ValueError("invalid fragment budgets")
    reused = reused_fragment(source)
    if reused is not None:
        return [reused]
    text = source.visible_text
    if content_hash(text) != source.visible_sha256:
        raise ValueError("source visible hash mismatch")
    identity = source_identity(source)
    structures = _json_ranges(text)
    if not structures:
        structures = _text_ranges(text)
    # Preserve JSON punctuation and keys in separate ranges so source offsets cover all text.
    covered = []
    cursor = 0
    for start, end, pointer in structures:
        if cursor < start:
            covered.append((cursor, start, None))
        covered.append((start, end, pointer))
        cursor = end
    if cursor < len(text):
        covered.append((cursor, len(text), None))
    fragments = []
    for start, end, pointer in covered:
        spans = list(_line_ranges(text, start, end, target, maximum))
        for lower, upper, partial_line in spans:
            visible = text[lower:upper]
            base_line = source.origin.get("start_line")
            fragments.append(
                EvidenceFragment(
                    identity=fragment_identity(identity, source.visible_sha256, lower, upper),
                    source_identity=identity,
                    source_kind=source.source_kind,
                    history_refs=source.history_refs,
                    ref_hashes=source.ref_hashes,
                    source_visible_sha256=source.visible_sha256,
                    visible_text=visible,
                    visible_sha256=content_hash(visible),
                    start=lower,
                    end=upper,
                    path=source.origin.get("path"),
                    version=source.origin.get("version"),
                    qualified_symbol=source.origin.get("qualified_symbol"),
                    line_start=(base_line + text[:lower].count("\n")) if base_line else None,
                    line_end=(base_line + text[: max(lower, upper - 1)].count("\n"))
                    if base_line
                    else None,
                    json_pointer=pointer,
                    parent=identity,
                    partial_structure=len(spans) > 1,
                    partial_line=partial_line or bool(source.origin.get("partial_line")),
                    capture_incomplete=source.capture_incomplete,
                    prior_evidence_refs=source.origin.get("prior_evidence_refs", []),
                )
            )
    return [
        fragment.model_copy(
            update={
                "previous": fragments[i - 1].identity if i else None,
                "next": fragments[i + 1].identity if i + 1 < len(fragments) else None,
            }
        )
        for i, fragment in enumerate(fragments)
    ]


def build_catalog(
    task_id: str, sources: Sequence[Source]
) -> tuple[FragmentCatalog, list[EvidenceFragment]]:
    entries = []
    fragments = {}
    for source in sources:
        for fragment in segment_source(source):
            fragments[fragment.identity] = fragment
            entries.append(
                CatalogEntry(
                    alias=f"E{len(entries) + 1:06d}",
                    identity=fragment.identity,
                    history_ref="history:"
                    + history_id(task_id, "evidence-fragment:" + fragment.identity),
                    source_index=source.source_index,
                    source_id=source.source_id,
                )
            )
            if len(entries) > MAX_CATALOG_ENTRIES:
                raise ValueError("evidence_storage_unavailable: catalog entry limit")
    payload = {
        "schema_version": "evidence_catalog_v1",
        "task_id": task_id,
        "segmenter_version": SEGMENTER_VERSION,
        "source_fingerprint": digest([s.model_dump(mode="json") for s in sources]),
        "entries": [entry.model_dump(mode="json") for entry in entries],
    }
    catalog = FragmentCatalog(**payload, catalog_hash=digest(payload))
    verify_catalog(catalog, list(fragments.values()))
    return catalog, list(fragments.values())


def verify_catalog(catalog: FragmentCatalog, fragments: Sequence[EvidenceFragment]) -> None:
    if digest(catalog.model_dump(mode="json", exclude={"catalog_hash"})) != catalog.catalog_hash:
        raise ValueError("evidence catalog hash mismatch")
    if len(catalog.model_dump_json().encode()) > MAX_CATALOG_BYTES:
        raise ValueError("evidence_storage_unavailable: catalog byte limit")
    mapping = {fragment.identity: fragment for fragment in fragments}
    if len(mapping) != len(fragments):
        raise ValueError("duplicate fragment identity")
    for index, entry in enumerate(catalog.entries):
        fragment = mapping.get(entry.identity)
        if fragment is None or entry.alias != f"E{index + 1:06d}":
            raise ValueError("invalid fragment manifest")
        if entry.history_ref != "history:" + history_id(
            catalog.task_id, "evidence-fragment:" + fragment.identity
        ):
            raise ValueError("cross-task fragment reference")
        verify_fragment(fragment)


def verify_fragment(fragment: EvidenceFragment) -> None:
    if (
        fragment.identity
        != fragment_identity(
            fragment.source_identity, fragment.source_visible_sha256, fragment.start, fragment.end
        )
        or fragment.visible_sha256 != content_hash(fragment.visible_text)
        or fragment.end - fragment.start != len(fragment.visible_text)
        or visible_text_units(fragment.visible_text) > 512
    ):
        raise ValueError("evidence fragment hash or range mismatch")


def visible_catalog_records(
    catalog: FragmentCatalog, fragments: Sequence[EvidenceFragment], allowed: set[str]
) -> list[dict[str, Any]]:
    mapping = {fragment.identity: fragment for fragment in fragments}
    if not allowed <= {entry.alias for entry in catalog.entries}:
        raise ValueError("unknown evidence alias")
    return [
        {
            "id": entry.alias,
            "history_ref": entry.history_ref,
            **mapping[entry.identity].model_dump(
                include={
                    "source_kind",
                    "path",
                    "version",
                    "qualified_symbol",
                    "line_start",
                    "line_end",
                    "start",
                    "end",
                    "json_pointer",
                    "partial_structure",
                    "partial_line",
                    "capture_incomplete",
                    "visible_text",
                }
            ),
        }
        for entry in catalog.entries
        if entry.alias in allowed
    ]
