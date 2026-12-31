"""
sightline_read.external_section — builds the SITREP section "Context from outside Sightline"
from web findings the client already holds.

Sightline opens no URL and verifies no claim here. Each item is checked for form only:
a web address that Sightline holds is refused, a URL that cannot be a public page is
refused, and every accepted item is written as one line that the gate in
external_draft reads back as exactly one source. The section is returned as text, and
the caller places it in its draft. No network or model call.
"""

from __future__ import annotations

import datetime as dt
import re
import unicodedata
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

from sightline_read import external_draft, verify
from sightline_read.external_context import SECTION_NOTICE, SECTION_TITLE, STATUSES
from sightline_read.response import sanitize_passage

MAX_ITEMS_JSON_CHARS = 60_000
MAX_ITEMS = 20
MAX_CLAIM = 400
MAX_PUBLISHER = 120
MAX_CONFLICT = 200
MAX_CITATION_NUMBER = 999
# Raw text may hold markup that cleaning removes; beyond this it is refused unread.
RAW_LENGTH_FACTOR = 4
ITEM_KEYS = ("claim", "url", "publisher", "published_at", "read_as", "party_claim", "conflicts_with_sightline")
READ_AS = ("page", "extract")
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_LEADING_MARKS = re.compile(r"\A(?:[ \t]|[#>]|[-+](?=[-+# \t>]))+")
_LIST_NUMBER = re.compile(r"([0-9]{1,4})[.)][ \t]+")
_WEB_ADDRESS = re.compile(r"https?://|www\.", re.IGNORECASE)
_TAG_START = re.compile(r"<(?=[A-Za-z/!?])")
_TRAILING_PUNCTUATION = ".,;:!?"
_PERCENT_ENCODED = "()<>|\"'[]"
_VALUE_STRIP = " \t*_`."

Problem = dict[str, str]


def _problem(field: str, reason: str) -> Problem:
    return {"field": field, "reason": reason}


def _escape_list_number(text: str) -> str:
    """Escape a leading "15. ": it can be a list number, or an ordinal that belongs to the claim."""
    number = _LIST_NUMBER.match(text)
    return text if number is None else f"{number.group(1)}\\{text[number.end(1) :]}"


def _neutralise_labels(text: str) -> str:
    """Turn the colon of a "Search status" or field label into a dash, so the text cannot read as a label."""
    while True:
        parts = external_draft._label_line(text)
        if parts is None:
            return text
        label = parts[0]
        if not (external_draft._label_is(label, "search status") or external_draft._field_name(label) is not None):
            return text
        text = text.replace(":", " -", 1)


def _content_problem(text: str) -> str | None:
    if _WEB_ADDRESS.search(text):
        return "must not contain a web address"
    if external_draft._NOTICE.search(text):
        return "must not contain the section notice"
    return None


def _clean(value: str, limit: int, *, starts_item: bool) -> tuple[str | None, str | None]:
    """(one-line text, problem) for a claim, publisher or conflict note. Never truncates."""
    too_long = f"is longer than {limit} characters"
    # Checked first, so the work below stays small whatever is sent.
    if len(value) > limit * RAW_LENGTH_FACTOR:
        return None, too_long
    if any(unicodedata.category(char) == "Cs" for char in value):
        return None, "contains a broken character"
    problem = _content_problem(value)
    if problem is not None:
        return None, problem
    # Emphasis marks go first, so that removing them cannot rebuild a tag afterwards.
    text = " ".join(sanitize_passage(value.replace("*", "")).split())
    text = text.replace("|", "/").replace("[", "(").replace("]", ")").replace("`", "'")
    text = _TAG_START.sub("< ", text)
    # A sign before a figure ("-5%") is not a list mark and stays.
    text = _LEADING_MARKS.sub("", text)
    if starts_item:
        text = _escape_list_number(text)
    if len(text) > limit:
        return None, too_long
    text = _neutralise_labels(text)
    if not any(char.isalnum() for char in text):
        return None, "must contain a letter or a digit"
    if len(text) > limit:
        return None, too_long
    # Removing marks can join the two halves of an address or of the notice.
    problem = _content_problem(text)
    return (None, problem) if problem is not None else (text, None)


def _text_field(name: str, value: Any, limit: int, problems: list[Problem]) -> str | None:
    if not isinstance(value, str):
        problems.append(_problem(name, "must be a string"))
        return None
    text, problem = _clean(value, limit, starts_item=name == "claim")
    if problem is not None:
        problems.append(_problem(name, problem))
    return text


def _encoded(url: str) -> str:
    """The URL with the characters percent-encoded that would end it early when the section is read."""
    for char in _PERCENT_ENCODED:
        url = url.replace(char, f"%{ord(char):02X}")
    if url.endswith("?") and url.count("?") == 1 and "#" not in url:
        url = url[:-1]  # an empty query
    parts = urlsplit(url)
    if url[-1] in _TRAILING_PUNCTUATION and (parts.path or parts.query or parts.fragment):
        url = f"{url[:-1]}%{ord(url[-1]):02X}"
    return url


def _url_field(value: Any, is_outside: Callable[[str], bool | None]) -> tuple[str | None, str | None, bool | None]:
    """(URL as written in the section, problem, checker verdict). The checker runs only on a valid URL."""
    if not isinstance(value, str):
        return None, "must be a string", None
    problem = verify.web_url_problem(value)
    if problem is not None:
        return None, problem, None
    url = _encoded(value)
    if len(url) > verify.MAX_URL_CHARS:
        return None, f"is longer than {verify.MAX_URL_CHARS} characters once encoded", None
    if external_draft._urls_in(url) != [url]:
        return None, "must be one plain web address that does not end in punctuation", None
    # The stores can hold the address as submitted or as encoded.
    verdicts = {is_outside(value), is_outside(url)}
    if False in verdicts:
        return (
            None,
            "is held by Sightline, not an outside page: cite the report through search_evidence, or the stored "
            "value and its date from get_funding_and_displacement or list_indicators",
            False,
        )
    return url, None, None if None in verdicts else True


def _date_field(value: Any, today: dt.date, problems: list[Problem]) -> str | None:
    if not isinstance(value, str) or _ISO_DATE.fullmatch(value) is None:
        problems.append(_problem("published_at", "must be a date as YYYY-MM-DD"))
        return None
    problem = external_draft._date_problem(value, today)
    if problem is None:
        return value
    reason = "is not a real date" if problem == "invalid" else "is after today"
    problems.append(_problem("published_at", reason))
    return None


def _check_item(
    entry: Any, *, is_outside: Callable[[str], bool | None], today: dt.date
) -> tuple[dict[str, Any] | None, list[Problem], list[Problem]]:
    """(clean fields or None, problems, warnings) for one submitted item. Lists every problem."""
    if not isinstance(entry, dict):
        return None, [_problem("item", "must be a JSON object")], []
    problems: list[Problem] = []
    for key in ITEM_KEYS:
        if key not in entry:
            problems.append(_problem(key, "missing"))
    # Fields that are present are still checked, so every problem is listed.
    fields: dict[str, Any] = {}
    warnings: list[Problem] = []
    if "claim" in entry:
        fields["claim"] = _text_field("claim", entry["claim"], MAX_CLAIM, problems)
    if "url" in entry:
        url, problem, verdict = _url_field(entry["url"], is_outside)
        if problem is not None:
            problems.append(_problem("url", problem))
        else:
            fields["url"] = url
            if verdict is None:
                warnings.append(
                    _problem(
                        "url",
                        "Sightline could not tell whether it holds this source; the item is accepted "
                        "as the caller's own statement",
                    )
                )
    if "publisher" in entry:
        fields["publisher"] = _text_field("publisher", entry["publisher"], MAX_PUBLISHER, problems)
    if "published_at" in entry:
        fields["published_at"] = _date_field(entry["published_at"], today, problems)
    if "read_as" in entry:
        if entry["read_as"] in READ_AS:
            fields["read_as"] = entry["read_as"]
        else:
            problems.append(_problem("read_as", 'must be "page" or "extract"'))
    if "party_claim" in entry:
        if isinstance(entry["party_claim"], bool):
            fields["party_claim"] = entry["party_claim"]
        else:
            problems.append(_problem("party_claim", "must be true or false"))
    if "conflicts_with_sightline" in entry:
        note = entry["conflicts_with_sightline"]
        if note is None:
            fields["conflicts_with_sightline"] = None
        else:
            fields["conflicts_with_sightline"] = _text_field("conflicts_with_sightline", note, MAX_CONFLICT, problems)
    if problems:
        return None, problems, warnings
    return fields, [], warnings


def _item_line(fields: dict[str, Any], number: int) -> str:
    claim = fields["claim"].rstrip(".")
    parts = [
        f"- {claim} [{number}].",
        f"Publisher: {fields['publisher']}",
        f"Published: {fields['published_at']}",
        f"URL: {fields['url']}",
    ]
    if fields["read_as"] == "extract":
        parts.append("Read as: extract (page not opened)")
    if fields["party_claim"]:
        parts.append("Party claim: yes (made by a party to the conflict)")
    if fields["conflicts_with_sightline"]:
        parts.append(f"Conflicts with Sightline: {fields['conflicts_with_sightline']}")
    return " | ".join(parts)


def _reads_back(line: str, number: int, fields: dict[str, Any], today: dt.date) -> bool:
    """Safety net: the gate's own line reader finds exactly this one item, with its URL, publisher and marker."""
    _, parsed = external_draft._read_external(f"Search status: searched\n\n{line}", today)
    if len(parsed) != 1:
        return False
    item = parsed[0]
    return (
        item.url == fields["url"]
        and external_draft._urls_in(line) == [item.url]
        and item.publisher == fields["publisher"].strip(_VALUE_STRIP)
        and item.date_problem is None
        and item.markers == [str(number)]
    )


def _source_line(number: int, fields: dict[str, Any]) -> str:
    return f"[{number}] {fields['publisher']}, {fields['url']} (published {fields['published_at']})"


def _source_reads_back(line: str, number: int, url: str) -> bool:
    """Safety net: in a Sources list the line defines this number as this URL and nothing else."""
    entry = external_draft._source_entry(line)
    return entry is not None and entry[0] == str(number) and external_draft._urls_in(entry[1]) == [url]


def _error(status: Any, message: str) -> dict[str, Any]:
    return {"ok": False, "status": status, "error": message}


def _call_error(status: Any, items: list, first_number: int) -> str | None:
    if status not in STATUSES:
        return "status must be searched, searched_no_results or not_searched"
    if len(items) > MAX_ITEMS:
        return f"at most {MAX_ITEMS} items per call"
    if status == "searched" and not items:
        return "searched needs at least one item (no items given); use searched_no_results when nothing was found"
    if status != "searched" and items:
        return f"{status} takes no items; send items only with searched"
    if status == "searched" and not (
        isinstance(first_number, int)
        and not isinstance(first_number, bool)
        and 1 <= first_number <= MAX_CITATION_NUMBER
    ):
        return f"first_citation_number must be a whole number from 1 to {MAX_CITATION_NUMBER} when status is searched"
    return None


def build_section(
    status: str,
    items: list,
    *,
    first_number: int,
    is_outside: Callable[[str], bool | None],
    today: dt.date,
) -> dict[str, Any]:
    """The outside-context section for the given items, or the reasons it could not be built.

    Items are numbered in order from `first_number`; items with the same URL share a number,
    and a rejected item uses none. Accepted items are the only ones written to the section.
    """
    if not isinstance(items, list):
        return _error(status, "items must be a JSON array")
    message = _call_error(status, items, first_number)
    if message is not None:
        return _error(status, message)

    accepted: list[dict[str, int]] = []
    rejected: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []
    source_lines: list[str] = []
    item_lines: list[str] = []
    numbers: dict[str, int] = {}
    next_number = first_number if status == "searched" else 0

    for index, entry in enumerate(items):
        fields, problems, item_warnings = _check_item(entry, is_outside=is_outside, today=today)
        warnings.extend({"index": index, **warning} for warning in item_warnings)
        if fields is None:
            rejected.append({"index": index, "problems": problems})
            continue
        url = fields["url"]
        number = numbers.get(url, next_number)
        line = _item_line(fields, number)
        if number > MAX_CITATION_NUMBER:
            rejected.append({"index": index, "problems": [_problem("url", "needs a citation number above 999")]})
            continue
        source_line = _source_line(number, fields)
        if not (_reads_back(line, number, fields, today) and _source_reads_back(source_line, number, url)):
            rejected.append({"index": index, "problems": [_problem("item", "could not be read as one source item")]})
            continue
        if url not in numbers:
            numbers[url] = number
            next_number += 1
            source_lines.append(source_line)
            sources.append(
                {
                    "number": number,
                    "url": url,
                    "publisher": fields["publisher"],
                    "published_at": fields["published_at"],
                }
            )
        accepted.append({"index": index, "number": number})
        item_lines.append(line)

    if not item_lines and status == "searched":
        return {
            "ok": False,
            "status": status,
            "error": "every item was rejected; no section was built",
            "accepted": [],
            "rejected": rejected,
            "warnings": warnings,
            "sources": [],
            "sources_text": "",
            "next_citation_number": first_number,
        }

    lines = [f"## {SECTION_TITLE}", "", SECTION_NOTICE, "", f"Search status: {status}"]
    if item_lines:
        lines += ["", *item_lines]
    section = "\n".join(lines)
    report = external_draft.check_draft(section, sources=None, is_outside=is_outside, today=today)
    if report["failures"]:
        return {
            "ok": False,
            "status": status,
            "error": "the section did not pass the form check",
            "failed_rules": sorted({failure["rule"] for failure in report["failures"]}),
            "accepted": accepted,
            "rejected": rejected,
            "warnings": warnings,
        }
    return {
        "ok": True,
        "status": status,
        "section": section,
        "accepted": accepted,
        "rejected": rejected,
        "warnings": warnings,
        "sources": sources,
        "sources_text": "\n".join(source_lines),
        "next_citation_number": next_number if status == "searched" else first_number,
        "note": (
            "Sightline opened no URL and verified no claim; read_as is the caller's own statement. "
            "Place the section before Sources, follow it with a ## heading, and add the sources at the same positions in sources_json."
        ),
    }
