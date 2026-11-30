"""Offline parser and retrieval lifecycle measurements for pinned corpora."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import platform
import random
import re
import statistics
import subprocess
from contextlib import ExitStack
from functools import partial
from importlib.metadata import version
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

from tree_sitter import Language, Parser
from tree_sitter_python import language

from patchloop.evaluation.manifest import repository_tree_sha256
from patchloop.intelligence.index import (
    RepositoryIndexer,
    decode_python,
    is_test_path,
    module_name,
)
from patchloop.intelligence.models import CodeSymbol, IndexedFile, SymbolKind
from patchloop.tools.base import ToolContext
from patchloop.tools.intelligence import SearchCodeInput, SearchCodeTool
from patchloop.tools.readonly import (
    PortableSearchTextInput,
    SearchTextTool,
    _files_under,
    _matches_pattern,
)

TOP_K = 5
SEED = 20261127


def _write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _add_symbol(
    item: IndexedFile, scope: str, name: str, kind: SymbolKind, line: int, end_line: int
) -> str:
    qualified = f"{scope}.{name}" if scope else name
    item.symbols.append(
        CodeSymbol(
            id=f"{item.path}:{qualified}:{line}",
            name=name,
            qualified_name=qualified,
            kind=kind,
            path=item.path,
            start_line=line,
            end_line=end_line,
        )
    )
    return qualified


def _ast_symbols(item: IndexedFile, root: ast.AST) -> None:
    pending = [(root, item.module, False)]
    while pending:
        node, scope, in_class = pending.pop()
        if isinstance(node, ast.ClassDef):
            scope = _add_symbol(item, scope, node.name, SymbolKind.CLASS, node.lineno, node.lineno)
            in_class = True
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            kind = SymbolKind.METHOD if in_class else SymbolKind.FUNCTION
            scope = _add_symbol(item, scope, node.name, kind, node.lineno, node.lineno)
        pending.extend(
            (child, scope, in_class) for child in reversed(list(ast.iter_child_nodes(node)))
        )


def _tree_sitter_symbols(item: IndexedFile, root, content: bytes) -> None:
    pending = [(root, item.module, False)]
    while pending:
        node, scope, in_class = pending.pop()
        if node.type in {"class_definition", "function_definition"}:
            name_node = node.child_by_field_name("name")
            if name_node is None:
                raise ValueError(f"missing definition name in {item.path}")
            name = content[name_node.start_byte : name_node.end_byte].decode()
            line = node.start_point.row + 1
            if node.type == "class_definition":
                scope = _add_symbol(item, scope, name, SymbolKind.CLASS, line, line)
                in_class = True
            else:
                kind = SymbolKind.METHOD if in_class else SymbolKind.FUNCTION
                scope = _add_symbol(item, scope, name, kind, line, line)
        pending.extend((child, scope, in_class) for child in reversed(node.named_children))


class _PythonDefinitionsIndexer(RepositoryIndexer):
    """Benchmark-only definition-line records shared by the two Python parsers."""

    def __init__(
        self,
        repository: Path,
        *,
        index_mode: str,
        backend: str,
        parser: Parser,
        metrics: dict[str, float | int],
        parser_identity: str,
    ) -> None:
        if index_mode != "python":
            raise ValueError("definition-only comparison requires the Python index mode")
        super().__init__(repository)
        self.backend = backend
        self.parser = parser
        self.metrics = metrics
        self.parser_version += f"-definition-lines-v1-{parser_identity}"

    def _index_file(self, path: Path) -> IndexedFile:
        relative = path.relative_to(self.repository).as_posix()
        original = path.read_bytes()
        item = IndexedFile(
            path=relative,
            module=module_name(relative),
            digest=hashlib.sha256(original).hexdigest(),
            line_count=len(original.splitlines()),
            is_test=is_test_path(relative),
        )
        try:
            text = decode_python(original)
        except (SyntaxError, UnicodeError, LookupError) as exc:
            item.parse_error = str(exc)
            return item
        item.line_count = len(text.splitlines())
        _add_symbol(item, "", item.module, SymbolKind.MODULE, 1, max(1, item.line_count))
        source = text.encode("utf-8") if self.backend == "tree-sitter" else b""
        started = perf_counter()
        try:
            tree = (
                ast.parse(text, filename=relative)
                if self.backend == "ast"
                else self.parser.parse(source)
            )
        except SyntaxError as exc:
            item.parse_error = str(exc)
            return item
        finally:
            self.metrics["parser_ms"] += (perf_counter() - started) * 1000
            self.metrics["parsed_files"] += 1
        if isinstance(tree, ast.AST):
            _ast_symbols(item, tree)
        elif tree.root_node.has_error:
            item.parse_error = "tree-sitter syntax error"
        else:
            _tree_sitter_symbols(item, tree.root_node, source)
        return item


def _resolve_gold(corpus: Path, queries: list[dict]) -> list[dict]:
    resolved = []
    for item in queries:
        evidence = []
        for hint in item["evidence"]:
            path = (corpus / hint["path"]).resolve(strict=True)
            path.relative_to(corpus)
            pattern = re.compile(hint["pattern"])
            matching = [
                line_number
                for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
                if pattern.search(line)
            ]
            if len(matching) != 1:
                raise ValueError(f"{item['id']}: {hint['path']} matches {matching}")
            evidence.append({"path": hint["path"], "line": matching[0]})
        resolved.append({**item, "evidence": evidence})
    return resolved


def _verify_scope(corpus: Path, suffix: str) -> dict:
    context = ToolContext(corpus)
    context.code_understanding_profile = "portable_v1"
    text_paths = {
        path.relative_to(corpus).as_posix()
        for path in _files_under(corpus, context)
        if _matches_pattern(path, corpus, corpus, f"*{suffix}")
    }
    index_mode = "python" if suffix == ".py" else "multilingual"
    index_paths = {
        path.relative_to(corpus).as_posix()
        for path in RepositoryIndexer(corpus, index_mode=index_mode)._files()
    }
    if not index_paths or index_paths != text_paths:
        raise ValueError(
            f"retrieval scope mismatch in {corpus.name}, "
            f"{len(text_paths - index_paths)} text-only, {len(index_paths - text_paths)} index-only"
        )
    return {"source_files": len(index_paths), "file_paths_sha256": _digest(sorted(index_paths))}


def _text_hits(output: str) -> list[dict]:
    hits = []
    paths = set()
    for row in output.splitlines():
        path, separator, tail = row.partition(":")
        if not separator or path in paths:
            continue
        line, separator, _text = tail.partition(":")
        if not separator or not line.isdigit():
            continue
        paths.add(path)
        hits.append({"path": path, "start_line": int(line), "end_line": int(line), "symbol": None})
        if len(hits) == TOP_K:
            break
    return hits


def _structured_hits(output: str) -> list[dict]:
    hits = []
    for item in json.loads(output):
        hit = {key: item[key] for key in ("path", "start_line", "end_line", "symbol")}
        visible_lines = len(item["snippet"].splitlines())
        hit["end_line"] = min(hit["end_line"], hit["start_line"] + visible_lines - 1)
        hits.append(hit)
    return hits


def _definition_identity(tool: SearchCodeTool) -> dict:
    assert tool.session.searcher is not None
    files = tool.session.searcher.snapshot.files
    definitions = [
        (
            item.path,
            bool(item.parse_error),
            sorted(
                (symbol.qualified_name, symbol.kind.value, symbol.start_line, symbol.end_line)
                for symbol in item.symbols
            ),
        )
        for item in files
    ]
    return {
        "definition_digest": _digest(definitions),
        "indexed_files": len(files),
        "symbols": sum(len(item.symbols) for item in files),
        "parse_errors": sum(item.parse_error is not None for item in files),
    }


def _invoke(tool, corpus: Path, suffix: str, query: dict) -> dict:
    context = ToolContext(corpus)
    context.code_understanding_profile = "portable_v1"
    if isinstance(tool, SearchTextTool):
        arguments = PortableSearchTextInput(
            query=query["query"], pattern=f"*{suffix}", case_sensitive=True, max_results=500
        )
    else:
        arguments = SearchCodeInput(query=query["query"], max_results=TOP_K)
    started = perf_counter()
    output = context._run_policy_checked(tool, arguments)
    elapsed_ms = (perf_counter() - started) * 1000
    if isinstance(tool, SearchTextTool):
        if context.diagnostics.get("discovery_backend") != "ripgrep":
            raise RuntimeError("the text baseline requires ripgrep")
        hits = _text_hits(output)
    else:
        hits = _structured_hits(output)
    evidence = query["evidence"]
    return {
        "query_id": query["id"],
        "elapsed_ms": elapsed_ms,
        "hits": hits,
        "file_hit_at_5": (
            any(gold["path"] == hit["path"] for gold in evidence for hit in hits)
            if evidence
            else None
        ),
        "complete_line_evidence": (
            all(
                any(
                    hit["path"] == gold["path"]
                    and hit["start_line"] <= gold["line"] <= hit["end_line"]
                    for hit in hits
                )
                for gold in evidence
            )
            if evidence
            else None
        ),
        "negative_false_positive": bool(hits) if not evidence else None,
        "output_bytes": len(output.encode()),
        "diagnostics": context.diagnostics.get("repository_search"),
    }


def _case(
    root: Path,
    output: Path,
    record: dict,
    arm: str,
    repetition: int,
    parser: Parser,
    samples,
) -> dict | None:
    corpus = root / "corpora" / record["id"]
    suffix = record["suffix"]
    queries = record["queries"]
    index_mode = "python" if suffix == ".py" else "multilingual"
    stats = {"parser_ms": 0.0, "parsed_files": 0}
    cache_path = output / "indexes" / f"{record['id']}-{arm}-{repetition}.json"
    tool = SearchTextTool() if arm == "text-rg" else SearchCodeTool(index_mode=index_mode)

    def sample(query: dict, phase: str) -> None:
        row = _invoke(tool, corpus, suffix, query)
        diagnostics = row["diagnostics"]
        if diagnostics is not None:
            if phase == "cold" and diagnostics["index_action"] != "built":
                raise RuntimeError(f"{arm}: expected a new index")
            if phase == "warm" and diagnostics["index_reason"] != "memory":
                raise RuntimeError(f"{arm}: expected a resident searcher")
            if phase == "disk-reload" and diagnostics["index_reason"] != "disk":
                raise RuntimeError(f"{arm}: expected a persisted snapshot")
        row.update(repository=record["id"], round=repetition, arm=arm, phase=phase)
        samples.write(json.dumps(row, ensure_ascii=False) + "\n")
        samples.flush()
        print(
            record["id"],
            repetition,
            arm,
            phase,
            query["id"],
            f"{row['elapsed_ms']:.2f} ms",
            flush=True,
        )

    with ExitStack() as stack:
        if isinstance(tool, SearchCodeTool):
            stack.enter_context(
                patch("patchloop.tools.intelligence.repository_index_path", return_value=cache_path)
            )
        if arm in {"ast-definitions", "tree-sitter-definitions"}:
            backend = "ast" if arm == "ast-definitions" else "tree-sitter"
            identity = backend
            if backend == "tree-sitter":
                identity += f"-{version('tree-sitter')}-{version('tree-sitter-python')}"
            stack.enter_context(
                patch(
                    "patchloop.intelligence.cache.RepositoryIndexer",
                    partial(
                        _PythonDefinitionsIndexer,
                        backend=backend,
                        parser=parser,
                        metrics=stats,
                        parser_identity=identity,
                    ),
                )
            )
        if isinstance(tool, SearchTextTool):
            _invoke(tool, corpus, suffix, queries[0])
        else:
            sample(queries[(repetition - 1) % len(queries)], "cold")
        for query in queries:
            sample(query, "warm")
        identity = None
        if isinstance(tool, SearchCodeTool):
            identity = {
                **_definition_identity(tool),
                **stats,
                "index_bytes": cache_path.stat().st_size,
            }
            if arm == "production":
                for query in queries:
                    tool.session.invalidate()
                    sample(query, "disk-reload")
        return identity


def _summary(rows: list[dict]) -> list[dict]:
    grouped = {}
    for row in rows:
        key = (row["repository"], row["arm"], row["phase"])
        grouped.setdefault(key, []).append(row)
    result = []
    for (repository, arm, phase), group in sorted(grouped.items()):
        times = [row["elapsed_ms"] for row in group]
        positive = [row for row in group if row["file_hit_at_5"] is not None]
        negative = [row for row in group if row["negative_false_positive"] is not None]
        result.append(
            {
                "repository": repository,
                "arm": arm,
                "phase": phase,
                "samples": len(group),
                "p50_ms": statistics.median(times),
                "p95_ms": statistics.quantiles(times, n=20, method="inclusive")[-1]
                if len(times) >= 20
                else None,
                "positive_queries": len(positive),
                "file_hits_at_5": sum(row["file_hit_at_5"] for row in positive),
                "complete_evidence_queries": sum(row["complete_line_evidence"] for row in positive),
                "negative_queries": len(negative),
                "negative_false_positives": sum(row["negative_false_positive"] for row in negative),
            }
        )
    return result


def _paired_checks(rows: list[dict], identities: list[dict]) -> dict:
    hits = {
        (row["repository"], row["round"], row["query_id"], row["arm"], row["phase"]): row["hits"]
        for row in rows
    }
    parser_rank_differences = []
    cache_rank_differences = []
    for (repo, repetition, query, arm, phase), ranked in hits.items():
        if (
            phase == "warm"
            and arm == "ast-definitions"
            and ranked != hits[repo, repetition, query, "tree-sitter-definitions", "warm"]
        ):
            parser_rank_differences.append([repo, repetition, query])
        if (
            phase == "warm"
            and arm == "production"
            and ranked != hits[repo, repetition, query, arm, "disk-reload"]
        ):
            cache_rank_differences.append([repo, repetition, query])
    definitions = {
        (item["repository"], item["round"], item["arm"]): item["definition_digest"]
        for item in identities
    }
    parser_definition_differences = [
        [repo, repetition]
        for (repo, repetition, arm), digest in definitions.items()
        if arm == "ast-definitions"
        and digest != definitions[repo, repetition, "tree-sitter-definitions"]
    ]
    return {
        "parser_definition_differences": parser_definition_differences,
        "parser_rank_differences": parser_rank_differences,
        "cache_rank_differences": cache_rank_differences,
    }


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("root", type=Path)
    cli.add_argument("--queries", required=True, type=Path)
    cli.add_argument("--output", required=True, type=Path)
    cli.add_argument("--rounds", type=int, default=1)
    args = cli.parse_args()
    if args.rounds < 1:
        cli.error("rounds must be positive")
    root = args.root.resolve(strict=True)
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    repositories = json.loads(args.queries.read_text(encoding="utf-8"))["repositories"]
    for record in repositories:
        repo = record["id"]
        revision = (root / "revisions" / repo).read_text(encoding="utf-8").strip()
        if revision != record["revision"]:
            raise ValueError(f"revision mismatch for {repo}: {revision}")
        corpus = root / "corpora" / repo
        record["digest"] = repository_tree_sha256(corpus)
        record.update(_verify_scope(corpus, record["suffix"]))
        record["queries"] = _resolve_gold(corpus, record["queries"])

    parser = Parser(Language(language()))
    _write_json(
        output / "configuration.json",
        {
            "protocol": "patchloop.parser-retrieval.v1",
            "rounds": args.rounds,
            "seed": SEED,
            "top_k_files": TOP_K,
            "text_result_lines_cap": 500,
            "python_parser_scope": "common definition lines without references or test mappings",
            "cold_definition": "application cache absent, OS cache uncontrolled",
            "python": platform.python_version(),
            "platform": platform.platform(),
            "ripgrep": subprocess.check_output(["rg", "--version"], text=True).splitlines()[0],
            "tree_sitter": version("tree-sitter"),
            "tree_sitter_python": version("tree-sitter-python"),
            "runner_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "queries_sha256": hashlib.sha256(args.queries.read_bytes()).hexdigest(),
            "source_sha256": hashlib.sha256((root / "source.tar").read_bytes()).hexdigest(),
            "repositories": repositories,
        },
    )

    identities = []
    randomizer = random.Random(SEED)
    with (output / "samples.jsonl").open("w", encoding="utf-8") as samples:
        for record in sorted(repositories, key=lambda item: item["source_files"]):
            arms = ["text-rg", "production"]
            if record["suffix"] == ".py":
                arms.extend(("ast-definitions", "tree-sitter-definitions"))
            for repetition in range(1, args.rounds + 1):
                randomizer.shuffle(arms)
                for arm in arms:
                    identity = _case(root, output, record, arm, repetition, parser, samples)
                    if identity is not None:
                        identities.append(
                            {
                                "repository": record["id"],
                                "round": repetition,
                                "arm": arm,
                                **identity,
                            }
                        )
                        _write_json(output / "index-samples.json", identities)
            if repository_tree_sha256(root / "corpora" / record["id"]) != record["digest"]:
                raise RuntimeError(f"corpus changed during measurement: {record['id']}")
    rows = [
        json.loads(line)
        for line in (output / "samples.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    _write_json(
        output / "report.json",
        {
            "status": "completed",
            "summary": _summary(rows),
            "index_samples": identities,
            "paired_checks": _paired_checks(rows, identities),
        },
    )
    print(f"completed {len(rows)} samples in {output}", flush=True)


if __name__ == "__main__":
    main()
