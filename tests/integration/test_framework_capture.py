import json

import pytest

from benchmarks.framework_capture import AttributionRuntime
from benchmarks.post_stability_common import sha
from patchloop.context.presentation import semantic_hash
from patchloop.domain import TaskStatus
from tests.support.fragment_fixtures import setup_fragment_runtime


@pytest.mark.parametrize(
    "gate,crash",
    [
        ("always_summarize", False),
        ("below_trigger", False),
        ("always_summarize", True),
    ],
)
def test_capture_preserves_real_before_and_after_for_summary_and_reduction(tmp_path, gate, crash):
    class InterruptOnce(AttributionRuntime):
        armed = crash

        def configure_model_calls(self, calls):
            calls = super().configure_model_calls(calls)
            original_commit_response = calls.commit_response

            def commit_response(request_id, value):
                committed = original_commit_response(request_id, value)
                receipt = self.state_store.get_provider_request(request_id)
                if self.armed and receipt.purpose.value == "epoch_compression":
                    self.armed = False
                    raise KeyboardInterrupt("compression response committed")
                return committed

            calls.commit_response = commit_response
            return calls

    runtime, task, provider, store, counts = setup_fragment_runtime(
        tmp_path,
        runtime_class=InterruptOnce,
        after_reduction=gate,
    )
    if crash and gate == "always_summarize":
        with pytest.raises(KeyboardInterrupt, match="compression response committed"):
            runtime.run(task)
        result = runtime.resume(store.get_task(task.id), store.get_checkpoint(task.id))
    else:
        result = runtime.run(task)
    assert result.status is TaskStatus.COMPLETED, result.report
    paths = list((tmp_path / "context-captures").glob("step-*/source.json"))
    assert len(paths) == 1
    source = json.loads(paths[0].read_text(encoding="utf-8"))
    published = json.loads(paths[0].with_name("publication.json").read_text(encoding="utf-8"))
    assert source["prior_compactions"] == source["prior_reductions"] == 0
    assert published["source_sha256"] == sha(paths[0])
    assert (
        semantic_hash(
            {
                "epoch": source["epoch_id"],
                "messages": source["messages"],
                "tools": source["tools"],
            }
        )
        == published["intent"]["source_fingerprint"]
        == source["source_fingerprint"]
    )
    after = published["messages"]
    assert any(
        [m.model_dump(mode="json") for m in messages][: len(after)] == after
        for messages, tools in provider.requests
        if tools
    )
    assert counts["summaries"] == (gate == "always_summarize")
    for path in (tmp_path / "context-captures/requests").glob("*.json"):
        request = json.loads(path.read_text(encoding="utf-8"))
        receipt = store.get_provider_request(request["request"]["request_id"])
        assert receipt.input_digest == request["input_digest"]
        assert request["visibility"] == "prepared_only_verify_receipt_before_use"
    # Existing artifacts are immutable; mismatched retries cannot overwrite evidence.
    with pytest.raises(ValueError, match="artifact changed"):
        runtime._save(paths[0], {"different": True})
    assert json.loads(paths[0].read_text(encoding="utf-8")) == source
