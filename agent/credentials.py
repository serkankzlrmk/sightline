"""
agent/credentials.py — Per-user LLM credential (BYOK) resolution and storage.

Phase 1 of the BYOK roadmap (docs/BYOK_ROADMAP_TR.md): a registered user may
store their own LLM API key (OpenRouter / OpenAI / Gemini). When present, every
model call for that user (main agent loop + memory gate/consolidation) runs on
their key instead of the server key; their daily message quota no longer
applies (the cost is theirs), while concurrency/capacity guards stay.

Storage: keys are encrypted with AES-256-GCM before hitting SQLite. The master
key comes from CREDENTIAL_MASTER_KEY (env) or an auto-generated file
(data/credential_master.key, mode 0600) so production never silently runs with
a predictable key. Plaintext keys are NEVER written to logs or API responses.

Public API used by the rest of the app:
    resolve_credential(uid)     -> CredentialContext | None
    model_allowed_for_provider(model_id, provider) -> bool
    default_model_for(provider) -> catalog key
    secondary_credential(credential) -> credential | None
"""

from __future__ import annotations

import base64
import logging
import os
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass

import requests
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

logger = logging.getLogger(__name__)

# ── Providers ─────────────────────────────────────────────────────────────────
# base_url: OpenAI-compatible chat endpoint the agent calls.
# models_url: cheap GET used to validate a key before storing it.
# model_prefix: which catalog ids (OpenRouter-style "vendor/model") the
#               provider can serve directly.

PROVIDERS: dict[str, dict] = {
    "openrouter": {
        "label": "OpenRouter",
        "base_url": "https://openrouter.ai/api/v1",
        # /models is PUBLIC on OpenRouter (accepts any bearer) — validate
        # against the authed key-info endpoint instead, so fake keys fail.
        "models_url": "https://openrouter.ai/api/v1/models",
        "validate_url": "https://openrouter.ai/api/v1/key",
        "model_prefix": None,  # serves the whole OpenRouter catalog
    },
    "openai": {
        "label": "OpenAI Platform",
        "base_url": "https://api.openai.com/v1",
        "models_url": "https://api.openai.com/v1/models",
        "validate_url": "https://api.openai.com/v1/models",
        "model_prefix": "openai/",
    },
    "google": {
        "label": "Google AI Studio (Gemini)",
        # OpenAI-compatible Gemini endpoint (same one config.GOOGLE_BASE_URL uses)
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "models_url": "https://generativelanguage.googleapis.com/v1beta/openai/models",
        "validate_url": "https://generativelanguage.googleapis.com/v1beta/openai/models",
        "model_prefix": "google/",
    },
    # NOTE (roadmap Faz 1b): "anthropic" needs the native SDK (no stable
    # OpenAI-compatible chat endpoint), so it is not offered yet.
}

# The memory pipeline's small model is a Google flash-lite id; only providers
# whose catalog includes it may run secondary calls on the user's key.
_SECONDARY_OK_PROVIDERS = ("openrouter", "google")


@dataclass(frozen=True)
class CredentialContext:
    """Resolved per-request LLM credential. `api_key` is plaintext — never log."""

    source: str  # "byok" (SIWC will add "siwc" in Faz 2)
    provider: str  # PROVIDERS key
    base_url: str
    api_key: str
    key_last4: str = ""

    @property
    def label(self) -> str:
        return f"{self.source}:{self.provider}"


# ── Master key handling ─────────────────────────────────────────────────────

_master_key_lock = threading.Lock()
_master_key_cache: bytes | None = None


def _key_file_path() -> str:
    from config import config

    data_dir = getattr(config, "DATA_DIR", None) or os.path.join(os.getcwd(), "data")
    return os.path.join(data_dir, "credential_master.key")


def _load_master_key() -> bytes:
    """32-byte AES key: CREDENTIAL_MASTER_KEY env, else a generated key file.

    The file is only ever CREATED when it does not exist. An unreadable or
    corrupt key file must NEVER be regenerated in place — that would silently
    destroy the decryptability of every stored user key; we raise instead and
    BYOK degrades to the server key until an operator intervenes.
    """
    global _master_key_cache
    if _master_key_cache is not None:
        return _master_key_cache
    with _master_key_lock:
        if _master_key_cache is not None:
            return _master_key_cache
        env_val = os.getenv("CREDENTIAL_MASTER_KEY", "").strip()
        if env_val:
            import hashlib

            _master_key_cache = hashlib.sha256(env_val.encode("utf-8")).digest()
            return _master_key_cache
        path = _key_file_path()
        try:
            with open(path, "rb") as fh:
                _master_key_cache = fh.read()
                if len(_master_key_cache) >= 32:
                    return _master_key_cache[:32]
            raise RuntimeError(
                f"Credential master key file is corrupt (<32 bytes): {path} — "
                "stored user keys cannot be decrypted safely. Restore the file "
                "from backup or delete it knowingly (users must re-enter keys)."
            )
        except FileNotFoundError:
            pass
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _master_key_cache = secrets.token_bytes(32)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, _master_key_cache)
        finally:
            os.close(fd)
        logger.warning(
            "CREDENTIAL_MASTER_KEY not set — generated a new master key file at %s. "
            "Set the env var in production so key files are reproducible across deploys.",
            path,
        )
        return _master_key_cache


def _reset_master_key_cache() -> None:
    """Test helper: drop the cached key so a new env var takes effect."""
    global _master_key_cache
    with _master_key_lock:
        _master_key_cache = None


# ── AES-256-GCM secret box ───────────────────────────────────────────────────


def encrypt_secret(plaintext: str) -> str:
    """Encrypt to base64(nonce | ciphertext+tag). Raises on failure."""
    key = _load_master_key()
    nonce = secrets.token_bytes(12)
    ct = AESGCM(key).encrypt(nonce, plaintext.encode("utf-8"), b"sightline-credential")
    return base64.b64encode(nonce + ct).decode("ascii")


def decrypt_secret(token: str) -> str:
    """Decrypt an encrypt_secret() token. Raises on tamper / wrong master key."""
    key = _load_master_key()
    raw = base64.b64decode(token.encode("ascii"))
    return AESGCM(key).decrypt(raw[:12], raw[12:], b"sightline-credential").decode("utf-8")


# ── SQLite storage ───────────────────────────────────────────────────────────


def _conn() -> sqlite3.Connection:
    from blueprints.helpers import chats_db

    return chats_db()


def get_user_credential_row(uid: str) -> sqlite3.Row | None:
    """Stored credential row (ciphertext only — never decrypted here)."""
    try:
        conn = _conn()
        try:
            return conn.execute(
                "SELECT * FROM user_llm_credentials WHERE uid = ? AND status = 'active'",
                (uid,),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("credential row lookup failed for uid: %s", exc)
        return None


def set_user_credential(uid: str, provider: str, api_key: str) -> dict:
    """Validate + upsert the user's key. Returns public metadata (no key)."""
    if provider not in PROVIDERS:
        raise ValueError(f"unsupported provider: {provider}")
    ok, err = validate_key(provider, api_key)
    if not ok:
        raise KeyError(err or "validation_failed")
    now = time.time()
    conn = _conn()
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO user_llm_credentials
                    (uid, provider, key_ciphertext, key_last4, status, created_at, last_validated_at)
                VALUES (?, ?, ?, ?, 'active', ?, ?)
                ON CONFLICT(uid) DO UPDATE SET
                    provider = excluded.provider,
                    key_ciphertext = excluded.key_ciphertext,
                    key_last4 = excluded.key_last4,
                    status = 'active',
                    last_validated_at = excluded.last_validated_at
                """,
                (uid, provider, encrypt_secret(api_key), api_key[-4:], now, now),
            )
    finally:
        conn.close()
    return {"provider": provider, "key_last4": api_key[-4:]}


def delete_user_credential(uid: str) -> bool:
    """Remove the stored credential. Returns True if a row was deleted."""
    conn = _conn()
    try:
        with conn:
            cur = conn.execute("DELETE FROM user_llm_credentials WHERE uid = ?", (uid,))
            return cur.rowcount > 0
    finally:
        conn.close()


def touch_validated(uid: str) -> None:
    conn = _conn()
    try:
        with conn:
            conn.execute(
                "UPDATE user_llm_credentials SET last_validated_at = ? WHERE uid = ?",
                (time.time(), uid),
            )
    finally:
        conn.close()


# ── Validation ───────────────────────────────────────────────────────────────


def validate_key(provider: str, api_key: str, timeout: int = 10) -> tuple[bool, str]:
    """Cheap authenticated GET against the provider. Returns (ok, error_code).

    Uses the authed ``validate_url`` (key-info endpoint on OpenRouter,
    /models elsewhere — all Bearer-authenticated there) so fake keys fail
    instead of passing on public catalog endpoints.
    """
    spec = PROVIDERS.get(provider)
    if not spec:
        return False, "unsupported_provider"
    url = spec.get("validate_url") or spec["models_url"]
    try:
        resp = requests.get(
            url,
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=timeout,
        )
    except requests.RequestException:
        return False, "network_error"
    if resp.status_code in (200, 204):
        return True, ""
    if resp.status_code in (401, 403):
        return False, "invalid_key"
    if resp.status_code == 400 and provider == "google":
        # Gemini answers invalid/malformed API keys with 400, not 401.
        return False, "invalid_key"
    if resp.status_code == 429:
        return False, "rate_limited"
    return False, f"http_{resp.status_code}"


# ── Resolution ───────────────────────────────────────────────────────────────


def resolve_credential(uid: str) -> CredentialContext | None:
    """Active BYOK credential for a user, or None (fall back to server key).

    Failures are logged WITHOUT any key material and degrade to the server
    credential so chat never breaks because of BYOK.
    """
    if not uid or uid.startswith("guest-"):
        return None
    row = get_user_credential_row(uid)
    if row is None:
        return None
    spec = PROVIDERS.get(row["provider"])
    if spec is None:
        logger.warning("stored credential has unknown provider '%s'; ignoring", row["provider"])
        return None
    try:
        api_key = decrypt_secret(row["key_ciphertext"])
    except Exception:
        logger.warning(
            "credential decryption failed for uid=%s (master key changed?) — user should re-enter their key",
            uid,
        )
        return None
    return CredentialContext(
        source="byok",
        provider=row["provider"],
        base_url=spec["base_url"],
        api_key=api_key,
        key_last4=row["key_last4"],
    )


# ── Model catalog helpers ─────────────────────────────────────────────────────


def model_allowed_for_provider(model_id: str, provider: str) -> bool:
    """Whether a catalog id (OpenRouter-style) is servable by this provider."""
    spec = PROVIDERS.get(provider)
    if spec is None:
        return False
    # ":free" variants exist only on OpenRouter (zero-cost tier); a direct
    # Google/OpenAI key cannot serve them.
    if ":free" in model_id and provider != "openrouter":
        return False
    prefix = spec.get("model_prefix")
    if prefix is None:
        return True  # OpenRouter serves the whole catalog
    return str(model_id).startswith(prefix)


def default_model_for(provider: str) -> str:
    """Sensible catalog fallback when a requested model isn't on the provider."""
    if provider == "openai":
        return "gpt-4o-mini"  # CUSTOM_MODELS entry (openai/gpt-4o-mini)
    return "flash"  # guest/flash models are Gemini ids (openrouter + google)


def secondary_credential(credential: CredentialContext | None) -> CredentialContext | None:
    """Credential for cheap memory-pipeline calls, or None to use the server key.

    The small model is a Gemini flash-lite id, so only providers that can
    serve it (OpenRouter, Google) run secondary calls on the user's key.
    """
    if credential is None:
        return None
    if credential.provider in _SECONDARY_OK_PROVIDERS:
        return credential
    return None
