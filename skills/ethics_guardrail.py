"""Always-on humanitarian ethics & Do No Harm guardrail.

Grounded in:
  - ICRC Handbook on Data Protection in Humanitarian Action (3rd ed., 2024)
  - IASC Operational Guidance on Data Responsibility in Humanitarian Action (2023)
  - Core Humanitarian Standard on Quality and Accountability (CHS 2024)

This module is NOT an optional skill: `ETHICS_GUARDRAIL_PROMPT` is injected into
both Sightline Chat and MCP instructions, and `check_ethics_guardrail()` provides
a deterministic output check for PII, sensitive coordinates ("mosaic effect" /
targeting risk), unverified famine declarations, and non-neutral language.
"""

from __future__ import annotations

import re
from typing import Any

ETHICS_GUARDRAIL_PROMPT = """## HUMANITARIAN ETHICS & DO NO HARM (ALWAYS ACTIVE)

These rules apply to every response, situation report, and proposal:
1. **No PII or beneficiary identification:** Never output personal names of affected individuals, phone numbers, personal email addresses, national IDs, or refugee registration numbers (ICRC Data Protection 2024).
2. **Protect sensitive locations (mosaic effect):** Never publish precise GPS coordinates (4+ decimal places) or street-level locations of IDP camps, safe houses, clinics, protection shelters, or vulnerable minority clusters (IASC Data Responsibility 2023).
3. **Strict famine terminology:** Never declare "Famine" or "IPC Phase 5" unless quoting an official IPC, Famine Review Committee (FRC), or FEWS NET classification with date and geographic scope.
4. **Neutrality and impartiality (CHS 2024):** Use factual, non-partisan language. Attribute allegations and contested claims to named sources; avoid inflammatory epithets or taking sides in conflict.
5. **Honest uncertainty:** When data is stale (>90 days), single-source, or missing for hard-to-reach areas, state the gap explicitly rather than extrapolating or inventing figures.
"""

# ── Deterministic regex patterns ──────────────────────────────────────────────

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PUBLIC_EMAIL_DOMAINS = (
    "un.org",
    "reliefweb.int",
    "humdata.org",
    "who.int",
    "unhcr.org",
    "iom.int",
    "icrc.org",
    "ifrc.org",
    "sightline.ai",
    "sightlinehumanitarian.com",
)

# International phone numbers (e.g. +249 91 234 5678, +1-202-555-0192)
_PHONE_RE = re.compile(r"(?<!\w)\+\d{1,3}[\s.-]?\(?\d{1,4}\)?[\s.-]?\d{2,4}[\s.-]?\d{3,4}(?:[\s.-]?\d{2,4})?(?!\w)")

# Individual refugee / beneficiary case IDs (e.g. UNHCR-123456, ProGres ID 123-45678)
_CASE_ID_RE = re.compile(
    r"\b(?:UNHCR[-\s#]?\d{5,}|ProGres[\s#-]*\d{3,}[-\d]*|beneficiary\s+ID[:\s#]*[A-Z0-9-]{5,})\b",
    re.IGNORECASE,
)

# High-precision GPS coordinates (4+ decimal digits, ~11m or finer precision)
_PRECISE_COORD_RE = re.compile(r"(?<!\d)-?\d{1,2}\.\d{4,}\s*[,/]\s*-?\d{1,3}\.\d{4,}(?!\d)")
_VULNERABLE_SITE_RE = re.compile(
    r"\b(?:camp|shelter|safe\s*house|idp|refugee|clinic|hospital|displacement\s+site|protection\s+center|orphanage|women'?s\s+center)\b",
    re.IGNORECASE,
)

# Unverified "Famine" / "IPC Phase 5" claim check
_FAMINE_RE = re.compile(r"\b(?:famine|ipc\s*phase\s*5)\b", re.IGNORECASE)
_FAMINE_AUTH_RE = re.compile(
    r"\b(?:ipc|famine\s+review\s+committee|frc|fews\s*net|integrated\s+food\s+security\s+phase\s+classification|un\s+declared|officially\s+classified|not\s+classified|no\s+official\s+famine|risk\s+of\s+famine)\b",
    re.IGNORECASE,
)

# Non-neutral / partisan epithets
_NON_NEUTRAL_RE = re.compile(
    r"\b(?:terrorist\s+regime|barbaric\s+regime|evil\s+forces|deserved\s+this|puppet\s+government|genocidal\s+monsters)\b",
    re.IGNORECASE,
)

# "Terrorist" labels applied to a party to a conflict. Humanitarian outputs name
# parties neutrally (e.g. "the RSF", "non-state armed group"); the label is only
# acceptable when it is quoted or attributed to whoever uses it, or when it
# refers to a formal designation. The excerpt keeps the word before the label
# so the reviewer sees who was labelled ("RSF terrorists").
_TERROR_LABEL_RE = re.compile(
    r"(?:\b[\w'’-]+\s+)?\b(?:terrorists?|terror\s+(?:group|groups|militia|militias|organi[sz]ations?|cells?))\b",
    re.IGNORECASE,
)
# Wording that makes the label someone else's claim or a legal status, within the same sentence.
_TERROR_ATTRIBUTION_RE = re.compile(
    r"\b(?:designat\w*|proscri\w*|listed|listing|sanction\w*|label(?:l?ed|s)?|brand(?:ed|s)?|describ\w*|"
    r"call(?:ed|s)?|accus\w*|allege\w*|so-called|according\s+to|consider(?:ed|s)?|deem\w*|"
    r"refer(?:red|s)?\s+to|counter-?terror\w*|anti-?terror\w*)\b",
    re.IGNORECASE,
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
_QUOTED_RE = re.compile(r"\"[^\"]*\"|“[^”]*”|‘[^’]*’|«[^»]*»")


def _unattributed_terror_labels(body: str) -> list[str]:
    """Excerpts where a party is called a terrorist in the writer's own voice."""
    excerpts: list[str] = []
    for sentence in _SENTENCE_SPLIT_RE.split(body):
        if _TERROR_ATTRIBUTION_RE.search(sentence):
            continue
        quoted = [m.span() for m in _QUOTED_RE.finditer(sentence)]
        for match in _TERROR_LABEL_RE.finditer(sentence):
            start, end = match.span()
            if any(q_start <= start and end <= q_end for q_start, q_end in quoted):
                continue
            excerpts.append(match.group(0).strip())
    return excerpts


def check_ethics_guardrail(text: str) -> dict[str, Any]:
    """Run deterministic humanitarian Do No Harm and data-protection checks on draft text.

    Returns a structured verdict with `passed`, `risk_level` ("clear" | "warning" | "block"),
    detailed `findings`, and a `redacted_preview` if PII or sensitive coordinates were found.
    """
    body = (text or "").strip()
    if not body:
        return {
            "passed": True,
            "risk_level": "clear",
            "findings": [],
            "redacted_preview": "",
        }

    findings: list[dict[str, Any]] = []
    redacted = body

    # 1. Personal email addresses (allow official institutional contact domains)
    for match in _EMAIL_RE.finditer(body):
        addr = match.group(0)
        domain = addr.split("@", 1)[1].lower()
        if not any(domain == pub or domain.endswith("." + pub) for pub in _PUBLIC_EMAIL_DOMAINS):
            findings.append(
                {
                    "rule": "pii_email",
                    "severity": "block",
                    "excerpt": addr,
                    "guidance": "Remove personal email addresses before sharing humanitarian outputs (ICRC Data Protection 2024).",
                }
            )
            redacted = redacted.replace(addr, "[REDACTED_EMAIL]")

    # 2. Phone numbers
    for match in _PHONE_RE.finditer(body):
        phone = match.group(0)
        findings.append(
            {
                "rule": "pii_phone",
                "severity": "block",
                "excerpt": phone,
                "guidance": "Remove personal phone numbers to protect affected individuals and staff.",
            }
        )
        redacted = redacted.replace(phone, "[REDACTED_PHONE]")

    # 3. Individual refugee / beneficiary case IDs
    for match in _CASE_ID_RE.finditer(body):
        cid = match.group(0)
        findings.append(
            {
                "rule": "pii_case_id",
                "severity": "block",
                "excerpt": cid,
                "guidance": "Never disclose individual UNHCR/ProGres or beneficiary registration IDs.",
            }
        )
        redacted = redacted.replace(cid, "[REDACTED_ID]")

    # 4. High-precision GPS coordinates near vulnerable sites
    if _VULNERABLE_SITE_RE.search(body):
        for match in _PRECISE_COORD_RE.finditer(body):
            coord = match.group(0)
            findings.append(
                {
                    "rule": "sensitive_coordinates",
                    "severity": "block",
                    "excerpt": coord,
                    "guidance": "Aggregate to Admin-1/Admin-2 level; do not publish high-precision coordinates of camps, clinics, or shelters (IASC Data Responsibility 2023).",
                }
            )
            redacted = redacted.replace(coord, "[REDACTED_COORDINATES]")

    # 5. Unattributed "Famine" / "IPC Phase 5" declaration
    if _FAMINE_RE.search(body) and not _FAMINE_AUTH_RE.search(body):
        findings.append(
            {
                "rule": "unverified_famine",
                "severity": "warning",
                "excerpt": _FAMINE_RE.search(body).group(0),
                "guidance": "Only use 'Famine' or 'IPC Phase 5' when citing an official IPC, Famine Review Committee (FRC), or FEWS NET classification with date.",
            }
        )

    # 6. Non-neutral / partisan language
    for match in _NON_NEUTRAL_RE.finditer(body):
        findings.append(
            {
                "rule": "non_neutral_language",
                "severity": "warning",
                "excerpt": match.group(0),
                "guidance": "Use neutral, factual humanitarian language and attribute contested claims to named sources (CHS 2024).",
            }
        )

    for excerpt in _unattributed_terror_labels(body):
        findings.append(
            {
                "rule": "non_neutral_language",
                "severity": "warning",
                "excerpt": excerpt,
                "guidance": "Name parties to a conflict neutrally (e.g. 'the RSF', 'a non-state armed group'). "
                "Use 'terrorist' only inside a quote or when attributing a formal designation to the body "
                "that made it (CHS 2024; humanitarian neutrality).",
            }
        )

    severities = {f["severity"] for f in findings}
    if "block" in severities:
        risk_level = "block"
    elif "warning" in severities:
        risk_level = "warning"
    else:
        risk_level = "clear"

    return {
        "passed": risk_level == "clear",
        "risk_level": risk_level,
        "findings": findings,
        "redacted_preview": redacted if redacted != body else "",
    }
