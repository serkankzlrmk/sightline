"""
Tests for SITREP stream nonce lifecycle — single-use, TTL, UID + job_id binding.

The nonce store lives in ``blueprints/helpers.py`` (single source of truth);
``server.py`` no longer re-exports the private ``_STREAM_NONCE_TTL`` symbol.
Importing the helper module directly keeps this suite independent of server
startup (Firebase, Chroma, MCP subprocesses) instead of skipping silently.
"""

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    from blueprints import helpers
    from blueprints.helpers import (
        _STREAM_NONCE_TTL,
        _consume_stream_nonce,
        _create_stream_nonce,
    )

    _IMPORT_ERROR = ""
except Exception as exc:  # pragma: no cover - dependency-less environments
    helpers = None
    _STREAM_NONCE_TTL = 0
    _create_stream_nonce = None
    _consume_stream_nonce = None
    _IMPORT_ERROR = f"{type(exc).__name__}: {exc}"

import pytest

pytestmark = pytest.mark.skipif(
    bool(_IMPORT_ERROR),
    reason=f"nonce helpers not importable ({_IMPORT_ERROR or 'unknown error'})",
)


class TestStreamNonce:
    def test_nonce_single_use(self):
        """A nonce can only be consumed once."""
        nonce = _create_stream_nonce("user-123", "job-abc")
        assert _consume_stream_nonce(nonce, "user-123", "job-abc") is True
        # Second use must fail
        assert _consume_stream_nonce(nonce, "user-123", "job-abc") is False

    def test_nonce_uid_binding(self):
        """A nonce created for user-A cannot be used by user-B."""
        nonce = _create_stream_nonce("user-A", "job-1")
        assert _consume_stream_nonce(nonce, "user-B", "job-1") is False
        # Original user can still use it
        assert _consume_stream_nonce(nonce, "user-A", "job-1") is True

    def test_nonce_job_id_binding(self):
        """A nonce created for job-A cannot be used for job-B."""
        nonce = _create_stream_nonce("user-1", "job-A")
        assert _consume_stream_nonce(nonce, "user-1", "job-B") is False
        # Correct job_id works
        assert _consume_stream_nonce(nonce, "user-1", "job-A") is True

    def test_nonce_invalid_returns_false(self):
        """A non-existent nonce returns False."""
        assert _consume_stream_nonce("fake-nonce-xyz", "user-1", "job-1") is False

    def test_nonce_empty_job_id_allows_any(self):
        """If nonce was created with empty job_id, any job_id is accepted (backward compat)."""
        nonce = _create_stream_nonce("user-1", "")
        assert _consume_stream_nonce(nonce, "user-1", "any-job") is True

    def test_nonce_expired_returns_false_and_is_purged(self):
        """An expired nonce is rejected and removed from the store."""
        assert _STREAM_NONCE_TTL > 0
        nonce = _create_stream_nonce("user-ttl", "job-ttl")
        with helpers._stream_nonces_lock:
            helpers._stream_nonces[nonce]["expires"] = time.time() - 1
        assert _consume_stream_nonce(nonce, "user-ttl", "job-ttl") is False
        assert nonce not in helpers._stream_nonces
