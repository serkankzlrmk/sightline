"""
Tests for the BYOK credential layer (BYOK roadmap Faz 1):

- agent/credentials.py  — AES-256-GCM secret box, storage, validation, catalog
- blueprints/credentials_bp.py — /api/credentials endpoints
- /api/agent/chat pre-flight — premium bypass + daily-quota bypass for BYOK

Security invariants under test: the plaintext key never appears in a log
record, an API response, or an unencrypted database column.
"""

import os
from datetime import date
from unittest.mock import patch

import pytest
from cryptography.exceptions import InvalidTag

import auth
from agent import credentials as creds

# ── Fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture()
def byok_env(tmp_path, monkeypatch):
    """Isolated chats DB + a fixed CREDENTIAL_MASTER_KEY for every test."""
    import blueprints.helpers as helpers
    import config

    chats = tmp_path / "chats.db"
    monkeypatch.setattr(config, "CHATS_DB_PATH", chats, raising=False)
    monkeypatch.setattr(helpers, "CHATS_DB_PATH", chats, raising=False)
    monkeypatch.setattr(helpers, "_chats_schema_ready", False, raising=False)
    monkeypatch.setenv("CREDENTIAL_MASTER_KEY", "unit-test-master-key")
    creds._reset_master_key_cache()
    yield
    creds._reset_master_key_cache()


@pytest.fixture()
def client():
    import server

    server.app.config["TESTING"] = True
    return server.app.test_client()


class _FakeResp:
    def __init__(self, status):
        self.status_code = status


# ── Secret box ───────────────────────────────────────────────────────────────


def test_encrypt_decrypt_roundtrip(byok_env):
    token = creds.encrypt_secret("sk-or-v1-supersecret")
    assert token != "sk-or-v1-supersecret"
    assert creds.decrypt_secret(token) == "sk-or-v1-supersecret"


def test_decrypt_fails_with_wrong_master_key(byok_env, monkeypatch):
    token = creds.encrypt_secret("sk-or-v1-supersecret")
    monkeypatch.setenv("CREDENTIAL_MASTER_KEY", "a-different-master-key")
    creds._reset_master_key_cache()
    with pytest.raises(InvalidTag):
        creds.decrypt_secret(token)


def test_master_key_file_fallback(tmp_path, monkeypatch):
    """Without CREDENTIAL_MASTER_KEY a 0600 key file is auto-generated."""
    monkeypatch.delenv("CREDENTIAL_MASTER_KEY", raising=False)
    monkeypatch.setattr(creds, "_key_file_path", lambda: str(tmp_path / "mk.key"))
    creds._reset_master_key_cache()
    try:
        token = creds.encrypt_secret("secret")
        assert creds.decrypt_secret(token) == "secret"
        key_file = tmp_path / "mk.key"
        assert key_file.exists()
        assert (os.stat(key_file).st_mode & 0o777) == 0o600
    finally:
        creds._reset_master_key_cache()


# ── Provider registry / model catalog helpers ────────────────────────────────


def test_model_allowed_for_provider():
    # OpenRouter serves the whole OpenRouter-style catalog
    assert creds.model_allowed_for_provider("google/gemini-3.8-flash", "openrouter")
    assert creds.model_allowed_for_provider("openai/gpt-4o", "openrouter")
    assert creds.model_allowed_for_provider("google/gemma-4-31b-it:free", "openrouter")
    # ":free" variants are OpenRouter-only — never offered to direct keys
    assert not creds.model_allowed_for_provider("google/gemma-4-31b-it:free", "google")
    assert not creds.model_allowed_for_provider("google/gemma-4-31b-it:free", "openai")
    # Direct OpenAI: only openai/* ids
    assert creds.model_allowed_for_provider("openai/gpt-4o", "openai")
    assert not creds.model_allowed_for_provider("google/gemini-3.8-flash", "openai")
    # Direct Google: only google/* ids
    assert creds.model_allowed_for_provider("google/gemini-3.8-flash", "google")
    assert not creds.model_allowed_for_provider("openai/gpt-4o", "google")
    assert not creds.model_allowed_for_provider("anything", "nope")


def test_default_and_secondary_helpers():
    assert creds.default_model_for("openai") == "gpt-4o-mini"
    assert creds.default_model_for("openrouter") == "flash"
    assert creds.default_model_for("google") == "flash"
    ctx = creds.CredentialContext("byok", "openrouter", "https://x", "sk")
    assert creds.secondary_credential(ctx) is ctx
    openai_ctx = creds.CredentialContext("byok", "openai", "https://x", "sk")
    assert creds.secondary_credential(openai_ctx) is None
    assert creds.secondary_credential(None) is None


def test_validate_key_status_mapping(byok_env, monkeypatch):
    calls = {}

    def fake_get(url, headers=None, timeout=None):
        calls["url"] = url
        calls["auth"] = headers.get("Authorization", "")
        return _FakeResp(200)

    monkeypatch.setattr(creds.requests, "get", fake_get)
    ok, err = creds.validate_key("openrouter", "sk-or-abc")
    assert ok and err == ""
    assert "sk-or-abc" in calls["auth"]  # sent to the provider only
    # OpenRouter /models is public — validation must hit the authed key endpoint
    assert calls["url"].endswith("/api/v1/key")

    monkeypatch.setattr(creds.requests, "get", lambda *a, **k: _FakeResp(401))
    assert creds.validate_key("openrouter", "k") == (False, "invalid_key")

    monkeypatch.setattr(creds.requests, "get", lambda *a, **k: _FakeResp(429))
    assert creds.validate_key("openai", "k") == (False, "rate_limited")

    # Gemini answers bad keys with 400 (not 401) — map it to invalid_key
    monkeypatch.setattr(creds.requests, "get", lambda *a, **k: _FakeResp(400))
    assert creds.validate_key("google", "k") == (False, "invalid_key")
    assert creds.validate_key("openai", "k") == (False, "http_400")

    def _boom(*a, **k):
        raise creds.requests.ConnectionError()

    monkeypatch.setattr(creds.requests, "get", _boom)
    assert creds.validate_key("google", "k") == (False, "network_error")
    assert creds.validate_key("unknown", "k") == (False, "unsupported_provider")


# ── Storage + resolution ──────────────────────────────────────────────────────


@pytest.fixture()
def stored_key(byok_env, monkeypatch):
    monkeypatch.setattr(creds, "validate_key", lambda p, k, timeout=10: (True, ""))
    info = creds.set_user_credential("user-1", "openrouter", "sk-or-v1-abcdef1234")
    assert info == {"provider": "openrouter", "key_last4": "1234"}
    return info


def test_stored_key_is_encrypted_in_db(byok_env, stored_key):
    from blueprints.helpers import chats_db

    conn = chats_db()
    row = conn.execute("SELECT key_ciphertext, key_last4 FROM user_llm_credentials WHERE uid = 'user-1'").fetchone()
    conn.close()
    assert row is not None
    # Ciphertext column must not contain the plaintext key
    assert "sk-or-v1-abcdef1234" not in row["key_ciphertext"]
    assert row["key_last4"] == "1234"


def test_resolve_credential(byok_env, stored_key):
    ctx = creds.resolve_credential("user-1")
    assert ctx is not None
    assert ctx.source == "byok"
    assert ctx.provider == "openrouter"
    assert ctx.api_key == "sk-or-v1-abcdef1234"
    assert ctx.label == "byok:openrouter"


def test_resolve_credential_none_cases(byok_env, stored_key):
    assert creds.resolve_credential("user-2") is None
    assert creds.resolve_credential("") is None
    assert creds.resolve_credential("guest-abc123") is None  # guests never BYOK


def test_delete_user_credential(byok_env, stored_key):
    assert creds.delete_user_credential("user-1") is True
    assert creds.resolve_credential("user-1") is None
    assert creds.delete_user_credential("user-1") is False


def test_set_credential_rejects_invalid_key(byok_env, monkeypatch):
    monkeypatch.setattr(creds, "validate_key", lambda p, k, timeout=10: (False, "invalid_key"))
    with pytest.raises(KeyError):
        creds.set_user_credential("user-1", "openrouter", "sk-bad")
    assert creds.resolve_credential("user-1") is None


def test_plaintext_key_never_logged(byok_env, stored_key, caplog):
    """Security invariant: no log record may contain the plaintext key."""
    import logging

    KEY = "sk-or-v1-abcdef1234"
    with caplog.at_level(logging.DEBUG):
        creds.set_user_credential("user-9", "openrouter", KEY)
        creds.resolve_credential("user-9")
        creds.delete_user_credential("user-9")
    for record in caplog.records:
        assert KEY not in record.getMessage(), "plaintext key leaked into logs"
        assert KEY not in str(getattr(record, "args", ""))


# ── /api/credentials endpoints ────────────────────────────────────────────────


def test_get_credentials_empty(byok_env, client):
    resp = client.get("/api/credentials")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["credential"] is None
    assert "openrouter" in data["providers"]


def test_post_get_delete_credential(byok_env, client, monkeypatch):
    monkeypatch.setattr(creds, "validate_key", lambda p, k, timeout=10: (True, ""))
    resp = client.post(
        "/api/credentials",
        json={"provider": "openrouter", "api_key": "sk-or-v1-posted-9999"},
    )
    assert resp.status_code == 201
    assert "sk-or-v1-posted-9999" not in resp.get_data(as_text=True)  # never echoed

    resp = client.get("/api/credentials")
    cred = resp.get_json()["credential"]
    assert cred["provider"] == "openrouter"
    assert cred["key_last4"] == "9999"

    resp = client.delete("/api/credentials")
    assert resp.get_json()["deleted"] is True
    assert client.get("/api/credentials").get_json()["credential"] is None


def test_post_credential_invalid_key(byok_env, client, monkeypatch):
    monkeypatch.setattr(creds, "validate_key", lambda p, k, timeout=10: (False, "invalid_key"))
    resp = client.post("/api/credentials", json={"provider": "openai", "api_key": "sk-bad"})
    assert resp.status_code == 401
    assert resp.get_json()["code"] == "invalid_key"


def test_post_credential_unsupported_provider(byok_env, client, monkeypatch):
    monkeypatch.setattr(creds, "validate_key", lambda p, k, timeout=10: (True, ""))
    resp = client.post("/api/credentials", json={"provider": "anthropic", "api_key": "x"})
    assert resp.status_code == 400


def test_credentials_require_auth(byok_env, client):
    with patch.object(auth, "_dev_mode", return_value=False), patch.object(auth, "_api_key", return_value=""):
        assert client.get("/api/credentials").status_code == 401
        assert client.post("/api/credentials", json={}).status_code == 401


def test_models_endpoint_reports_credential(byok_env, client, monkeypatch):
    monkeypatch.setattr(creds, "validate_key", lambda p, k, timeout=10: (True, ""))
    client.post("/api/credentials", json={"provider": "openai", "api_key": "sk-openai-4321"})
    resp = client.get("/api/agent/api/chat/models")
    assert resp.status_code == 200
    data = resp.get_json()
    # Direct OpenAI key: only openai/* catalog entries are offered
    assert data["credential"]["provider"] == "openai"
    assert data["credential"]["key_last4"] == "4321"
    assert all(k.startswith("gpt") or k == "select" for k in data["custom"])
    assert all(v["allowed"] for v in data["custom"].values())  # premium unlocked


# ── /api/agent/chat pre-flight (BYOK premium + quota bypass) ─────────────────


def _ctx(provider="openrouter"):
    return creds.CredentialContext(
        source="byok",
        provider=provider,
        base_url=creds.PROVIDERS[provider]["base_url"],
        api_key="sk-or-v1-test",
    )


@pytest.fixture()
def chat_env(byok_env, monkeypatch):
    """Free-role user + exhausted daily quota + a no-op agent backend."""
    import blueprints.agent_bp as agent_bp

    monkeypatch.setattr(agent_bp, "current_uid", lambda: "chat-user-1")
    monkeypatch.setattr(agent_bp, "current_role", lambda: "free")

    # Exhaust the free daily quota for this user
    from blueprints import helpers

    conn = helpers.chats_db()
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO rate_limits (uid, date, count) VALUES (?, ?, ?)",
            ("chat-user-1", date.today().isoformat(), 9999),
        )
    conn.close()

    # Stop the SSE generator at the model-build step (unit scope: pre-flight only)
    import agent.model as model_mod
    import agent.relief_agent as relief_mod

    def _boom(*a, **k):
        raise RuntimeError("stop-before-llm")

    monkeypatch.setattr(model_mod, "build_chat_model", _boom)
    monkeypatch.setattr(relief_mod, "build_agent", _boom)
    return agent_bp


def test_chat_premium_blocked_without_credential(chat_env, client):
    resp = client.post("/api/agent/chat", json={"message": "hi", "model": "gpt-4o"})
    assert resp.status_code == 403
    assert resp.get_json()["premium_required"] is True


def test_chat_premium_and_quota_bypassed_with_credential(chat_env, client, monkeypatch):
    agent_bp = chat_env
    monkeypatch.setattr(agent_bp, "resolve_credential", lambda uid: _ctx())

    # Premium model + exhausted daily quota — BYOK must sail past both gates.
    resp = client.post("/api/agent/chat", json={"message": "hi", "model": "gpt-4o"})
    assert resp.status_code == 200  # SSE stream started (builder raises inside)
    assert b"premium_required" not in resp.data

    # The daily quota counter must NOT have been incremented for BYOK.
    from blueprints import helpers

    conn = helpers.chats_db()
    row = conn.execute("SELECT count FROM rate_limits WHERE uid = 'chat-user-1'").fetchone()
    conn.close()
    assert row["count"] == 9999


def test_chat_quota_enforced_without_credential(chat_env, client, monkeypatch):
    agent_bp = chat_env
    monkeypatch.setattr(agent_bp, "resolve_credential", lambda uid: None)
    resp = client.post("/api/agent/chat", json={"message": "hi", "model": "flash"})
    assert resp.status_code == 429
    body = resp.get_json()
    assert body["code"] == "daily_limit_reached"
    assert body["remaining"] == 0
    assert "support@sightlinehumanitarian.com" in body["error"]
    assert "free limit" in body["error"].lower()


def test_chat_byok_model_fallback(chat_env, client, monkeypatch):
    """A Google-model request on a direct OpenAI key falls back to gpt-4o-mini."""
    agent_bp = chat_env
    monkeypatch.setattr(agent_bp, "resolve_credential", lambda uid: _ctx("openai"))

    from blueprints import helpers

    conn = helpers.chats_db()
    with conn:
        conn.execute("DELETE FROM rate_limits WHERE uid = 'chat-user-1'")
    conn.close()

    resp = client.post("/api/agent/chat", json={"message": "hi", "model": "flash"})
    assert resp.status_code == 200  # fell back to an OpenAI-servable model


def test_chat_title_uses_byok_credential(byok_env, monkeypatch):
    """Title generation follows the BYOK credential (server cost stays ~0)."""
    import time as _time

    import agent.model as model_mod
    import blueprints.helpers as helpers

    captured = {}

    class _FakeMini:
        def invoke(self, prompt):
            captured["prompt"] = prompt

            class _Resp:
                content = "BYOK Title Test"

            return _Resp()

    def fake_build(model_name=None, *, temperature=None, max_tokens=None, timeout=None, credential=None):
        captured["credential"] = credential
        return _FakeMini()

    monkeypatch.setattr(model_mod, "build_chat_model", fake_build)

    conn = helpers.chats_db()
    with conn:
        conn.execute("INSERT INTO chats (id, uid, title, created) VALUES ('c1', 'chat-title-user', 'New Chat', 0)")
    conn.close()

    ctx = _ctx()  # openrouter credential (serves the small-model catalog)
    helpers.generate_chat_title("c1", "hello", "world", credential=ctx)

    title = "New Chat"
    for _ in range(50):  # background thread — poll briefly
        conn = helpers.chats_db()
        row = conn.execute("SELECT title FROM chats WHERE id = 'c1'").fetchone()
        conn.close()
        title = row["title"]
        if title != "New Chat":
            break
        _time.sleep(0.1)

    assert title == "BYOK Title Test"
    assert captured["credential"] is ctx  # routed through the user's key
