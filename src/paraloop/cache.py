"""Compatibility exports for :mod:`paraloop.prompt_cache.diagnostics`.

Use ``paraloop.prompt_cache`` or its explicit submodules for new imports.
"""

from paraloop.prompt_cache.diagnostics import (
    CacheDiagnostics,
    CacheDiagnosticsSnapshot,
    CacheLayoutReason,
    CacheLayoutTrace,
    CacheRequestFingerprint,
    CacheSectionFingerprint,
    PromptCacheDiagnostics,
    PromptCacheDiagnosticsSnapshot,
    fingerprint_json,
    fingerprint_request,
    fingerprint_text,
)

__all__ = [
    "CacheDiagnostics",
    "CacheDiagnosticsSnapshot",
    "CacheLayoutReason",
    "CacheLayoutTrace",
    "CacheRequestFingerprint",
    "CacheSectionFingerprint",
    "PromptCacheDiagnostics",
    "PromptCacheDiagnosticsSnapshot",
    "fingerprint_json",
    "fingerprint_request",
    "fingerprint_text",
]
