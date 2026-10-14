"""Offline payment/replay boundaries for same-history attribution probes."""

from datetime import UTC, datetime

import pytest

from benchmarks import context_pair_probe as probe
from benchmarks.post_stability_common import read, sha
from patchloop.context.presentation import semantic_hash
from patchloop.evaluation.swebench import write_json
from patchloop.providers.base import ModelMessage, ModelResponse, ModelUsage
from patchloop.providers.contracts import ProviderBinding
from tests.support.fragment_fixtures import deepseek_binding


def fixture(tmp_path):
    data = deepseek_binding().model_dump(mode="json")
    data["transport"]["max_retries"] = 0
    data["fingerprint"] = ""
    binding = ProviderBinding.model_validate(data)
    messages = [
        ModelMessage(role="user", content="State the observed rule.").model_dump(mode="json"),
        ModelMessage(role="assistant", content="A is allowed only if B.").model_dump(mode="json"),
    ]
    source = {"messages": messages, "tools": [], "epoch_id": "first", "prior_compactions": 0}
    source["source_fingerprint"] = semantic_hash(
        {"epoch": "first", "messages": messages, "tools": []}
    )
    path = tmp_path / "source.json"
    write_json(path, source)
    write_json(
        path.with_name("publication.json"),
        {
            "source_sha256": sha(path),
            "messages": [
                *messages[:1],
                ModelMessage(role="user", content="Summary: A requires B.").model_dump(mode="json"),
            ],
            "intent": {
                "source_fingerprint": source["source_fingerprint"],
                "tiered_state": {"reduction_plan": {"messages": messages}},
            },
        },
    )
    paths = probe.freeze_probes(tmp_path, path, tmp_path / "protocol", "sample", binding)
    return [read(p) for p in paths]


class Provider:
    calls = 0

    def __init__(self, *, fail=False):
        self.fail = fail

    def complete_request(self, request, **kwargs):
        self.calls += 1
        if self.fail:
            raise ConnectionError("unknown response")
        return ModelResponse(
            content="A is allowed only if B.",
            usage=ModelUsage(
                input_tokens=100,
                output_tokens=20,
                input_tokens_reported=True,
                output_tokens_reported=True,
            ),
        )


def run(tmp_path, manifest, provider):
    return probe.run_probe(
        tmp_path,
        manifest,
        tmp_path / "results" / manifest["arm"],
        provider=provider,
        clock=lambda: datetime(2026, 10, 11, tzinfo=UTC),
    )


def test_same_history_arms_keep_input_and_resume_after_saved_response(tmp_path, monkeypatch):
    manifests = fixture(tmp_path)
    assert [m["arm"] for m in manifests] == ["raw", "reduced", "published"]
    assert all(m["request"]["messages"][-1]["content"] == probe.PROMPT for m in manifests)
    assert manifests[0]["request"]["messages"][:-1] == read(tmp_path / "source.json")["messages"]
    provider = Provider()
    original = probe.write_json
    interrupted = False

    def interrupt_summary(path, data):
        nonlocal interrupted
        if path.name == "summary.json" and not interrupted:
            interrupted = True
            raise KeyboardInterrupt("response and receipt saved; outcome not yet saved")
        return original(path, data)

    monkeypatch.setattr(probe, "write_json", interrupt_summary)
    with pytest.raises(KeyboardInterrupt):
        run(tmp_path, manifests[0], provider)
    assert provider.calls == 1
    result = run(tmp_path, manifests[0], provider)
    assert result["usage_known"] and result["api_requests"] == 1
    assert run(tmp_path, manifests[0], provider) == result
    assert provider.calls == 1


def test_unknown_usage_never_resends(tmp_path):
    manifest = fixture(tmp_path)[0]
    provider = Provider(fail=True)
    with pytest.raises(ConnectionError):
        run(tmp_path, manifest, provider)
    with pytest.raises(ValueError, match="needs receipt audit"):
        run(tmp_path, manifest, provider)
    assert provider.calls == 1


def test_changed_evidence_rejected_before_send(tmp_path):
    manifest = fixture(tmp_path)[0]
    write_json(tmp_path / "source.json", {"tampered": True})
    provider = Provider()
    with pytest.raises(ValueError, match="evidence changed"):
        run(tmp_path, manifest, provider)
    assert provider.calls == 0


def test_oversized_pair_rejected_in_preflight(tmp_path):
    fixture(tmp_path)
    source = read(tmp_path / "source.json")
    source["messages"][1]["content"] = "x" * 500000
    source["source_fingerprint"] = semantic_hash(
        {
            "epoch": source["epoch_id"],
            "messages": source["messages"],
            "tools": source["tools"],
        }
    )
    write_json(tmp_path / "source.json", source)
    published = read(tmp_path / "publication.json")
    published["source_sha256"] = sha(tmp_path / "source.json")
    published["intent"]["source_fingerprint"] = source["source_fingerprint"]
    write_json(tmp_path / "publication.json", published)
    with pytest.raises(ValueError, match="paired input does not fit"):
        probe.freeze_probes(
            tmp_path, tmp_path / "source.json", tmp_path / "other", "oversized", deepseek_binding()
        )
