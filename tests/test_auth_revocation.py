"""
Tests for Firebase token revocation enforcement, non-blocking clock skew handling,
DB role fallback warning logging, and consolidated _authenticate flow.
"""

import logging
import time
from unittest.mock import patch

import pytest
from firebase_admin import auth as firebase_auth
from flask import Flask, g, jsonify

import auth


@pytest.fixture
def auth_app():
    app = Flask(__name__)

    @app.route("/admin")
    @auth.require_admin
    def admin_route():
        return jsonify({"uid": g.current_user["uid"], "role": g.current_user["role"]}), 200

    @app.route("/role-admin")
    @auth.require_role("admin")
    def role_admin_route():
        return jsonify({"uid": g.current_user["uid"], "role": g.current_user["role"]}), 200

    @app.route("/role-premium")
    @auth.require_role("premium")
    def role_premium_route():
        return jsonify({"uid": g.current_user["uid"], "role": g.current_user["role"]}), 200

    @app.route("/authed")
    @auth.require_auth
    def authed_route():
        return jsonify({"uid": g.current_user["uid"], "role": g.current_user["role"]}), 200

    @app.route("/optional")
    @auth.optional_auth
    def optional_route():
        user = getattr(g, "current_user", None)
        return jsonify({"uid": user["uid"] if user else None}), 200

    return app


class TestRevokedTokenEnforcement:
    def test_require_admin_rejects_revoked_token_with_401(self, auth_app):
        client = auth_app.test_client()
        with (
            patch.object(auth, "_dev_mode", return_value=False),
            patch.object(auth, "_api_key", return_value=""),
            patch.object(auth, "_firebase_app", return_value=object()),
            patch.object(
                firebase_auth,
                "verify_id_token",
                side_effect=firebase_auth.RevokedIdTokenError("Token revoked"),
            ) as mock_verify,
        ):
            resp = client.get("/admin", headers={"Authorization": "Bearer revoked-tok"})

        assert resp.status_code == 401
        mock_verify.assert_called_once_with("revoked-tok", check_revoked=True, clock_skew_seconds=5)

    def test_require_role_admin_rejects_revoked_token_with_401(self, auth_app):
        client = auth_app.test_client()
        with (
            patch.object(auth, "_dev_mode", return_value=False),
            patch.object(auth, "_api_key", return_value=""),
            patch.object(auth, "_firebase_app", return_value=object()),
            patch.object(
                firebase_auth,
                "verify_id_token",
                side_effect=firebase_auth.RevokedIdTokenError("Token revoked"),
            ) as mock_verify,
        ):
            resp = client.get("/role-admin", headers={"Authorization": "Bearer revoked-tok"})

        assert resp.status_code == 401
        mock_verify.assert_called_once_with("revoked-tok", check_revoked=True, clock_skew_seconds=5)

    def test_non_admin_paths_use_check_revoked_false(self, auth_app):
        client = auth_app.test_client()
        decoded = {"uid": "prem-1", "role": "premium"}
        with (
            patch.object(auth, "_dev_mode", return_value=False),
            patch.object(auth, "_api_key", return_value=""),
            patch.object(auth, "_firebase_app", return_value=object()),
            patch.object(auth, "_resolve_role", return_value="premium"),
            patch.object(firebase_auth, "verify_id_token", return_value=dict(decoded)) as mock_verify,
        ):
            r1 = client.get("/authed", headers={"Authorization": "Bearer tok1"})
            r2 = client.get("/role-premium", headers={"Authorization": "Bearer tok2"})
            r3 = client.get("/optional", headers={"Authorization": "Bearer tok3"})

        assert r1.status_code == 200
        assert r2.status_code == 200
        assert r3.status_code == 200
        assert mock_verify.call_args_list[0].kwargs == {"check_revoked": False, "clock_skew_seconds": 5}
        assert mock_verify.call_args_list[1].kwargs == {"check_revoked": False, "clock_skew_seconds": 5}
        assert mock_verify.call_args_list[2].kwargs == {"check_revoked": False, "clock_skew_seconds": 5}


class TestVerifyFirebaseTokenNoSleep:
    def test_passes_clock_skew_seconds_and_never_sleeps_on_too_early_error(self):
        with (
            patch.object(auth, "_firebase_app", return_value=object()),
            patch.object(
                firebase_auth,
                "verify_id_token",
                side_effect=firebase_auth.InvalidIdTokenError("Token used too early"),
            ) as mock_verify,
            patch.object(time, "sleep") as mock_sleep,
        ):
            with pytest.raises(ValueError, match="Invalid or expired Firebase token"):
                auth.verify_firebase_token("skewed-token")

        mock_verify.assert_called_once_with("skewed-token", check_revoked=False, clock_skew_seconds=5)
        mock_sleep.assert_not_called()

    def test_no_sleep_on_valid_token(self):
        with (
            patch.object(auth, "_firebase_app", return_value=object()),
            patch.object(firebase_auth, "verify_id_token", return_value={"uid": "u1"}) as mock_verify,
            patch.object(time, "sleep") as mock_sleep,
        ):
            result = auth.verify_firebase_token("good-token", check_revoked=True)

        assert result == {"uid": "u1"}
        mock_verify.assert_called_once_with("good-token", check_revoked=True, clock_skew_seconds=5)
        mock_sleep.assert_not_called()

    def test_type_error_fallback_for_stub_without_clock_skew_seconds(self):
        calls = []

        def stub_verify(token, check_revoked=False):
            calls.append((token, check_revoked))
            return {"uid": "stub-user"}

        with (
            patch.object(auth, "_firebase_app", return_value=object()),
            patch.object(firebase_auth, "verify_id_token", side_effect=stub_verify),
        ):
            result = auth.verify_firebase_token("stub-token", check_revoked=True)

        assert result == {"uid": "stub-user"}
        assert calls == [("stub-token", True)]


class TestDbRoleFallbackWarning:
    def test_db_lookup_exception_logs_warning_and_falls_back_to_claim(self, caplog):
        with (
            patch.object(auth, "_admins", return_value=set()),
            patch("blueprints.helpers.get_user_role_or_none", side_effect=RuntimeError("sqlite locked")),
            caplog.at_level(logging.WARNING, logger="auth"),
        ):
            role = auth._resolve_role({"uid": "user-42", "role": "premium"})

        assert role == "premium"
        assert any(
            record.levelno == logging.WARNING and "user-42" in record.message and "sqlite locked" in record.message
            for record in caplog.records
        )
