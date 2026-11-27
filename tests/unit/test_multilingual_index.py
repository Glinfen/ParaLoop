import hashlib
import json
import os
from codecs import BOM_UTF8
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from patchloop.cli import app
from patchloop.intelligence import (
    RepositoryIndexer,
    RepositorySearch,
    RepositorySnapshot,
    SymbolKind,
    tree_sitter_index,
)
from patchloop.intelligence.cache import RepositorySearchSession, repository_index_path
from patchloop.intelligence.tree_sitter_index import CodeIndexUnavailableError
from tests.support.multilingual_repository import (
    DEFINITIONS,
    TEST_PAIRS,
    skip_without_code_index,
    write_mixed_repository,
)


@pytest.fixture
def multilingual_repo(tmp_path):
    skip_without_code_index()
    write_mixed_repository(tmp_path)
    return tmp_path


def test_mixed_index_extracts_symbols_and_relationships(multilingual_repo):
    snapshot = RepositoryIndexer(multilingual_repo, index_mode="multilingual").build()
    assert snapshot.index_mode == "multilingual"
    assert all(item.parse_error is None for item in snapshot.files)
    files = {item.path: item for item in snapshot.files}
    assert {file.language for file in files.values()} == {
        "python",
        "go",
        "java",
        "javascript",
        "typescript",
    }
    symbols = {symbol.qualified_name: symbol for item in files.values() for symbol in item.symbols}
    assert {name: symbols[name].path for name in DEFINITIONS} == DEFINITIONS
    assert symbols["example.Invoice.Invoice"].kind == SymbolKind.METHOD
    assert symbols["calc.Calculator"].kind == SymbolKind.TYPE
    assert symbols["web/fees::Rate"].kind == SymbolKind.TYPE
    assert symbols["web/fees::Kind"].kind == SymbolKind.TYPE
    assert symbols["web/fees::calculateFees"].kind == SymbolKind.FUNCTION
    assert symbols["calc.Calculator.Divide"].signature == (
        "func (c *Calculator[T]) Divide(dividend, divisor int) int"
    )

    references = {item.name: item for item in files["calc/divide.go"].references}
    assert references["normalize"].target_symbol_ids == [symbols["calc.normalize"].id]
    assert files["calc/divide_test.go"].imports == ["example.test/project/calc", "testing"]
    assert files["web/fees.spec.js"].references[0].target_symbol_ids == [
        symbols["web/fees::calculateFees"].id
    ]
    assert {(item.source_path, item.test_path) for item in snapshot.test_mappings} == TEST_PAIRS
    assert next(
        item.reasons for item in snapshot.test_mappings if item.test_path == "calc/divide_test.go"
    ) == ["same-directory Go test filename"]
    assert next(
        item.reasons for item in snapshot.test_mappings if item.test_path == "web/fees.spec.js"
    ) == ["imports ./fees", "same-directory JS/TS test filename"]
    overloads = [
        symbol
        for symbol in files["java/src/main/java/example/Invoice.java"].symbols
        if symbol.name == "round"
    ]
    assert len(overloads) == 2 and overloads[0].start_line == overloads[1].start_line
    assert overloads[0].id != overloads[1].id
    callers = {
        ref.name: ref.scope_symbol_id
        for ref in files["java/src/main/java/example/Invoice.java"].references
    }
    assert [callers["refine"], callers["size"]] == [item.id for item in overloads]


def test_every_language_returns_replayable_locations(multilingual_repo):
    indexer = RepositoryIndexer(multilingual_repo, index_mode="multilingual")
    search = RepositorySearch(multilingual_repo, indexer.build())
    for symbol, path in DEFINITIONS.items():
        hit = search.search(symbol, limit=1)[0]
        assert (hit.symbol, hit.path) == (symbol, path)
        assert hit.features["file_type"] == 1.0
        suffix = "ast" if path.endswith(".py") else "tree-sitter"
        assert hit.source.startswith(f"{suffix}+text+")
        source = (multilingual_repo / path).read_bytes()
        lines = source.decode().splitlines()
        assert hit.snippet == "\n".join(lines[hit.start_line - 1 : hit.end_line])
        evidence = search.evidence_search(symbol, scope=path, query_kind="symbol")
        assert evidence["status"] == "ok"
        assert evidence["coverage"]["complete_parse"]
        result = evidence["hits"][0]
        assert result["source_digest"] == hashlib.sha256(source).hexdigest()
        assert result["symbol_range"] == {"start_line": hit.start_line, "end_line": hit.end_line}
        for window in result["snippets"]:
            assert window["text"] == "\n".join(lines[window["start_line"] - 1 : window["end_line"]])
            assert window["content_sha256"] == hashlib.sha256(window["text"].encode()).hexdigest()


def test_index_isolates_languages_packages_and_ambiguous_imports(multilingual_repo):
    new_files = {
        "other/normalize.go": "package calc\nfunc normalize(n int) int { return n }",
        "web/normalize.py": "def normalize(n): return n",
        "web/choose.js": "export function choose() { return 1; }",
        "web/choose.ts": "export function choose() { return 2; }",
        "web/probes.spec.js": (
            'import { choose } from "./choose";\n'
            'import { javascriptSubtotal } from "../../web/checkout";\n'
            "choose(); javascriptSubtotal([]); normalize(1);"
        ),
        "web/explicit.spec.js": 'import { choose } from "./choose.ts";\nchoose();',
        "web/bundle/index.ts": "export function bundled() { return 1; }",
        "web/bundle.spec.js": 'import { bundled } from "./bundle";\nbundled();',
        "node_modules/package/noise.js": "export function noise() {}",
        "vendor/noise.go": "package noise",
        "ignored.txt": "export function ignored() {}",
        "common/Common.java": "package same; class Common { void uniqueHelper() {} }",
        "different/Call.java": "package same; class Call { void call() { uniqueHelper(); } }",
    }
    for relative, source in new_files.items():
        path = multilingual_repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    snapshot = RepositoryIndexer(multilingual_repo, index_mode="multilingual").build()
    files = {item.path: item for item in snapshot.files}
    assert not {"ignored.txt", "node_modules/package/noise.js", "vendor/noise.go"} & files.keys()
    assert len(files["calc/divide.go"].references[0].target_symbol_ids) == 1
    assert files["different/Call.java"].references[0].target_symbol_ids == []
    assert all(not ref.target_symbol_ids for ref in files["web/probes.spec.js"].references)
    assert files["web/explicit.spec.js"].references[0].target_symbol_ids == [
        files["web/choose.ts"].symbols[1].id
    ]
    assert files["web/bundle.spec.js"].references[0].target_symbol_ids == [
        files["web/bundle/index.ts"].symbols[1].id
    ]
    assert not any(mapping.test_path == "web/probes.spec.js" for mapping in snapshot.test_mappings)


def test_error_coverage_and_utf8_source_positions(multilingual_repo):
    source = multilingual_repo / "line.go"
    body = "// 计算\r\npackage calc\r\n\r\nfunc BOMTotal() int {\r\n    return 3\r\n}\r\n"
    source.write_bytes(BOM_UTF8 + body.encode("utf-8"))
    (multilingual_repo / "broken.go").write_text("package calc\nfunc missing(", encoding="utf-8")
    (multilingual_repo / "broken.js").write_bytes(b"\xff")
    (multilingual_repo / "readme.txt").write_text("heading", encoding="utf-8")
    snapshot = RepositoryIndexer(multilingual_repo, index_mode="multilingual").build()
    files = {item.path: item for item in snapshot.files}
    assert files["broken.go"].parse_error and len(files["broken.go"].symbols) == 1
    assert files["broken.js"].parse_error and files["broken.js"].symbols == []
    assert files["line.go"].symbols[0].end_line == 6
    search = RepositorySearch(multilingual_repo, snapshot)
    location = search.evidence_search("calc.BOMTotal", query_kind="symbol", scope="line.go")
    assert location["hits"][0]["symbol_range"] == {"start_line": 4, "end_line": 6}
    query = search.evidence_search("func missing(", query_kind="text", scope="broken.go")
    assert query["hits"][0]["symbol_kind"] == "module"
    assert query["coverage"] == {
        "language": "Multilingual",
        "indexed_files": 1,
        "parse_errors": 1,
        "relationships": "name/import heuristics",
        "languages": {"go": {"indexed_files": 1, "parse_errors": 1}},
        "complete_parse": False,
    }
    assert "coverage_warning" in query
    empty = search.evidence_search("BOMTotal", query_kind="symbol", scope="readme.txt")
    assert empty["status"] == "no_match" and not empty["coverage"]["complete_parse"]
    assert "coverage_warning" in empty


def test_modes_keep_separate_caches_and_revalidate_content(multilingual_repo):
    python_path = repository_index_path(multilingual_repo)
    python_snapshot = RepositoryIndexer(multilingual_repo).build()
    python_snapshot.save(python_path)
    python_bytes = python_path.read_bytes()
    assert all(item.language == "python" for item in python_snapshot.files)
    assert "index_mode" not in python_snapshot.model_dump()
    assert all("language" not in item.model_dump() for item in python_snapshot.files)
    assert all(
        "scope_symbol_id" not in ref.model_dump()
        for item in python_snapshot.files
        for ref in item.references
    )

    index_path = repository_index_path(multilingual_repo, "multilingual")
    session = RepositorySearchSession(index_mode="multilingual")
    original = session.acquire(multilingual_repo, index_path)
    assert session.metrics["index_action"] == "built"
    with pytest.raises(ValueError, match="mode"):
        RepositorySnapshot.load(index_path)
    assert session.acquire(multilingual_repo, index_path) is original
    assert session.metrics["index_reason"] == "memory"
    other = RepositorySearchSession(index_mode="multilingual")
    assert other.acquire(multilingual_repo, index_path).snapshot.digest == original.snapshot.digest
    assert other.metrics["index_reason"] == "disk"

    source = multilingual_repo / "web/fees.ts"
    stat = source.stat()
    source.write_bytes(source.read_bytes().replace(b"0.10", b"0.20"))
    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    changed = session.search(multilingual_repo, index_path, "web/fees::calculateFees", limit=1)
    assert session.metrics["index_action"] == "built" and "0.20" in changed[0].snippet

    renamed = source.with_name("renamed.ts")
    source.rename(renamed)
    moved = session.acquire(multilingual_repo, index_path)
    assert any(item.path == "web/renamed.ts" for item in moved.snapshot.files)
    assert all(item.path != "web/fees.ts" for item in moved.snapshot.files)
    renamed.unlink()
    assert all(
        item.path != "web/renamed.ts"
        for item in session.acquire(multilingual_repo, index_path).snapshot.files
    )

    for contents in (
        "{",
        original.snapshot.model_copy(update={"parser_version": "outdated"}).model_dump_json(),
    ):
        index_path.write_text(contents, encoding="utf-8")
        session.invalidate()
        assert session.acquire(multilingual_repo, index_path)
        assert session.metrics["index_action"] == "built"
    assert python_path.read_bytes() == python_bytes
    assert RepositorySnapshot.load(python_path) == python_snapshot


def test_multilingual_query_retries_after_source_change(multilingual_repo, monkeypatch):
    session = RepositorySearchSession(index_mode="multilingual")
    index_path = repository_index_path(multilingual_repo, "multilingual")
    original_search = RepositorySearch.search
    search_calls = 0

    def search_then_edit(self, *args, **kwargs):
        nonlocal search_calls
        hits = original_search(self, *args, **kwargs)
        if search_calls == 0:
            source = multilingual_repo / "calc" / "divide.go"
            source.write_bytes(source.read_bytes().replace(b"/ divisor", b"+ divisor"))
        search_calls += 1
        return hits

    monkeypatch.setattr(RepositorySearch, "search", search_then_edit)
    hits = session.search(multilingual_repo, index_path, "calc.Calculator.Divide", limit=1)
    assert search_calls == 2 and "+ divisor" in hits[0].snippet


def test_cli_index_search_and_tools_share_mode(multilingual_repo):
    runner = CliRunner()
    options = ["--repo", str(multilingual_repo), "--code-index"]
    cold = runner.invoke(app, ["search", "calc.Calculator.Divide", *options, "--limit", "1"])
    assert cold.exit_code == 0, cold.output
    assert json.loads(cold.stdout)["index_rebuilt"]
    warm = runner.invoke(app, ["search", "calc.Calculator.Divide", *options, "--limit", "1"])
    assert warm.exit_code == 0, warm.output
    response = json.loads(warm.stdout)
    assert not response["index_rebuilt"]
    assert response["results"][0]["path"] == "calc/divide.go"
    index = runner.invoke(app, ["index", *options])
    assert index.exit_code == 0, index.output
    assert json.loads(index.stdout)["test_mappings"] == len(TEST_PAIRS)
    assert not repository_index_path(multilingual_repo).exists()
    tools = runner.invoke(app, ["tools", *options, "--python-index"])
    assert tools.exit_code == 0, tools.output
    descriptions = [
        tool["description"] for tool in json.loads(tools.stdout) if tool["name"] == "search_code"
    ]
    assert len(descriptions) == 1 and "JavaScript" in descriptions[0]


def test_missing_bindings_fail_before_creating_a_task(tmp_path, monkeypatch):
    def unavailable(name):
        raise ModuleNotFoundError(name)

    monkeypatch.setattr(tree_sitter_index, "import_module", unavailable)
    monkeypatch.setattr(
        "patchloop.cli.load_tree_sitter", tree_sitter_index.load_tree_sitter.__wrapped__
    )
    result = CliRunner().invoke(
        app, ["run", "Inspect repository", "--repo", str(tmp_path), "--code-index"]
    )
    assert result.exit_code != 0
    assert "tree-sitter" in result.output
    assert "uv sync --frozen --extra code-index" in result.output
    assert not (tmp_path / ".patchloop").exists()
    assert RepositoryIndexer(tmp_path).build().files == []


def test_abi_mismatch_reports_the_grammar(monkeypatch):
    binding = SimpleNamespace(
        MIN_COMPATIBLE_LANGUAGE_VERSION=13,
        LANGUAGE_VERSION=15,
        Language=lambda _capsule: SimpleNamespace(abi_version=99),
    )

    def fake_import(module):
        if module == "tree_sitter":
            return binding
        return SimpleNamespace(language=lambda: object())

    monkeypatch.setattr(tree_sitter_index, "import_module", fake_import)
    monkeypatch.setattr(tree_sitter_index, "version", lambda _name: "test")
    with pytest.raises(CodeIndexUnavailableError, match=r"tree-sitter-go.*ABI 99"):
        tree_sitter_index.load_tree_sitter.__wrapped__()
