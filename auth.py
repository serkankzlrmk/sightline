"""
auth.py — Single source of truth for authentication and role management.

- Firebase Admin SDK: verifies ID tokens from Authorization: Bearer header.
- Legacy API-key mode: if SERVER_API_KEY is set, X-API-Key header is checked instead.
- Provides @require_auth, @require_admin, @require_role Flask decorators.
- Role hierarchy: admin > premium > free
- Roles stored in Firebase Custom Claims (role claim on the ID token).
- Admin UIDs also checked via ADMIN_UIDS env var (fallback / migration path).
- Helper: current_uid() returns the authenticated user's UID (or '').
- Helper: current_role() returns the authenticated user's role string.
- Helper: set_user_role() / get_user_role() for Firebase Custom Claims management.
"""

import functools
import hmac
import logging
import os
import threading

from flask import g, jsonify, request

_log = logging.getLogger(__name__)

# ── Role hierarchy ────────────────────────────────────────────────────────────
# Higher index = higher privilege.  Used by require_role(minimum=).
ROLE_HIERARCHY = ["free", "premium", "admin"]

_DEV_USER = {
    "uid": "dev-local",
    "email": "dev@localhost",
    "name": "Dev User",
    "admin": True,
    "role": "admin",
}

_API_KEY_USER = {
    "uid": "api-key",
    "role": "admin",
    "admin": True,
}


def _get_app_config():
    from config import config

    return config


_firebase_lock = threading.Lock()


def _firebase_app():
    """Lazy-init Firebase Admin SDK (only when needed). Thread-safe."""
    global _fb_app
    if _fb_app is not None:
        return _fb_app

    with _firebase_lock:
        if _fb_app is not None:
            return _fb_app

        _env_path = os.getenv("FIREBASE_SERVICE_ACCOUNT_PATH", "").strip()
        _sa_paths = [
            _env_path,
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "firebase-service-account.json"),
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "firebase-service-account.json"),
            "/opt/sightline/data/firebase-service-account.json",
            "/app/data/firebase-service-account.json",
        ]
        sa_path = next((p for p in _sa_paths if p and os.path.exists(p)), None)
        if not sa_path:
            return None

        import firebase_admin
        from firebase_admin import credentials

        try:
            _fb_app = firebase_admin.get_app()
        except ValueError:
            cred = credentials.Certificate(sa_path)
            _fb_app = firebase_admin.initialize_app(cred)
        return _fb_app


_fb_app = None


def _admins() -> set:
    """Return set of admin UIDs from env (loaded by config.py's dotenv)."""
    raw = os.getenv("ADMIN_UIDS", "").strip()
    if not raw:
        try:
            from config import config

            raw = getattr(config, "ADMIN_UIDS", "").strip() if config else ""
        except Exception:
            pass
    if not raw:
        return set()
    return {u.strip() for u in raw.split(",") if u.strip()}


def _api_key() -> str:
    """Return SERVER_API_KEY from config."""
    try:
        return _get_app_config().SERVER_API_KEY or ""
    except Exception:
        return os.getenv("SERVER_API_KEY", "")


def _dev_mode() -> bool:
    """Return True if running in dev mode with auth bypass enabled.

    Auth is bypassed when DESKTOP_MODE=true OR DEV_AUTH_BYPASS=true is set
    AND the server is bound to a loopback address (127.0.0.1/localhost).
    This prevents accidental auth bypass on a networked VM.

    When bypassed, all requests get a mock dev user with admin access.
    """
    # DESKTOP_MODE (new) or DEV_AUTH_BYPASS (legacy) — both checked
    bypass = os.getenv("DESKTOP_MODE", "").lower() == "true" or os.getenv("DEV_AUTH_BYPASS", "").lower() == "true"
    if bypass:
        # Only allow dev bypass on loopback — never on 0.0.0.0 or a public IP
        host = os.getenv("SERVER_HOST", "0.0.0.0").strip()
        if host not in ("127.0.0.1", "localhost", "::1"):
            _log.warning(
                "DESKTOP_MODE/DEV_AUTH_BYPASS=true but SERVER_HOST=%s is not loopback — "
                "dev bypass disabled for safety.",
                host,
            )
            return False
        return True
    # Legacy check: SERVER_DEBUG=true AND no Firebase SA file AND no API key
    if os.getenv("SERVER_DEBUG", "").lower() != "true":
        return False
    # Only allow legacy dev bypass on loopback too
    host = os.getenv("SERVER_HOST", "0.0.0.0").strip()
    if host not in ("127.0.0.1", "localhost", "::1"):
        return False
    if _api_key():
        return False
    if _firebase_app() is not None:
        return False
    return True


def _role_rank(role: str) -> int:
    """Return numeric rank for a role string.  Higher = more privileged."""
    try:
        return ROLE_HIERARCHY.index(role)
    except ValueError:
        return 0  # unknown role → treat as free


def _resolve_role(decoded_token: dict) -> str:
    """Determine the effective role for a decoded Firebase token.

    Priority (local users table is the SOURCE OF TRUTH for role):
      1. ADMIN_UIDS env var → admin (explicit emergency/admin allowlist)
      2. Local users table role (set by admin via set_user_role / admin UI)
      3. Firebase Custom Claims 'role' field (fallback for legacy users)
      4. Default → free

    The local users table wins over a stale Firebase claim so a user cannot
    silently escalate via a cached `role=admin`/`premium` claim.
    """
    uid = decoded_token.get("uid", "")

    # 1. Explicit admin allowlist overrides everything (emergency path)
    if uid and uid in _admins():
        return "admin"

    # 2. Local users table is the source of truth (if a row exists)
    try:
        from blueprints.helpers import get_user_role_or_none

        db_role = get_user_role_or_none(uid)
        if db_role is not None:
            return db_role
    except Exception as exc:
        _log.warning(
            "DB role lookup failed for uid=%s (%s); falling back to Firebase custom claims.",
            uid,
            exc,
        )

    # 3. Firebase Custom Claims (legacy fallback)
    custom_claims = decoded_token.get("role", "")
    if custom_claims and custom_claims in ROLE_HIERARCHY:
        return custom_claims

    # 4. Default
    return "free"


def current_role() -> str:
    """Return the authenticated user's role from g.current_user, or 'free'."""
    user = getattr(g, "current_user", None)
    if user and isinstance(user, dict):
        return user.get("role", "free")
    return "free"


def set_user_role(uid: str, role: str) -> bool:
    """Set a Firebase Custom Claim 'role' on a user.

    Valid roles: 'free', 'premium', 'admin'.
    Returns True on success, False on failure.
    Requires Firebase Admin SDK (service account).
    """
    if role not in ROLE_HIERARCHY:
        return False
    fb = _firebase_app()
    if not fb:
        return False
    try:
        from firebase_admin import auth as firebase_auth

        firebase_auth.set_custom_user_claims(uid, {"role": role})
        # Keep the local users table (source of truth) in sync
        try:
            from blueprints.helpers import upsert_user

            upsert_user(uid, role=role, force_role=True)
        except Exception:
            pass
        return True
    except Exception as exc:
        import logging

        logging.getLogger(__name__).error("set_user_role failed for uid=%s: %s", uid, exc)
        return False


def get_user_role(uid: str) -> str:
    """Get the role of a Firebase user from Custom Claims.

    Returns the role string, or 'free' if no claims set.
    Requires Firebase Admin SDK (service account).
    """
    fb = _firebase_app()
    if not fb:
        # Fallback to ADMIN_UIDS check
        if uid in _admins():
            return "admin"
        return "free"
    try:
        from firebase_admin import auth as firebase_auth

        user = firebase_auth.get_user(uid)
        claims = user.custom_claims or {}
        return claims.get("role", "free")
    except Exception as exc:
        import logging

        logging.getLogger(__name__).warning("get_user_role failed for uid=%s: %s", uid, exc)
        if uid in _admins():
            return "admin"
        return "free"


def verify_firebase_token(token: str, check_revoked: bool = False) -> dict:
    """Verify a Firebase ID token and return decoded claims.

    Passes ``clock_skew_seconds=5`` to tolerate minor client/server clock drift
    without blocking the request thread. Set ``check_revoked=True`` on
    privileged/admin paths to reject revoked tokens immediately.
    """
    _firebase_app()
    from firebase_admin import auth as firebase_auth

    try:
        try:
            return firebase_auth.verify_id_token(
                token,
                check_revoked=check_revoked,
                clock_skew_seconds=5,
            )
        except TypeError:
            # Safe fallback if a unit-test stub doesn't accept clock_skew_seconds.
            return firebase_auth.verify_id_token(token, check_revoked=check_revoked)
    except firebase_auth.RevokedIdTokenError as exc:
        _log.warning("Firebase token revoked: %s", exc)
        raise ValueError("Firebase token has been revoked.") from exc
    except firebase_auth.InvalidIdTokenError as exc:
        _log.warning("Firebase token invalid: %s", exc)
        raise ValueError("Invalid or expired Firebase token.") from exc
    except Exception as exc:
        _log.warning("Firebase token verification failed: %s", exc)
        raise ValueError("Invalid or expired Firebase token.") from exc


def current_uid() -> str:
    """Return the authenticated user's UID from g.current_user, or ''."""
    user = getattr(g, "current_user", None)
    if user:
        return str(user.get("uid", ""))
    return ""


def _authenticate(
    *,
    optional: bool = False,
    check_revoked: bool = False,
    context: str = "auth",
):
    """Authenticate the current Flask request and populate ``g.current_user``.

    Consolidates dev-mode bypass, legacy X-API-Key verification, Bearer token
    extraction, Firebase ID token verification, and role resolution.

    Returns ``None`` on success (or anonymous pass-through when ``optional=True``),
    or a ``(Response, status_code)`` tuple when authentication fails.
    """
    # 1. Dev mode bypass (loopback-only)
    if _dev_mode():
        g.current_user = dict(_DEV_USER)
        return None

    # 2. Legacy API-key mode
    api_key = _api_key()
    if api_key:
        provided = request.headers.get("X-API-Key", "")
        if provided and hmac.compare_digest(provided, api_key):
            g.current_user = dict(_API_KEY_USER)
            return None
        if not optional:
            return jsonify({"error": "Invalid API key"}), 403
        # No/invalid key on optional_auth: degrade to Bearer check / anonymous.

    # 3. Firebase Bearer token
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        if optional:
            g.current_user = None
            return None
        _log.debug("%s: no Bearer header for %s", context, request.path)
        return jsonify({"error": "Missing Authorization: Bearer token"}), 401

    token = auth_header[len("Bearer ") :].strip()
    if not token:
        if optional:
            g.current_user = None
            return None
        _log.debug("%s: empty token for %s", context, request.path)
        return jsonify({"error": "Empty token"}), 401

    try:
        decoded = verify_firebase_token(token, check_revoked=check_revoked)
        decoded["role"] = _resolve_role(decoded)
        g.current_user = decoded
    except ValueError as exc:
        if optional:
            g.current_user = None
            return None
        _log.warning("%s: token verify failed for %s: %s", context, request.path, exc)
        return jsonify({"error": "Authentication failed."}), 401

    return None


def require_auth(f):
    """
    Require authentication via Firebase Bearer token OR legacy API key.

    - If SERVER_API_KEY is set:  require X-API-Key header matching it.
    - Otherwise:                  require Authorization: Bearer <Firebase ID token>.
    - Dev mode:                   if DEV_AUTH_BYPASS=true or SERVER_DEBUG=true + no Firebase/API key, bypass auth.
    Sets g.current_user = decoded Firebase claims with added 'role' field.
    """

    @functools.wraps(f)
    def decorated(*args, **kwargs):
        err = _authenticate(optional=False, check_revoked=False, context="require_auth")
        if err is not None:
            return err
        return f(*args, **kwargs)

    return decorated


def optional_auth(f):
    """
    Optional authentication — authenticates if a valid token is present,
    but proceeds as anonymous (g.current_user = None) if not.

    Used for freemium preview: public endpoints show limited data to anonymous
    users, full data to authenticated users. Route handlers check current_uid()
    to determine which data to return.
    """

    @functools.wraps(f)
    def decorated(*args, **kwargs):
        _authenticate(optional=True, check_revoked=False, context="optional_auth")
        return f(*args, **kwargs)

    return decorated


def require_admin(f):
    """
    Require admin access.

    - If SERVER_API_KEY is set:  X-API-Key must match (any valid key = admin).
    - Otherwise:                  Firebase Bearer token required (with revocation check), role must be 'admin'.
    - Dev mode:                   bypassed as admin.
    Sets g.current_user = decoded Firebase claims with 'role' field.
    """

    @functools.wraps(f)
    def decorated(*args, **kwargs):
        err = _authenticate(optional=False, check_revoked=True, context="require_admin")
        if err is not None:
            return err

        user = g.current_user or {}
        user_role = user.get("role", "free")
        if user_role != "admin":
            _log.warning(
                "require_admin: uid=%s role=%s not admin for %s",
                user.get("uid", ""),
                user_role,
                request.path,
            )
            return jsonify({"error": "Admin access required"}), 403

        return f(*args, **kwargs)

    return decorated


def require_role(minimum: str, *, denied_message: str | None = None):
    """
    Decorator factory: require a minimum role level.

    Usage:
        @require_role("premium")   # premium + admin can access
        @require_role("admin")     # admin only (same as @require_admin)

    Role hierarchy: free < premium < admin. Unknown role names fail CLOSED
    (ValueError at decoration time) instead of silently granting access.
    """
    if minimum not in ROLE_HIERARCHY:
        raise ValueError(f"require_role: unknown role {minimum!r} — valid roles: {ROLE_HIERARCHY}")
    min_rank = _role_rank(minimum)
    enforce_revocation = minimum == "admin"

    def decorator(f):
        @functools.wraps(f)
        def decorated(*args, **kwargs):
            err = _authenticate(
                optional=False,
                check_revoked=enforce_revocation,
                context=f"require_role({minimum})",
            )
            if err is not None:
                return err

            user = g.current_user or {}
            user_role = user.get("role", "free")
            if _role_rank(user_role) < min_rank:
                _log.warning(
                    "require_role(%s): uid=%s role=%s insufficient for %s",
                    minimum,
                    user.get("uid", ""),
                    user_role,
                    request.path,
                )
                payload = {"error": denied_message or f"{minimum.capitalize()} access required"}
                if minimum == "premium":
                    from config import CONTACT_EMAIL

                    payload["code"] = "premium_required"
                    payload["contact_email"] = CONTACT_EMAIL
                return jsonify(payload), 403

            return f(*args, **kwargs)

        return decorated

    return decorator
