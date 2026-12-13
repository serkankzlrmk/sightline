"""
blueprints/agent_bp.py — Flask Blueprint for /api/agent/* routes.

Extracted from server.py lines 1654–1992.
All shared helpers (DB functions, state dicts, etc.) are imported
from blueprints.helpers to avoid circular imports.
"""

import json
import logging
import re
import threading
import traceback
import uuid

from flask import Blueprint, Response, g, jsonify, request

from agent.credentials import (
    default_model_for,
    get_user_credential_row,
    model_allowed_for_provider,
    resolve_credential,
    secondary_credential,
)
from agent.memory import gated_recall, maybe_consolidate, remember_turn
from agent.pricing import compute_cost
from agent.relief_agent import TOOL_GROUP_MAP, TOOL_SERVER_MAP
from agent.tool_resilience import looks_like_tool_error
from auth import current_role, current_uid, optional_auth, require_admin, require_auth
from blueprints.helpers import (
    _AGENT_BUSY_TIMEOUT,
    _chats_db,
    _check_and_increment_rate_limit,
    _db_add_message,
    _db_chat_belongs_to,
    _db_clear_messages,
    _db_create_chat,
    _db_delete_chat,
    _db_get_chats_by_uid,
    _db_get_messages,
    _db_rename_chat,
    _ensure_active_chat,
    _generate_chat_title,
    _load_langchain_messages,
    _log_event,
    _new_chat_id,
    _user_active_chat,
    _user_active_chat_lock,
    _user_agent_busy,
    _user_agent_busy_lock,
    _user_agent_busy_since,
)
from config import (
    CHAT_MAX_CONCURRENT,
    CHAT_MODELS,
    CONTACT_EMAIL,
    CUSTOM_MODELS,
    GUEST_MAX_TOKENS,
    GUEST_MAX_TOOL_CALLS,
    GUEST_MODEL,
    LLM_PROVIDER,
    model_available_for_provider,
)
from observability import (
    answer_signals,
    error_tracking,
    feedback_for_turns,
    record_chat_turn,
    record_feedback,
    turn_owner,
)

logger = logging.getLogger(__name__)

agent_bp = Blueprint("agent", __name__, url_prefix="/api/agent")

# Bounded concurrent chat streams: each SSE holds a gunicorn thread for the whole
# answer, so saturation must be rejected with 503 instead of piling up threads.
# NOTE: keep CHAT_MAX_CONCURRENT <= gunicorn gthread `threads` (deploy/gunicorn.conf.py)
# — slots beyond the thread pool queue invisibly and this guard never fires.
_chat_sem = threading.BoundedSemaphore(max(1, int(CHAT_MAX_CONCURRENT)))

# Semaphore-slot bookkeeping by TURN TOKEN (not uid — same-uid turns may
# overlap after a stuck reset). The stuck-reset path releases leaked slots:
# BoundedSemaphore has no timeout, so a turn whose generate() finally never
# runs (client disconnect mid-stream) would otherwise permanently leak a slot.
_chat_sem_holders: dict = {}  # turn_token -> uid
# uid -> last epoch the turn yielded output (heartbeat). A turn that is still
# streaming is never considered stuck — only a turn SILENT beyond the busy
# timeout is treated as abandoned and its state recovered.
_user_agent_last_yield: dict = {}


def _content_to_text(content) -> str:
    """Normalize provider chunk content (str, block list, or dict) to text.

    Google's native SDK returns AIContent block lists; OpenRouter/Ollama return
    plain strings. Without this normalization streamed Google answers were
    saved/displayed as empty.
    """
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        return str(content.get("text") or "")
    if isinstance(content, list):
        parts = []
        for item in content:
            text = _content_to_text(item)
            if text:
                parts.append(text)
        return "".join(parts)
    return ""


_URL_RE = re.compile(r"https?://[^\s\)\]\}\"'<>]+")


def _extract_urls(text: str) -> set[str]:
    """Normalize URLs found in tool output for citation grounding."""
    urls = set()
    for raw in _URL_RE.findall(text or ""):
        url = raw.rstrip('.,;:!?)]}"')
        urls.add(url.split("#", 1)[0])
    return urls


_NUM_CLAIM_RE = re.compile(
    r"(?<![\w.])(\d{1,3}(?:[.,]\d{3})+|\d+(?:\.\d+)?)\s*"
    r"(%)|(percent)|(million)|(billion)|(thousand)|(people|persons|households|children|women|men|"
    r"litres|liters|metric\s+tons|USD|dollars)",
    re.IGNORECASE,
)


def _normalize_number(token: str) -> str:
    return token.replace(",", "").replace(" ", "")


def _unsupported_numeric_claims(answer: str, evidence: str, limit: int = 5) -> list[str]:
    """Return numeric/unit claims whose value is absent from tool evidence.

    This is deliberately conservative: only percentages and numbers with an
    explicit unit are checked, and citations/URLs are ignored. It flags claims
    for transparency; it does not rewrite the answer.
    """
    text = re.sub(r"https?://\S+", " ", answer or "")
    text = re.sub(r"\[[^\]]*\]", " ", text)  # citation labels / reference ids
    evidence_norm = _normalize_number((evidence or "").lower())
    found = []
    for match in _NUM_CLAIM_RE.finditer(text):
        token = match.group(1)
        if not token:
            continue
        value = _normalize_number(token)
        if token in ("2024", "2025", "2026", "2027"):
            continue
        if value and value not in evidence_norm:
            claim = match.group(0).strip()
            if claim not in found:
                found.append(claim)
        if len(found) >= limit:
            break
    return found


def _sanitize_citation_links(text: str, evidence_urls: set[str]) -> tuple[str, int]:
    """Remove Markdown links whose URL was not present in tool evidence.

    Keeps the visible link label, drops only the unverifiable target. This is a
    grounding guard, not a substitute for numeric claim verification.
    """
    removed = 0

    def _replace(match):
        nonlocal removed
        label, url = match.group(1), match.group(2)
        clean = url.split("#", 1)[0].rstrip('.,;:!?)]}"')
        if clean in evidence_urls:
            return match.group(0)
        removed += 1
        return label

    cleaned = re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", _replace, text or "")
    return cleaned, removed


# ─── Chat list & management ──────────────────────────────────────────────────


@agent_bp.route("/chats")
@require_auth
def api_agent_chats():
    """List all chats for the current user, newest first."""

    uid = current_uid()
    items = _db_get_chats_by_uid(uid)
    with _user_active_chat_lock:
        active = _user_active_chat.get(uid, None)
    return jsonify({"chats": items, "active": active})


@agent_bp.route("/chats/new", methods=["POST"])
@require_auth
def api_agent_chats_new():
    """Create a new chat and make it active."""

    uid = current_uid()
    cid = _new_chat_id()
    _db_create_chat(cid, uid=uid)
    with _user_active_chat_lock:
        _user_active_chat[uid] = cid
    return jsonify({"id": cid})


@agent_bp.route("/chats/new-with-context", methods=["POST"])
@require_auth
def api_agent_chats_new_with_context():
    """Create a new chat pre-loaded with a context message (e.g. SITREP)."""

    uid = current_uid()
    data = request.get_json(silent=True) or {}
    title = (data.get("title") or "New Chat")[:120]
    context_text = (data.get("context") or "").strip()[:10000]  # Cap at 10K chars to prevent oversized LLM prompts
    if not context_text:
        return jsonify({"error": "context required"}), 400
    cid = _new_chat_id()
    _db_create_chat(cid, uid=uid)
    _db_rename_chat(cid, title)
    _db_add_message(cid, "assistant", context_text)
    with _user_active_chat_lock:
        _user_active_chat[uid] = cid
    return jsonify({"id": cid, "active": cid})


@agent_bp.route("/chats/<chat_id>/select", methods=["POST"])
@require_auth
def api_agent_chats_select(chat_id):
    """Switch active chat."""

    uid = current_uid()
    if not _db_chat_belongs_to(chat_id, uid):
        return jsonify({"error": "Chat not found"}), 404
    with _user_active_chat_lock:
        _user_active_chat[uid] = chat_id
    return jsonify({"ok": True, "id": chat_id})


@agent_bp.route("/chats/<chat_id>/messages")
@require_auth
def api_agent_chats_messages(chat_id):
    """Return all messages for a chat (for rendering on switch)."""

    uid = current_uid()
    if not _db_chat_belongs_to(chat_id, uid):
        return jsonify({"error": "Chat not found"}), 404
    msgs = _db_get_messages(chat_id)
    # Attach this user's 👍/👎 (keyed by turn_id) so the UI can show the vote state.
    turn_ids = []
    for m in msgs:
        meta = m.get("meta") if isinstance(m.get("meta"), dict) else {}
        if m.get("role") == "assistant" and meta.get("turn_id"):
            turn_ids.append(meta["turn_id"])
    feedback = feedback_for_turns(uid, turn_ids)
    for m in msgs:
        meta = m.get("meta") if isinstance(m.get("meta"), dict) else {}
        m["feedback"] = feedback.get(meta.get("turn_id")) if meta.get("turn_id") else None
    return jsonify({"messages": msgs})


@agent_bp.route("/feedback", methods=["POST"])
@require_auth
def api_agent_feedback():
    """Record 👍/👎 for one assistant turn (one vote per user+turn, toggles update)."""
    uid = current_uid()
    data = request.get_json(silent=True) or {}
    turn_id = str(data.get("turn_id") or "").strip()[:64]
    try:
        rating = int(data.get("rating"))
    except (TypeError, ValueError):
        return jsonify({"error": "rating must be +1 or -1"}), 400
    if not turn_id or rating not in (1, -1):
        return jsonify({"error": "turn_id and rating (+1/-1) are required"}), 400
    owner = turn_owner(turn_id)
    if not owner or owner.get("uid") != uid:
        return jsonify({"error": "Turn not found"}), 404
    comment = str(data.get("comment") or "")[:500]
    if not record_feedback(rating=rating, uid=uid, turn_id=turn_id, comment=comment):
        return jsonify({"error": "Feedback could not be saved"}), 500
    _log_event(uid, "chat_feedback", {"turn_id": turn_id, "rating": rating})
    return jsonify({"ok": True, "turn_id": turn_id, "rating": rating})


@agent_bp.route("/chats/<chat_id>/rename", methods=["POST"])
@require_auth
def api_agent_chats_rename(chat_id):

    uid = current_uid()
    if not _db_chat_belongs_to(chat_id, uid):
        return jsonify({"error": "Chat not found"}), 404
    data = request.get_json(silent=True) or {}
    title = (data.get("title") or "").strip()[:100]
    if not title:
        return jsonify({"error": "title required"}), 400
    _db_rename_chat(chat_id, title)
    return jsonify({"ok": True})


@agent_bp.route("/chats/<chat_id>", methods=["DELETE"])
@require_auth
def api_agent_chats_delete(chat_id):
    """Delete a chat."""

    uid = current_uid()
    if not _db_chat_belongs_to(chat_id, uid):
        return jsonify({"error": "Chat not found"}), 404
    _db_delete_chat(chat_id)
    with _user_active_chat_lock:
        if _user_active_chat.get(uid) == chat_id:
            _user_active_chat.pop(uid, None)
    _ensure_active_chat(uid)
    with _user_active_chat_lock:
        active = _user_active_chat.get(uid)
    return jsonify({"ok": True, "active": active})


# ─── Agent chat (SSE streaming) ──────────────────────────────────────────────


@agent_bp.route("/guest", methods=["GET"])
@optional_auth
def api_agent_guest_status():
    """Guest preview quota for the current visitor."""
    from blueprints import guest as guest_preview

    if current_uid():
        return jsonify({"guest": False})
    guest_id, is_new = guest_preview.get_guest_id()
    payload = {"guest": True, **guest_preview.status(guest_id)}
    resp = jsonify(payload)
    if is_new:
        guest_preview.set_guest_cookie(resp, guest_id)
    return resp


@agent_bp.route("/guest/claim", methods=["POST"])
@require_auth
def api_agent_guest_claim():
    """Adopt non-empty guest preview chats into the authenticated user's account."""
    from blueprints import guest as guest_preview

    uid = current_uid()
    guest_id, is_new = guest_preview.get_guest_id()
    if is_new:
        return jsonify({"claimed": 0, "active": None})
    result = guest_preview.claim_chats(guest_id, uid)
    if result["active"]:
        with _user_active_chat_lock:
            _user_active_chat[uid] = result["active"]
        _log_event(uid, "guest_chat_claimed", {"count": result["claimed"]})
    resp = jsonify(result)
    guest_preview.clear_guest_cookie(resp)
    return resp


def _byok_stream_error(exc: Exception, credential) -> tuple[str, str]:
    """Map a mid-stream provider exception to (user message, error code).

    Only meaningful for BYOK turns — on the server key these are ops issues,
    not something the user can fix from the AI Key menu. Class-name matching
    (instead of importing openai exception types) keeps this provider-agnostic.
    """
    if credential is None:
        return "", ""
    name = type(exc).__name__
    text = str(exc or "").lower()
    if (
        name in ("AuthenticationError", "PermissionDeniedError")
        or "invalid api key" in text
        or "incorrect api key" in text
    ):
        return (
            "Your connected AI key was rejected by the provider. Reconnect it from the AI Key menu.",
            "ERR-byok-auth",
        )
    if name == "RateLimitError" or "rate limit" in text:
        return (
            "Your provider rate-limited this request. Wait a moment or pick a cheaper model.",
            "ERR-byok-limit",
        )
    if "quota" in text or "credit" in text or "insufficient" in text or "402" in text:
        return (
            "Your provider account is out of credits. Top it up or disconnect your key.",
            "ERR-byok-quota",
        )
    # OpenRouter 404: model endpoints unavailable on this account — usually
    # the account's ZDR data policy excluding them (openrouter.ai/settings/privacy)
    if "404" in text or "notfound" in name.lower():
        if "guardrail" in text or "data policy" in text or "endpoints out of" in text:
            return (
                "This model's endpoints are excluded by your OpenRouter data policy "
                "(ZDR). Change it at openrouter.ai/settings/privacy or pick another model.",
                "ERR-byok-model",
            )
        return (
            "The provider could not find this model on your account.",
            "ERR-byok-model",
        )
    return "", ""


@agent_bp.route("/chat", methods=["POST"])
@optional_auth
def api_agent_chat():
    import time as _time

    uid = current_uid()
    role = current_role()
    request_id = getattr(g, "request_id", "")

    data = request.get_json(silent=True) or {}
    user_message = (data.get("message") or "").strip()
    if not user_message:
        return jsonify({"error": "empty message"}), 400
    attachment = data.get("attachment") or None

    # Guest preview: anonymous visitors get three cheap messages before sign-in.
    from blueprints import guest as guest_preview

    guest_id = None
    guest_meta = None
    if not uid:
        guest_id, guest_is_new = guest_preview.get_guest_id()
        # Quota is consumed AFTER the preflight passes (see the busy-lock
        # section) — burning it on 503/429 paths handed the visitor nothing.
        # Only the ID is established here.
        uid = f"guest-{guest_id[:12]}"
        role = "guest"

    # ── Pre-flight checks (BEFORE setting busy flag) ──────────────────────
    # Do all validation that can return early here so we never leave the
    # busy flag stuck if a later step returns/throws before generate() runs.

    # Agent mode: analyst (default), me_reviewer
    agent_mode = data.get("mode", "analyst")
    if agent_mode not in ("analyst", "me_reviewer"):
        agent_mode = "analyst"

    # ── BYOK credential resolution (BYOK roadmap Faz 1) ──────────────────
    # A stored personal key moves every model call to the user's account;
    # the daily message quota no longer applies (the cost is theirs) while
    # capacity/concurrency guards stay. Any failure degrades to the server key.
    credential = None
    is_guest = role == "guest"
    if not is_guest and uid:
        try:
            credential = resolve_credential(uid)
        except Exception:
            logger.warning("BYOK credential resolution failed for uid=%s; using server key", uid)

    # Model selection for chat. Guests always use the cheap preview model.
    if is_guest:
        model_key = "guest"
        model_config = {
            "name": "Guest preview",
            "model": GUEST_MODEL,
            "desc": "Limited free preview",
            "premium": False,
        }
    else:
        requested_model = data.get("model", "flash")
        if requested_model in CHAT_MODELS:
            model_key = requested_model
            model_config = CHAT_MODELS[model_key]
        elif requested_model in CUSTOM_MODELS:
            model_key = requested_model
            model_config = CUSTOM_MODELS[model_key]
        else:
            model_key = "flash"
            model_config = CHAT_MODELS["flash"]
        # BYOK: the user's provider must be able to serve the requested
        # model; fall back to a provider-appropriate default rather than a
        # silent server-key call the user did not sign up for.
        if credential is not None and not model_allowed_for_provider(model_config["model"], credential.provider):
            fallback_key = default_model_for(credential.provider)
            fallback_cfg = CHAT_MODELS.get(fallback_key) or CUSTOM_MODELS.get(fallback_key)
            if fallback_cfg is not None and model_allowed_for_provider(fallback_cfg["model"], credential.provider):
                logger.info(
                    "BYOK model %s not on provider %s; falling back to %s",
                    model_config["model"],
                    credential.provider,
                    fallback_key,
                )
                model_key = fallback_key
                model_config = fallback_cfg
            else:
                return jsonify(
                    {
                        "error": "This model is not available on your connected AI key.",
                        "code": "ERR-byok-model",
                        "byok_provider": credential.provider,
                    }
                ), 400
    # Premium model check — done before busy lock so we don't lock out on 403.
    # BYOK users run premium models on their own key, so the gate is bypassed.
    if model_config["premium"] and role not in ("premium", "admin") and credential is None:
        return jsonify({"error": "Premium model requires a premium account", "premium_required": True}), 403

    # Deep Think: sequential reasoning flag
    use_sequential = model_config.get("sequential", False)

    # ── Global stream concurrency guard ──────────────────────────────────
    # Reject instead of stacking long-lived SSE requests beyond capacity.
    turn_token = uuid.uuid4().hex  # semaphore-slot identity for THIS turn
    if not _chat_sem.acquire(timeout=5):
        resp = jsonify(
            {
                "error": "The assistant is at capacity right now. Please retry shortly.",
                "retry_after": 10,
                "code": "ERR-capacity",
            }
        )
        if is_guest and guest_id:
            resp = guest_preview.set_guest_cookie(resp, guest_id)
        return resp, 503
    with _user_agent_busy_lock:
        # Auto-unlock if the turn went silent beyond the deadline (client
        # disconnected without running generate()'s finally). Recover BOTH the
        # busy flag AND its semaphore slot — an unrecovered slot is a leak
        # that would eventually drain all capacity.
        if _user_agent_busy.get(uid, False):
            last_output = _user_agent_last_yield.get(uid, _user_agent_busy_since.get(uid, 0))
            idle = _time.time() - last_output
            if idle > _AGENT_BUSY_TIMEOUT:
                logger.warning("Agent busy flag stuck for uid=%s (silent %ds), auto-resetting", uid, int(idle))
                _user_agent_busy[uid] = False
                leaked = [t for t, u in _chat_sem_holders.items() if u == uid and t != turn_token]
                for tok in leaked:
                    del _chat_sem_holders[tok]
                for _ in leaked:
                    try:
                        _chat_sem.release()
                    except ValueError:  # would exceed initial value — impossible by design
                        pass
                if leaked:
                    logger.warning("Recovered %d leaked chat-semaphore slot(s) for uid=%s", len(leaked), uid)

        _chat_sem_holders[turn_token] = uid

        if _user_agent_busy.get(uid, False):
            _log_event(uid, "rate_limit_hit", {"reason": "agent_busy"})
            _chat_sem_holders.pop(turn_token, None)
            _chat_sem.release()
            resp = jsonify({"error": "Agent is busy processing your previous message, please wait"})
            if is_guest and guest_id:
                resp = guest_preview.set_guest_cookie(resp, guest_id)
            return resp, 429

        # Atomic rate-limit check + increment in a single DB transaction.
        # BYOK users skip the daily quota — the model cost is theirs; the
        # busy flag + semaphore below still cap server concurrency.
        if role not in ("admin", "guest") and credential is None:
            rate = _check_and_increment_rate_limit(uid, role)
            if not rate["allowed"]:
                _log_event(uid, "rate_limit_hit", {"reason": "daily_limit", "limit": rate["limit"]})
                _chat_sem_holders.pop(turn_token, None)
                _chat_sem.release()
                if role == "premium":
                    limit_msg = (
                        "You've reached today's daily limit — we'd love to help if you need higher capacity! "
                        f"Email us at {CONTACT_EMAIL} and share your feedback."
                    )
                else:
                    limit_msg = (
                        "You've reached today's free limit — we'd love to see you use Sightline even more! "
                        f"Email us at {CONTACT_EMAIL} to request free premium access and share your feedback."
                    )
                return jsonify(
                    {
                        "error": limit_msg,
                        "code": "daily_limit_reached",
                        "contact_email": CONTACT_EMAIL,
                        "limit": rate["limit"],
                        "used": rate["used"],
                        "remaining": 0,
                    }
                ), 429
        # Mark busy NOW (under the lock) so a concurrent request sees it
        _user_agent_busy[uid] = True
        _user_agent_busy_since[uid] = _time.time()
        # Guest quota is consumed only AFTER the preflight passed — burning it
        # on 503/429 paths (capacity, busy) handed the visitor nothing.
        if is_guest:
            guest_meta = guest_preview.consume(guest_id)
            if not guest_meta.get("allowed"):
                _user_agent_busy[uid] = False
                _chat_sem_holders.pop(turn_token, None)
                _chat_sem.release()
                resp = jsonify(
                    {
                        "error": "Guest preview limit reached. Sign in to continue.",
                        "code": "ERR-guest-limit",
                        "login_required": True,
                        "guest": guest_meta,
                    }
                )
                resp = guest_preview.set_guest_cookie(resp, guest_id)
                return resp, 401

    # ── Post-busy setup (wrapped in try/finally — clears busy on failure) ──
    chat_id = None
    try:
        _log_event(
            uid,
            "chat_message_sent",
            {
                "role": role,
                "model": data.get("model", "flash"),
                "mode": agent_mode,
                "credential": credential.label if credential is not None else "server",
            },
        )
        chat_id = _ensure_active_chat(uid)
    except Exception:
        # If setup fails before generate() starts, free the busy flag
        with _user_agent_busy_lock:
            _user_agent_busy[uid] = False
            _chat_sem_holders.pop(turn_token, None)
        _chat_sem.release()
        logger.exception("Agent chat pre-stream setup failed for uid=%s", uid)
        resp = jsonify({"error": "Failed to start chat session"})
        if is_guest and guest_id:
            resp = guest_preview.set_guest_cookie(resp, guest_id)
        return resp, 500

    def generate():
        # busy flag was already set under _user_agent_busy_lock before this generator starts
        # ── Turn telemetry accumulators (must exist in `finally`, even on error) ──
        turn_id = uuid.uuid4().hex
        turn_wall_start = _time.time()
        full_response = ""
        tools_used = []  # [{tool, group, server, output, status, summary, duration_ms, result_chars}]
        usage_in = 0
        usage_out = 0
        iterations = 0
        latency_ms = 0
        turn_status = "error"
        turn_error = ""
        last_finish_reason = ""
        last_out_tokens = 0
        # Bound in the finally block even if the turn fails before the model
        # selection fallback runs below.
        selected_model_name = model_config["model"]
        try:
            # Save user message to DB and load full history
            _db_add_message(chat_id, "user", user_message)
            messages_snapshot = _load_langchain_messages(chat_id)

            # ── Cross-chat memory recall (gated + best-effort — never breaks chat) ──
            # Secondary (cheap) calls follow the BYOK credential when the
            # user's provider can serve the small model; otherwise the server key.
            memory_context = ""
            if not is_guest:
                try:
                    memory_context = gated_recall(uid, user_message, credential=secondary_credential(credential))
                except Exception:
                    pass

            # Use selected model or default agent. The server-side provider
            # check only applies to the server key; BYOK availability was
            # validated during model selection above.
            if credential is None and not model_available_for_provider(selected_model_name, LLM_PROVIDER):
                logger.warning(
                    "Model %s is not available on provider %s; falling back to flash",
                    selected_model_name,
                    LLM_PROVIDER,
                )
                selected_model_name = CHAT_MODELS["flash"]["model"]
            # Always build the per-request agent: it honors agent_mode,
            # sequential reasoning, vision, attachments and memory context.
            # (The old singleton-agent branch only matched OLLAMA_MODEL, which
            # matches no catalog id, and silently dropped those options.)
            from agent.model import build_chat_model
            from agent.relief_agent import build_agent

            temp_llm = build_chat_model(
                selected_model_name,
                max_tokens=GUEST_MAX_TOKENS if is_guest else None,
                credential=credential,
            )
            agent = build_agent(
                temp_llm,
                mode=agent_mode,
                role=role,
                use_sequential=use_sequential,
                vision=model_config.get("vision", False),
                attachment=attachment,
                memory_context=memory_context,
                guest=is_guest,
                max_tool_calls=GUEST_MAX_TOOL_CALLS if is_guest else None,
            )
            full_response = ""
            tools_used = []  # [{tool, output, status, summary, duration_ms, result_chars}]
            usage_in = 0
            usage_out = 0
            iterations = 0
            turn_start = _time.time()
            _tool_start_times = []  # FIFO of (name, start_time) — parallel-safe duration

            stream_config = {
                "recursion_limit": 25,
                "configurable": {
                    "uid": uid,
                },
            }

            prev_node = None
            current_iteration = 0
            seen_tool_call_keys: set = set()
            evidence_urls: set[str] = set()
            evidence_text_parts: list[str] = []
            for chunk, metadata in agent.stream(
                {"messages": messages_snapshot},
                config=stream_config,
                stream_mode="messages",
            ):
                # Heartbeat: a turn that is still producing output is never
                # "stuck" — the busy auto-reset only fires after silence.
                _user_agent_last_yield[uid] = _time.time()
                node = metadata.get("langgraph_node", "")

                if node == "llm_call":
                    # New LLM iteration — the agent is reasoning again
                    if prev_node != "llm_call":
                        current_iteration += 1
                        iterations = current_iteration
                        seen_tool_call_keys.clear()
                        yield f"data: {json.dumps({'type': 'llm', 'iteration': current_iteration})}\n\n"

                    chunk_text = _content_to_text(getattr(chunk, "content", ""))
                    if chunk_text:
                        full_response += chunk_text
                        yield f"data: {json.dumps({'type': 'token', 'text': chunk_text})}\n\n"

                    # Per-turn token accounting — usage_metadata arrives on the
                    # final chunk of each LLM call (requires stream_usage=True).
                    rm = getattr(chunk, "response_metadata", None) or {}
                    _finish = rm.get("finish_reason") or rm.get("stop_reason")
                    if _finish:
                        last_finish_reason = str(_finish)
                    um = getattr(chunk, "usage_metadata", None)
                    if um:
                        _in = 0
                        _out = 0
                        try:
                            _in = int(um.get("input_tokens") or um.get("prompt_tokens") or 0)
                            _out = int(um.get("output_tokens") or um.get("completion_tokens") or 0)
                            usage_in += _in
                            usage_out += _out
                            last_out_tokens = _out
                        except (TypeError, ValueError):
                            pass
                        yield f"data: {json.dumps({'type': 'llm_done', 'iteration': current_iteration, 'usage': {'in': _in, 'out': _out}})}\n\n"

                    if hasattr(chunk, "tool_call_chunks") and chunk.tool_call_chunks:
                        for tcc in chunk.tool_call_chunks:
                            if isinstance(tcc, dict):
                                name = tcc.get("name") or ""
                                call_id = tcc.get("id")
                                call_idx = tcc.get("index")
                            else:
                                name = getattr(tcc, "name", "") or ""
                                call_id = getattr(tcc, "id", None)
                                call_idx = getattr(tcc, "index", None)
                            if name:
                                if call_id:
                                    id_key = ("id", call_id)
                                    if id_key in seen_tool_call_keys:
                                        continue
                                    seen_tool_call_keys.add(id_key)
                                    if call_idx is not None:
                                        seen_tool_call_keys.add(("idx", call_idx))
                                elif call_idx is not None:
                                    idx_key = ("idx", call_idx)
                                    if idx_key in seen_tool_call_keys:
                                        continue
                                    seen_tool_call_keys.add(idx_key)
                                _tool_start_times.append((name, _time.time()))
                                yield f"data: {json.dumps({'type': 'tool_start', 'name': name})}\n\n"

                elif node == "tool_node":
                    tool_name = getattr(chunk, "name", "") or ""
                    raw = getattr(chunk, "content", "")
                    if isinstance(raw, list):
                        raw = " ".join(str(x) for x in raw)
                    tool_output = str(raw)
                    evidence_urls.update(_extract_urls(tool_output))
                    evidence_text_parts.append(tool_output)
                    status = "error" if looks_like_tool_error(tool_output) else "ok"
                    error_class = error_tracking.classify_tool_error(tool_output) if status == "error" else ""
                    summary = (tool_output.split(". ")[0] if ". " in tool_output else tool_output)[:120]
                    if status == "error":
                        error_tracking.record_error(
                            kind="tool",
                            route=f"/api/agent/tool/{tool_name}",
                            method="TOOL",
                            status=500,
                            request_id=request_id,
                            uid=uid,
                            exc_type="ToolError",
                            message=tool_output,
                            stack="",
                            context={
                                "tool": tool_name,
                                "group": TOOL_GROUP_MAP.get(tool_name, "Other"),
                                "server": TOOL_SERVER_MAP.get(tool_name, "native"),
                                "error_class": error_class,
                            },
                        )
                    duration_ms = 0
                    for i, (tn, ts) in enumerate(_tool_start_times):
                        if tn == tool_name:
                            duration_ms = int((_time.time() - ts) * 1000)
                            _tool_start_times.pop(i)
                            break
                    own_ms = (getattr(chunk, "additional_kwargs", None) or {}).get("duration_ms")
                    if isinstance(own_ms, int) and own_ms >= 0:
                        duration_ms = own_ms
                    tools_used.append(
                        {
                            "tool": tool_name,
                            "group": TOOL_GROUP_MAP.get(tool_name, "Other"),
                            "server": TOOL_SERVER_MAP.get(tool_name, "native"),
                            "output": tool_output[:500],
                            "result_chars": len(tool_output),
                            "result_preview": tool_output[:1200],
                            "status": status,
                            "error_class": error_class,
                            "summary": summary,
                            "duration_ms": duration_ms,
                        }
                    )
                    yield f"data: {json.dumps({'type': 'tool_done', 'name': tool_name, 'group': TOOL_GROUP_MAP.get(tool_name, 'Other'), 'server': TOOL_SERVER_MAP.get(tool_name, 'native'), 'output': tool_output[:500], 'status': status, 'error_class': error_class, 'summary': summary, 'duration_ms': duration_ms})}\n\n"

                prev_node = node

            latency_ms = int((_time.time() - turn_start) * 1000)
            # Cost/telemetry use the model that ACTUALLY served the turn
            # (after the server-key fallback above), so the two stores agree.
            model_id = selected_model_name
            cost = compute_cost(usage_in, usage_out, model_id, LLM_PROVIDER)
            # Group summary: which data sources the agent touched this turn
            sources = {}
            for t in tools_used:
                g = t.get("group", "Other")
                sources[g] = sources.get(g, 0) + 1
            turn_meta = {
                "turn_id": turn_id,
                "tools": [
                    {
                        "tool": t["tool"],
                        "group": t.get("group", "Other"),
                        "server": t.get("server", "native"),
                        "status": t["status"],
                        "summary": t["summary"],
                        "duration_ms": t["duration_ms"],
                        "result_chars": t.get("result_chars", 0),
                    }
                    for t in tools_used
                ],
                "sources": sources,
                "usage": {"in": usage_in, "out": usage_out},
                "cost": cost,
                "iterations": iterations,
                "latency_ms": latency_ms,
                "total_ms": int((_time.time() - turn_wall_start) * 1000),
                "model": model_config.get("name", model_key),
                # The id that ACTUALLY served the turn (may differ from the
                # requested entry after the server-key provider fallback).
                "effective_model": selected_model_name,
                "credential": credential.label if credential is not None else "server",
            }

            if full_response:
                full_response, removed_links = _sanitize_citation_links(full_response, evidence_urls)
                if removed_links:
                    turn_meta["unverified_links_removed"] = removed_links
                unsupported = _unsupported_numeric_claims(full_response, "\n".join(evidence_text_parts))
                if unsupported:
                    turn_meta["unsupported_numeric_claims"] = unsupported
                    full_response += (
                        "\n\n_Grounding note: some numeric claims could not be matched to the "
                        "retrieved evidence; verify them against the cited source._"
                    )
                turn_status = "ok"
                _db_add_message(chat_id, "assistant", full_response, meta=turn_meta)

                # Persist this turn to cross-chat episodic memory (best-effort)
                if not is_guest:
                    try:
                        remember_turn(uid, chat_id, user_message, full_response)
                    except Exception:
                        pass

                # Consolidate unconsolidated turns into durable facts (best-effort)
                if not is_guest:
                    try:
                        maybe_consolidate(uid, credential=secondary_credential(credential))
                    except Exception:
                        pass

                # Auto-generate title with LLM after first exchange (best-effort —
                # never delay or abort the `done` SSE event on title-gen failure).
                if not is_guest:
                    try:
                        conn = _chats_db()
                        try:
                            row = conn.execute("SELECT title FROM chats WHERE id = ?", (chat_id,)).fetchone()
                        finally:
                            conn.close()
                        if row and row["title"] == "New Chat":
                            # Title gen follows the BYOK credential when the user's
                            # provider can serve the model (same policy as memory).
                            _generate_chat_title(
                                chat_id,
                                user_message,
                                full_response,
                                credential=secondary_credential(credential),
                            )
                    except Exception:
                        logger.warning("Auto-title generation failed for chat_id=%s", chat_id, exc_info=True)
            else:
                turn_status = "empty"
                # Zero tokens streamed: tell the client instead of a silent
                # blank answer, so the UI can prompt a retry.
                yield (
                    "data: "
                    + json.dumps(
                        {
                            "type": "error",
                            "text": "The model returned no content — please try again.",
                            "code": "ERR-empty",
                            "request_id": request_id,
                        }
                    )
                    + "\n\n"
                )

            signals = answer_signals(full_response)
            total_ms = int((_time.time() - turn_wall_start) * 1000)
            guest_done = dict(guest_meta) if guest_meta else None
            if is_guest and guest_done is not None:
                guest_done["guest"] = True
                reason = last_finish_reason.lower()
                guest_done["truncated"] = reason in ("max_tokens", "length") or (
                    last_out_tokens > 0 and last_out_tokens >= max(1, GUEST_MAX_TOKENS - 5)
                )
            yield f"data: {json.dumps({'type': 'done', 'turn_id': turn_id, 'tools': [{'tool': t['tool'], 'group': t.get('group', 'Other'), 'server': t.get('server', 'native'), 'status': t['status'], 'error_class': t.get('error_class', ''), 'summary': t['summary'], 'duration_ms': t['duration_ms']} for t in tools_used], 'sources': sources, 'usage': {'in': usage_in, 'out': usage_out}, 'cost': cost, 'iterations': iterations, 'latency_ms': latency_ms, 'total_ms': total_ms, 'model': model_config.get('name', model_key), 'credential': credential.label if credential is not None else 'server', 'citations': signals['citations'], 'no_answer': signals['no_answer'], 'guest': guest_done})}\n\n"

        except GeneratorExit:
            turn_status = "cancelled"
            turn_error = "client disconnected"
            raise
        except Exception as e:
            turn_status = "error"
            turn_error = str(e)
            logger.exception("Agent chat error: %s", e)
            error_tracking.record_error(
                kind="llm",
                route="/api/agent/chat",
                method="POST",
                status=500,
                request_id=request_id,
                uid=uid,
                exc_type=type(e).__name__,
                message=str(e),
                stack=traceback.format_exc(),
                context={"model": model_key, "mode": agent_mode},
            )
            code = f"ERR-{request_id[:8]}" if request_id else ""
            # BYOK: provider auth/limit/credit failures get a specific
            # message + open_byok so the UI can point at the AI Key menu.
            byok_text, byok_code = _byok_stream_error(e, credential)
            if byok_text:
                yield (
                    "data: "
                    + json.dumps(
                        {
                            "type": "error",
                            "text": byok_text,
                            "code": byok_code,
                            "request_id": request_id,
                            "open_byok": True,
                        }
                    )
                    + "\n\n"
                )
            else:
                yield f"data: {json.dumps({'type': 'error', 'text': 'An internal error occurred. Please try again.', 'code': code, 'request_id': request_id})}\n\n"
        finally:
            # Persist turn telemetry — best-effort, never break the chat turn.
            try:
                record_chat_turn(
                    {
                        "turn_id": turn_id,
                        "uid": uid,
                        "chat_id": chat_id or "",
                        "model_key": model_key,
                        "model_id": model_config.get("model", ""),
                        "mode": agent_mode,
                        "started_at": turn_wall_start,
                        "finished_at": _time.time(),
                        "latency_ms": latency_ms,
                        "total_ms": int((_time.time() - turn_wall_start) * 1000),
                        "status": turn_status,
                        "error": turn_error,
                        "iterations": iterations,
                        "tokens_in": usage_in,
                        "tokens_out": usage_out,
                        "cost": compute_cost(usage_in, usage_out, selected_model_name, LLM_PROVIDER),
                        "groups": {
                            g: sum(1 for t in tools_used if t.get("group", "Other") == g)
                            for g in {t.get("group", "Other") for t in tools_used}
                        },
                        "answer": full_response,
                        "meta": {
                            "model": model_config.get("name", model_key),
                            "mode": agent_mode,
                            "credential": credential.label if credential is not None else "server",
                        },
                    },
                    tools=[
                        {
                            "tool": t.get("tool", ""),
                            "group": t.get("group", "Other"),
                            "server": t.get("server", "native"),
                            "status": t.get("status", "ok"),
                            "error_class": t.get("error_class", ""),
                            "duration_ms": t.get("duration_ms", 0),
                            "result_chars": t.get("result_chars", 0),
                            "result_preview": t.get("result_preview", ""),
                            "summary": t.get("summary", ""),
                        }
                        for t in tools_used
                    ],
                )
            except Exception:
                logger.debug("obs: turn record failed (non-fatal)", exc_info=True)
            with _user_agent_busy_lock:
                _user_agent_busy[uid] = False
                held = _chat_sem_holders.pop(turn_token, None) is not None
            if held:
                try:
                    _chat_sem.release()
                except ValueError:
                    pass

    response = Response(
        generate(),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )
    if is_guest and guest_id:
        guest_preview.set_guest_cookie(response, guest_id)
    return response


@agent_bp.route("/chat/reset", methods=["POST"])
@require_auth
def api_agent_chat_reset():
    """Reset the active chat (clear messages)."""

    uid = current_uid()
    chat_id = _ensure_active_chat(uid)
    _db_clear_messages(chat_id)
    return jsonify({"ok": True})


@agent_bp.route("/chat/unlock", methods=["POST"])
@require_admin
def api_agent_chat_unlock():
    """Force-unlock the agent busy flag for a specific user (emergency reset)."""

    data = request.get_json(silent=True) or {}
    target_uid = data.get("uid")
    with _user_agent_busy_lock:
        if target_uid:
            was_busy = _user_agent_busy.get(target_uid, False)
            _user_agent_busy[target_uid] = False
            logger.info(
                "Admin %s unlocked agent busy flag for uid=%s (was_busy=%s)", current_uid(), target_uid, was_busy
            )
            return jsonify({"ok": True, "was_busy": was_busy, "uid": target_uid})
        else:
            # Unlock all users
            busy_count = sum(1 for v in _user_agent_busy.values() if v)
            _user_agent_busy.clear()
            _user_agent_busy_since.clear()
            logger.info("Admin %s unlocked ALL agent busy flags (count=%d)", current_uid(), busy_count)
            return jsonify({"ok": True, "unlocked_count": busy_count})


@agent_bp.route("/chat/status")
@require_auth
def api_agent_chat_status():

    uid = current_uid()
    chat_id = _ensure_active_chat(uid)
    msg_count = len(_db_get_messages(chat_id))
    with _user_agent_busy_lock:
        busy = _user_agent_busy.get(uid, False)
    return jsonify(
        {
            "busy": busy,
            "history_len": msg_count,
            "active_chat": chat_id,
        }
    )


@agent_bp.route("/api/chat/models")
@require_auth
def api_chat_models():
    role = current_role()
    uid = current_uid()

    # BYOK: filter the catalog to models the user's provider can serve and
    # unlock premium models (their key, their cost). Degrades silently.
    credential = None
    try:
        credential = resolve_credential(uid)
    except Exception:
        logger.warning("BYOK credential resolution failed for uid=%s in /api/chat/models", uid)

    def _ser(v):
        return {
            "name": v["name"],
            "desc": v["desc"],
            "premium": v["premium"],
            "allowed": not v["premium"] or role in ("premium", "admin") or credential is not None,
        }

    def _catalog(catalog):
        if credential is None:
            return {k: _ser(v) for k, v in catalog.items()}
        return {k: _ser(v) for k, v in catalog.items() if model_allowed_for_provider(v["model"], credential.provider)}

    cred_info = None
    if credential is not None:
        row = get_user_credential_row(uid)
        cred_info = {
            "provider": credential.provider,
            "key_last4": credential.key_last4 or (row["key_last4"] if row else ""),
        }

    return jsonify(
        {
            "models": _catalog(CHAT_MODELS),
            "custom": _catalog(CUSTOM_MODELS),
            "default": "flash",
            "credential": cred_info,
        }
    )


@agent_bp.route("/capabilities", methods=["GET"])
@require_auth
def api_agent_capabilities():
    """Data sources + models available to the agent (observation panel overview)."""
    groups = {}
    for _nm, _g in TOOL_GROUP_MAP.items():
        groups[_g] = groups.get(_g, 0) + 1
    sources = [{"name": g, "count": n} for g, n in groups.items()]
    return jsonify(
        {
            "sources": sources,
            "tool_count": sum(n for _, n in groups.items()),
            "models": [
                {"key": k, "name": v.get("name", k), "premium": v.get("premium", False)}
                for k, v in CHAT_MODELS.items()
                if model_available_for_provider(v.get("model", ""), LLM_PROVIDER)
            ],
        }
    )


@agent_bp.route("/usage", methods=["GET"])
@require_auth
def api_agent_usage():
    """Cumulative usage for this user across ALL chats (cost, tokens, tool calls).

    Aggregates the `meta` JSON persisted on every assistant message (each turn
    stores tools/usage/cost), so this is derived from real recorded history —
    not a separate ledger that can drift out of sync.
    """
    uid = current_uid()
    conn = _chats_db()
    try:
        rows = conn.execute(
            "SELECT m.meta FROM chat_messages m JOIN chats c ON m.chat_id = c.id WHERE c.uid = ?",
            (uid,),
        ).fetchall()
        chat_count = conn.execute("SELECT COUNT(*) FROM chats WHERE uid = ?", (uid,)).fetchone()[0]
    finally:
        conn.close()

    total_in = 0
    total_out = 0
    total_tools = 0
    total_turns = 0
    total_cost = 0.0
    for (meta_json,) in rows:
        if not meta_json:
            continue
        total_turns += 1
        try:
            meta = json.loads(meta_json)
        except (TypeError, ValueError):
            continue
        usage = meta.get("usage") or {}
        try:
            total_in += int(usage.get("in") or 0)
            total_out += int(usage.get("out") or 0)
        except (TypeError, ValueError):
            pass
        tools = meta.get("tools") or []
        total_tools += len(tools)
        try:
            total_cost += float(meta.get("cost") or 0)
        except (TypeError, ValueError):
            pass

    return jsonify(
        {
            "total_chats": chat_count,
            "total_turns": total_turns,
            "total_tools": total_tools,
            "total_tokens": {"in": total_in, "out": total_out},
            "total_cost": round(total_cost, 4),
        }
    )
