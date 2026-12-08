from paraloop import CacheDiagnostics as root_diagnostics
from paraloop import MemoryPublicationUpdate as root_publication_update
from paraloop.cache import (
    CacheDiagnostics as legacy_diagnostics,
)
from paraloop.cache import (
    CacheLayoutTrace as legacy_trace,
)
from paraloop.cache import (
    fingerprint_request as legacy_fingerprint_request,
)
from paraloop.cache_epoch import CacheEpoch as legacy_epoch
from paraloop.memory_publication import (
    MEMORY_SNAPSHOT_V2_PREFIX as legacy_snapshot_v2_prefix,
)
from paraloop.memory_publication import MemoryDeltaPublisher as legacy_publisher
from paraloop.memory_publication import MemoryPublicationUpdate as legacy_publication_update
from paraloop.prompt_cache import (
    MEMORY_SNAPSHOT_V2_PREFIX,
    CacheDiagnostics,
    CacheEpoch,
    CacheLayoutTrace,
    MemoryDeltaPublisher,
    MemoryPublicationUpdate,
    diagnostics,
    epoch,
    fingerprint_request,
    layout,
    publication,
)
from paraloop.prompt_cache.layout import PromptLayout
from paraloop.prompt_layout import PromptLayout as legacy_layout


def test_legacy_modules_are_identity_preserving_reexports() -> None:
    assert legacy_diagnostics is CacheDiagnostics is root_diagnostics
    assert legacy_trace is CacheLayoutTrace
    assert legacy_fingerprint_request is fingerprint_request
    assert legacy_epoch is CacheEpoch
    assert legacy_layout is PromptLayout is layout.PromptLayout
    assert legacy_publisher is MemoryDeltaPublisher
    assert legacy_publication_update is MemoryPublicationUpdate
    assert root_publication_update is MemoryPublicationUpdate
    assert legacy_snapshot_v2_prefix == MEMORY_SNAPSHOT_V2_PREFIX


def test_prompt_cache_package_exports_only_stable_public_names() -> None:
    assert "_canonical_json" not in diagnostics.__all__
    assert "_normalize_summary" not in epoch.__all__
    assert "_payload_delta" not in publication.__all__
