"""Tests for non-premium SITREP gating and free-tier daily quota UX."""

import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import Flask

try:
    import pypdf  # noqa: F401
except ImportError:
    sys.modules.setdefault("pypdf", SimpleNamespace(PdfReader=object))

import auth

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def client():
    from blueprints.agent_bp import agent_bp
    from blueprints.main_bp import main_bp
    from blueprints.sitrep import sitrep_bp

    app = Flask(
        __name__,
        template_folder=str(REPO_ROOT / "templates"),
        static_folder=str(REPO_ROOT / "static"),
    )
    app.config["TESTING"] = True
    app.register_blueprint(main_bp)
    app.register_blueprint(sitrep_bp)
    app.register_blueprint(agent_bp)
    with app.test_client() as c:
        yield c


class TestSitrepGenerationGate:
    """Non-premium users are cleanly gated from generating SITREPs with a warm CTA."""

    def test_free_user_gets_403_with_warm_email_message(self, client):
        fake_token = {"uid": "free-user-sitrep", "role": "free"}
        with (
            patch.object(auth, "_dev_mode", return_value=False),
            patch.object(auth, "_api_key", return_value=""),
            patch.object(auth, "verify_firebase_token", return_value=fake_token),
            patch.object(auth, "_resolve_role", return_value="free"),
        ):
            resp = client.post(
                "/api/sitrep/run",
                json={"country": "Sudan", "event": "Flooding"},
                headers={"Authorization": "Bearer fake-token"},
            )
        assert resp.status_code == 403
        body = resp.get_json()
        assert body["code"] == "premium_required"
        assert body["contact_email"] == "support@sightlinehumanitarian.com"
        assert "support@sightlinehumanitarian.com" in body["error"]
        assert "SITREP generation" in body["error"]

    def test_anonymous_user_gets_401_on_sitrep_run(self, client):
        with (
            patch.object(auth, "_dev_mode", return_value=False),
            patch.object(auth, "_api_key", return_value=""),
        ):
            resp = client.post("/api/sitrep/run", json={"country": "Sudan"})
        assert resp.status_code == 401

    def test_premium_user_passes_role_gate_on_sitrep_run(self, client):
        fake_token = {"uid": "premium-user-sitrep", "role": "premium"}
        with (
            patch.object(auth, "_dev_mode", return_value=False),
            patch.object(auth, "_api_key", return_value=""),
            patch.object(auth, "verify_firebase_token", return_value=fake_token),
            patch.object(auth, "_resolve_role", return_value="premium"),
        ):
            # Missing country returns 400 (proving the premium gate passed without spawning a job)
            resp = client.post(
                "/api/sitrep/run",
                json={"country": ""},
                headers={"Authorization": "Bearer fake-token"},
            )
        assert resp.status_code == 400

    def test_admin_user_passes_role_gate_on_sitrep_run(self, client):
        fake_token = {"uid": "admin-user-sitrep", "role": "admin"}
        with (
            patch.object(auth, "_dev_mode", return_value=False),
            patch.object(auth, "_api_key", return_value=""),
            patch.object(auth, "verify_firebase_token", return_value=fake_token),
            patch.object(auth, "_resolve_role", return_value="admin"),
        ):
            resp = client.post(
                "/api/sitrep/run",
                json={"country": ""},
                headers={"Authorization": "Bearer fake-token"},
            )
        assert resp.status_code == 400

    def test_free_user_can_still_read_published_sitreps(self, client):
        fake_token = {"uid": "free-reader", "role": "free"}
        with (
            patch.object(auth, "_dev_mode", return_value=False),
            patch.object(auth, "_api_key", return_value=""),
            patch.object(auth, "verify_firebase_token", return_value=fake_token),
            patch.object(auth, "_resolve_role", return_value="free"),
        ):
            resp = client.get(
                "/api/sitrep/reports",
                headers={"Authorization": "Bearer fake-token"},
            )
        assert resp.status_code == 200
        assert isinstance(resp.get_json(), list)


class TestFreeDailyQuotaMessage:
    """Free-tier daily quota 429 response returns warm email-to-upgrade copy."""

    def test_free_user_daily_limit_429_has_warm_email_copy(self, client, tmp_path, monkeypatch):
        from blueprints import agent_bp, helpers

        db_path = tmp_path / "chats_quota_ux.db"
        monkeypatch.setattr(helpers, "CHATS_DB_PATH", db_path)
        helpers.init_chats_db()

        conn = helpers.chats_db()
        with conn:
            conn.execute(
                "INSERT INTO rate_limits (uid, date, count) VALUES (?, ?, ?)",
                ("free-quota-user", date.today().isoformat(), 9999),
            )
        conn.close()

        fake_token = {"uid": "free-quota-user", "role": "free"}
        monkeypatch.setattr(agent_bp, "resolve_credential", lambda uid: None)
        with (
            patch.object(auth, "_dev_mode", return_value=False),
            patch.object(auth, "_api_key", return_value=""),
            patch.object(auth, "verify_firebase_token", return_value=fake_token),
            patch.object(auth, "_resolve_role", return_value="free"),
        ):
            resp = client.post(
                "/api/agent/chat",
                json={"message": "hello", "model": "flash"},
                headers={"Authorization": "Bearer fake-token"},
            )

        assert resp.status_code == 429
        body = resp.get_json()
        assert body["code"] == "daily_limit_reached"
        assert body["remaining"] == 0
        assert body["contact_email"] == "support@sightlinehumanitarian.com"
        assert "support@sightlinehumanitarian.com" in body["error"]
        assert "free limit" in body["error"].lower()
        assert "feedback" in body["error"].lower()
        assert isinstance(body["limit"], int)
        assert isinstance(body["used"], int)


class TestFrontendAccessUxMarkup:
    """Verify SITREP gate CTA and chat 429 mailto markup in templates & JS."""

    def test_app_template_has_sitrep_premium_notice_and_hidden_form(self, client):
        resp = client.get("/app")
        assert resp.status_code == 200
        html = resp.get_data(as_text=True)
        assert 'id="sitrep-form-bar" style="display:none"' in html
        assert 'id="sitrep-premium-notice"' in html
        assert "mailto:support@sightlinehumanitarian.com?subject=Sightline%20SITREP%20%26%20Premium%20Access" in html
        assert "SITREP generation is available for premium" in html

    def test_chat_core_429_handler_uses_safe_mailto_and_escaping(self):
        js = (REPO_ROOT / "static" / "chat" / "chat-core.js").read_text(encoding="utf-8")
        assert "mailto:${contactEmail}?subject=Sightline%20Premium%20Access%20%26%20Feedback" in js
        assert "esc(mailtoHref)" in js
        assert "esc(contactEmail)" in js
        assert "request free premium access and share your feedback" in js
