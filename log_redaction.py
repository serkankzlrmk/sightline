"""Keep API keys out of log output.

Some upstream APIs take the key in the URL (NASA FIRMS puts its MAP_KEY in the
path; others use ``?api_key=``). httpx logs every request URL at INFO and
``raise_for_status`` errors quote it, so without this the key lands in
``docker logs``.

``install()`` wraps the log record factory, so every record from every logger
is checked once, whatever handlers ``basicConfig`` set up. Three rules:

1. Secret values from the environment (``*_KEY``, ``*_TOKEN``, ``*_SECRET``,
   ``*PASSWORD``, at least 12 characters) are replaced wherever they appear.
2. Key-like query parameters (``api_key=``, ``key=``, ``token=`` ...) lose
   their value.
3. The key segment of FIRMS URLs (``/api/<endpoint>/<format>/<key>/``) is
   replaced, even if the key is not in the environment.
"""

from __future__ import annotations

import logging
import os
import re
import threading

REDACTED = "<redacted>"
_MIN_SECRET_LEN = 12
_SECRET_NAME = re.compile(r"(_KEY|_TOKEN|_SECRET|PASSWORD|_API_KEY)$", re.IGNORECASE)
# Names that end like a secret but hold public values.
_NOT_SECRET = {"FIREBASE_WEB_API_KEY", "RELIEFWEB_APPNAME"}

_QUERY_KEY = re.compile(
    r"([?&;](?:api[_-]?key|apikey|key|map[_-]?key|token|access[_-]?token|auth|client[_-]?secret|password|sig|signature)=)"
    r"[^&\s\"'#]+",
    re.IGNORECASE,
)
_FIRMS_PATH = re.compile(r"(firms\.modaps\.eosdis\.nasa\.gov/api/[a-z_]+/[a-z]+/)[^/\s\"'?]+", re.IGNORECASE)

_lock = threading.Lock()
_installed = False
_secrets: tuple[str, ...] = ()


def _env_secrets(environ: dict[str, str] | None = None) -> tuple[str, ...]:
    env = os.environ if environ is None else environ
    values = {
        value.strip()
        for name, value in env.items()
        if _SECRET_NAME.search(name)
        and name.upper() not in _NOT_SECRET
        and len((value or "").strip()) >= _MIN_SECRET_LEN
    }
    # Longest first, so a secret that contains another is replaced whole.
    return tuple(sorted(values, key=len, reverse=True))


def redact(text: str, secrets: tuple[str, ...] | None = None) -> str:
    """Return ``text`` with secrets, key query values and FIRMS path keys replaced."""
    if not text:
        return text
    for secret in _secrets if secrets is None else secrets:
        if secret in text:
            text = text.replace(secret, REDACTED)
    text = _QUERY_KEY.sub(r"\1" + REDACTED, text)
    return _FIRMS_PATH.sub(r"\1" + REDACTED, text)


def refresh_secrets() -> None:
    """Re-read secret values from the environment (after a late ``load_dotenv``)."""
    global _secrets
    _secrets = _env_secrets()


def install() -> None:
    """Redact every log record from now on. Safe to call more than once."""
    global _installed
    with _lock:
        refresh_secrets()
        if _installed:
            return
        previous = logging.getLogRecordFactory()

        def factory(*args, **kwargs):
            record = previous(*args, **kwargs)
            try:
                message = record.getMessage()
            except Exception:
                return record  # let the handler report the formatting error as usual
            cleaned = redact(message)
            if cleaned != message:
                record.msg = cleaned
                record.args = None
            return record

        logging.setLogRecordFactory(factory)
        _installed = True
