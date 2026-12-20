import logging

import pytest

import log_redaction
from log_redaction import REDACTED, _env_secrets, redact

FAKE_MAP_KEY = "0123456789abcdef0123456789abcdef"


def test_firms_path_key_is_redacted_without_env():
    url = f"GET https://firms.modaps.eosdis.nasa.gov/api/area/csv/{FAKE_MAP_KEY}/MODIS_NRT/1,2,3,4/2"
    out = redact(url, secrets=())
    assert FAKE_MAP_KEY not in out
    assert f"/api/area/csv/{REDACTED}/MODIS_NRT/" in out


@pytest.mark.parametrize("param", ["api_key", "apikey", "key", "token", "access_token", "MAP_KEY"])
def test_key_query_params_are_redacted(param):
    out = redact(f"https://example.org/x?q=sudan&{param}=s3cr3tvalue&limit=5", secrets=())
    assert "s3cr3tvalue" not in out
    assert "q=sudan" in out and "limit=5" in out


def test_env_secret_values_are_redacted_anywhere():
    secrets = _env_secrets({"ACLED_API_KEY": "abcdefghijklmnop", "LOG_LEVEL": "INFO", "SHORT_KEY": "abc"})
    assert secrets == ("abcdefghijklmnop",)
    assert redact("auth failed for abcdefghijklmnop today", secrets=secrets) == f"auth failed for {REDACTED} today"


def test_plain_text_is_untouched():
    text = 'HTTP Request: GET https://api.reliefweb.int/v2/reports?appname=x "HTTP/1.1 200 OK"'
    assert redact(text, secrets=()) == text


def test_log_records_are_redacted(monkeypatch, caplog):
    monkeypatch.setenv("FIRMS_MAP_KEY", FAKE_MAP_KEY)
    log_redaction.install()
    with caplog.at_level(logging.INFO, logger="httpx"):
        logging.getLogger("httpx").info(
            'HTTP Request: %s %s "%s %d %s"',
            "GET",
            f"https://firms.modaps.eosdis.nasa.gov/api/area/csv/{FAKE_MAP_KEY}/VIIRS_SNPP_NRT/1,2,3,4/1",
            "HTTP/1.1",
            200,
            "OK",
        )
        logging.getLogger("x").warning("fetch failed: %s", f"error with key {FAKE_MAP_KEY}")
    assert FAKE_MAP_KEY not in caplog.text
    assert caplog.text.count(REDACTED) == 2


def test_install_is_idempotent():
    log_redaction.install()
    factory = logging.getLogRecordFactory()
    log_redaction.install()
    assert logging.getLogRecordFactory() is factory
