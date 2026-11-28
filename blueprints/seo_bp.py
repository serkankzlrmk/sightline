"""
blueprints/seo_bp.py — Server-rendered SEO surface for public content.

Why this exists: the JSON APIs (/api/public/*) are invisible to search
engines. These routes render the same content as HTML pages with per-page
meta tags, canonical URLs, JSON-LD, and a sitemap — so Googlebot (and
humans without JS) can read Sightline's bulletins, country summaries, and
SITREP reports.

Security notes:
- All LLM-derived HTML is sanitized server-side with bleach (the SPA does
  client-side sanitization; SSR pages have no JS sanitizer, so this is the
  only defense).
- Per-IP rate cap for these routes (they are NOT under the /api/* limiter);
  known crawler user-agents are exempt.
- Slugs never touch the filesystem directly: lookups go through the listing
  helpers and a slug→filename map; traversal is impossible by construction.
"""

import calendar
import html
import json
import logging
import re
import threading
import time
from datetime import date as _date
from urllib.parse import urlencode

import bleach
from flask import Blueprint, abort, redirect, render_template, request

from blueprints.helpers import _is_bot_user_agent, record_page_view
from config import (
    INDEXNOW_KEY,
    OUTPUT_REPORTS_DIR,
    SEO_RATE_LIMIT_PER_MIN,
    SEO_RATE_WINDOW_SECONDS,
    SITE_URL,
)

logger = logging.getLogger(__name__)

seo_bp = Blueprint("seo", __name__)

# ── Sanitization (server-side XSS defense — D7) ───────────────────────────────
# Allowlist for LLM-derived HTML. Everything else is stripped.
_ALLOWED_TAGS = [
    "a",
    "p",
    "strong",
    "em",
    "b",
    "i",
    "ul",
    "ol",
    "li",
    "br",
    "h1",
    "h2",
    "h3",
    "h4",
    "blockquote",
    "code",
    "pre",
    "hr",
]
_ALLOWED_ATTRS = {"a": ["href", "title"]}


def _sanitize_html(raw: str) -> str:
    """Strip anything outside the allowlist from LLM-derived HTML."""
    if not raw:
        return ""
    return bleach.clean(
        raw,
        tags=_ALLOWED_TAGS,
        attributes=_ALLOWED_ATTRS,
        protocols=["http", "https", "mailto"],
        strip=True,
    )


# ── Slug helpers ───────────────────────────────────────────────────────────────
_SUFFIXES = {"report", "bulletin", "summary"}


def slugify(stem: str) -> str:
    """Convert a filename stem to a URL-safe slug.

    lowercase; all separators → '-'; duplicate tokens collapsed;
    trailing report/bulletin/summary suffix removed.
    Examples: "Colombia_Colombia conflict_report" → "colombia-conflict"
              "2026-W31_bulletin" → "2026-w31"
    """
    s = re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-")
    parts = [p for p in s.split("-") if p]
    if parts and parts[-1] in _SUFFIXES:
        parts.pop()
    out = []
    for p in parts:
        if not out or out[-1] != p:
            out.append(p)
    return "-".join(out)


def safe_country_filename(name: str) -> str:
    """Mirror of sitrep.utils.safe_filename — alphanumeric/_/- only."""
    return re.sub(r"[^a-zA-Z0-9_\-]", "_", name)


def _slugify_bulletin_filename(filename: str) -> str:
    return slugify(filename.rsplit(".", 1)[0])


def _bulletin_slug_map() -> dict[str, str]:
    """slug → filename for all bulletins. First-wins on collision."""
    from sitrep.weekly_bulletin import list_bulletins

    m: dict[str, str] = {}
    for b in list_bulletins():
        slug = _slugify_bulletin_filename(b["filename"])
        m.setdefault(slug, b["filename"])
    return m


def _country_slug_map() -> dict[str, str]:
    """slug → filename for all country summaries.

    Collisions are NOT silently resolved: the route 404s on a collided slug
    instead of picking one (D12). The map keeps first-wins; ambiguity is
    detectable because list_country_summaries yields unique countries.
    """
    from sitrep.country_summary import list_country_summaries

    m: dict[str, str] = {}
    for c in list_country_summaries():
        country = c.get("country", "")
        if not country:
            continue
        slug = slugify(country.replace(" ", "_"))
        m.setdefault(slug, f"{safe_country_filename(country)}.json")
    return m


def _sitrep_report_files() -> list[tuple[str, str]]:
    """[(filename, slug)] for real report JSONs, test artifacts excluded.

    Rule (D8): exclude stems containing '_test' or 'test_' only.
    8-hex-filtered reports (e.g. Syria_..._654573c0) are legit filtered
    runs and stay — they are exactly the content this surface exists for.
    """
    out = []
    if not OUTPUT_REPORTS_DIR.exists():
        return out
    for f in sorted(
        OUTPUT_REPORTS_DIR.glob("*report.json"),
        key=lambda x: x.stat().st_mtime,
        reverse=True,
    ):
        stem = f.stem
        if "_test" in stem or "test_" in stem:
            continue
        out.append((f.name, slugify(stem)))
    return out


def _country_sitrep_filename(country: str) -> str:
    """Return the newest SITREP filename whose stable prefix is the country."""
    names = [country, _CRISIS_ALIASES.get(country, country)]
    prefixes = {safe_country_filename(name).strip("_").lower() for name in names if name}
    for filename, _slug in _sitrep_report_files():
        stem = filename.rsplit(".", 1)[0].lower()
        if any(stem == prefix or stem.startswith(f"{prefix}_") for prefix in prefixes):
            return filename
    return ""


# ── Per-IP rate cap (D13) ─────────────────────────────────────────────────────
_seo_rate_lock = threading.Lock()
_seo_rate_counts: dict[str, list[float]] = {}  # ip → [window_start, hits]


def _seo_rate_allowed(ip: str, user_agent: str) -> bool:
    """Per-IP cap for SEO routes; crawlers (and missing UA) are exempt."""
    if _is_bot_user_agent(user_agent):
        return True
    now = time.time()
    with _seo_rate_lock:
        entry = _seo_rate_counts.get(ip)
        if not entry or now - entry[0] > SEO_RATE_WINDOW_SECONDS:
            entry = [now, 0]
            _seo_rate_counts[ip] = entry
        entry[1] += 1
        if entry[1] > SEO_RATE_LIMIT_PER_MIN:
            return False
        if len(_seo_rate_counts) > 5000:
            stale = [k for k, v in _seo_rate_counts.items() if now - v[0] > SEO_RATE_WINDOW_SECONDS]
            for k in stale:
                del _seo_rate_counts[k]
        return True


def _seo_rate_guard():
    """before_request for SEO routes: 429 when a real visitor exceeds the cap."""
    if not _seo_rate_allowed(request.remote_addr or "", request.headers.get("User-Agent", "")):
        abort(429)


seo_bp.before_request(_seo_rate_guard)


# ── Render caches (D13) ───────────────────────────────────────────────────────
_bulletin_cache: dict[str, tuple[float, str]] = {}
_sitemap_cache: dict[str, tuple[float, str]] = {}
_llms_cache: dict[str, tuple[float, str]] = {}
_BULLETIN_CACHE_TTL = 300
_SITEMAP_CACHE_TTL = 3600


def _cached(key: str, cache: dict, ttl: int, builder) -> str:
    now = time.time()
    hit = cache.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    rendered = builder()
    cache[key] = (now, rendered)
    return rendered


# ── Render helpers ─────────────────────────────────────────────────────────────
def _active_adsense_config() -> tuple[str, str]:
    from config import GOOGLE_ADSENSE_CLIENT, GOOGLE_ADSENSE_CMP_READY, GOOGLE_ADSENSE_SLOT_ID

    if not GOOGLE_ADSENSE_CMP_READY:
        return "", ""
    if not re.fullmatch(r"ca-pub-\d+", GOOGLE_ADSENSE_CLIENT):
        return "", ""
    if not re.fullmatch(r"\d+", GOOGLE_ADSENSE_SLOT_ID):
        return "", ""
    return GOOGLE_ADSENSE_CLIENT, GOOGLE_ADSENSE_SLOT_ID


def _adsense_head_client() -> str:
    """Normalized client ID for the verification snippet — format-checked only.

    The snippet renders with the client ID alone (before a slot exists or a
    CMP is configured — it shows no ads by itself), so the AdSense site
    crawler can verify ownership. Slot markup keeps the full client+slot+CMP
    gate via _active_adsense_config().
    """
    from config import GOOGLE_ADSENSE_CLIENT

    return GOOGLE_ADSENSE_CLIENT if re.fullmatch(r"ca-pub-\d+", GOOGLE_ADSENSE_CLIENT) else ""


def _render_detail(
    title: str,
    description: str,
    path: str,
    body_html: str,
    json_ld: dict,
    *,
    page_heading: str | None = None,
) -> str:
    from config import GOOGLE_ANALYTICS_ID

    adsense_client, adsense_slot = _active_adsense_config()

    return render_template(
        "seo_detail.html",
        page_title=title,
        page_heading=page_heading or title,
        page_description=description,
        canonical=f"{SITE_URL}/{path}",
        site_url=SITE_URL,
        body_html=body_html,
        json_ld=json.dumps(json_ld, ensure_ascii=False),
        analytics_id=GOOGLE_ANALYTICS_ID,
        adsense_client=adsense_client,
        adsense_slot=adsense_slot,
        adsense_head_client=_adsense_head_client(),
        active_section=_publication_section(path),
        content_kind=_publication_kind(path),
    )


def _render_list(title: str, description: str, items: list[dict], path: str) -> str:
    from config import GOOGLE_ANALYTICS_ID

    adsense_client, adsense_slot = _active_adsense_config()

    return render_template(
        "seo_list.html",
        page_title=title,
        page_description=description,
        canonical=f"{SITE_URL}/{path}",
        site_url=SITE_URL,
        items=items,
        analytics_id=GOOGLE_ANALYTICS_ID,
        adsense_client=adsense_client,
        adsense_slot=adsense_slot,
        adsense_head_client=_adsense_head_client(),
        active_section=_publication_section(path),
    )


def _publication_section(path: str) -> str:
    if path.startswith("bulletin"):
        return "bulletins"
    if path.startswith("sitrep"):
        return "sitreps"
    if path.startswith("countr"):
        return "countries"
    return ""


def _publication_kind(path: str) -> str:
    if path.startswith("demo"):
        return "Live product sample"
    if path.startswith("bulletin"):
        return "Weekly bulletin"
    if path.startswith("sitrep"):
        return "Situation report"
    if path.startswith("countr"):
        return "Country intelligence"
    return "Humanitarian intelligence"


def _human_date(value: str) -> str:
    try:
        day = _date.fromisoformat(str(value)[:10])
        return f"{day.day} {calendar.month_name[day.month]} {day.year}"
    except (ValueError, TypeError):
        return str(value)


def _text_excerpt(value: str, limit: int = 220) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rsplit(" ", 1)[0] + "…"


def _count_label(count: int, singular: str, plural: str | None = None) -> str:
    return f"{count} {singular if count == 1 else (plural or singular + 's')}"


def _sitrep_sources(report: dict) -> list[dict]:
    sources = report.get("narrative_sources") or {}
    if not isinstance(sources, dict):
        return []
    items = []
    for key, value in sources.items():
        if not str(key).isdigit() or not isinstance(value, dict):
            continue
        url = str(value.get("url") or "").strip()
        if not re.fullmatch(r"https?://[^\s]+", url):
            continue
        title = str(value.get("title") or f"Source {key}").strip()
        items.append({"index": int(key), "title": title, "url": url})
    return sorted(items, key=lambda item: item["index"])


def _sitrep_title(report: dict, filename: str) -> str:
    hdx_data = report.get("hdx_data") or {}
    country = str(hdx_data.get("country") or "").strip() if isinstance(hdx_data, dict) else ""
    raw = str(report.get("title") or report.get("file_name") or filename.rsplit(".", 1)[0])
    raw = re.sub(r"_[0-9a-f]{8}(?=_|$)", "", raw, flags=re.IGNORECASE)
    raw = re.sub(r"[_-]+", " ", raw)
    raw = re.sub(r"\breport\b", "", raw, flags=re.IGNORECASE)
    tokens = []
    for token in raw.split():
        if not tokens or tokens[-1].lower() != token.lower():
            tokens.append(token)
    for width in range(len(tokens) // 2, 0, -1):
        first = [token.lower() for token in tokens[:width]]
        second = [token.lower() for token in tokens[width : width * 2]]
        if first == second:
            tokens = tokens[:width] + tokens[width * 2 :]
            break
    label = " ".join(tokens).strip()
    if country and label.lower() == country.lower():
        label = country
    label = label or country or "Humanitarian"
    small_words = {"and", "for", "in", "of", "on", "the", "to"}
    display_tokens = []
    for index, token in enumerate(label.split()):
        if token.isupper():
            display_tokens.append(token)
        elif index and token.lower() in small_words:
            display_tokens.append(token.lower())
        else:
            display_tokens.append(token[:1].upper() + token[1:])
    display_label = " ".join(display_tokens)
    return f"{display_label} Situation Report"


def _link_sitrep_citations(narrative: str, sources: list[dict]) -> str:
    available = {item["index"] for item in sources}
    sanitized = _sanitize_html(narrative)

    def replace(match: re.Match) -> str:
        index = int(match.group(1))
        if index not in available:
            return match.group(0)
        return f'<a class="citation-ref" href="#source-{index}" aria-label="Source {index}">[{index}]</a>'

    return re.sub(r"\[(\d+)\]", replace, sanitized)


# =============================================================================
# ROUTES - Solutions (campaign and high-intent organic landing pages)
# =============================================================================

_SOLUTION_PAGES = {
    "sitrep": {
        "product_name": "Sightline SITREP",
        "page_title": "Humanitarian Situation Report Software",
        "page_description": (
            "Create cited humanitarian situation reports from trusted sources with a guided, reviewable workflow."
        ),
        "headline": "Build cited SITREPs.",
        "subtext": "Build cited reports from trusted humanitarian sources, structured for review and export.",
        "primary_label": "Create a SITREP",
        "primary_url": "/app#sitrep",
        "primary_event": "create_sitrep",
        "secondary_label": "View crisis data",
        "secondary_url": "/crisis",
        "hero_alt": "Sightline signal across a humanitarian data map",
        "proof_points": [
            "Source-linked findings",
            "Explicit coverage dates",
            "Human review before use",
            "Structured export",
        ],
        "workflow_title": "From source material to reviewed report",
        "workflow": [
            {
                "title": "Collect",
                "body": "Bring ReliefWeb reports, HDX data, alerts, weather and economic context into one evidence layer.",
            },
            {
                "title": "Structure",
                "body": "Turn selected evidence into report sections, findings and a cited narrative through a guided pipeline.",
            },
            {
                "title": "Review",
                "body": "Inspect sources, dates and generated sections before the report is used or shared.",
            },
            {
                "title": "Export",
                "body": "Produce a structured situation report for team review and operational use.",
            },
        ],
        "use_title": "Designed for time-critical secondary analysis",
        "use_body": (
            "Sightline helps humanitarian analysts assemble scattered source material into a transparent draft. "
            "It keeps evidence visible so teams can review conclusions instead of trusting an unexplained output."
        ),
        "use_points": [
            "Country and crisis evidence remains linked to its source.",
            "Report coverage dates are visible throughout the public data surface.",
            "Missing source data is shown as unavailable instead of being invented.",
        ],
        "boundary_title": "Decision support with clear boundaries",
        "boundary_body": (
            "Sightline supports research and report preparation. It is not an official warning service, "
            "and it does not replace field assessment, coordination mechanisms or professional judgment."
        ),
        "faqs": [
            {
                "question": "Which sources can support a SITREP?",
                "answer": (
                    "Sightline can combine ReliefWeb reports with available HDX, GDACS, weather and economic context. "
                    "The exact evidence depends on source coverage for the selected country and period."
                ),
            },
            {
                "question": "Can teams review the generated report?",
                "answer": (
                    "Yes. The workflow is designed for source inspection and human review before operational use or export."
                ),
            },
        ],
    },
    "proposal": {
        "product_name": "Sightline Proposal Studio",
        "page_title": "Humanitarian Proposal Writing Software",
        "page_description": (
            "Draft donor-ready humanitarian proposals with guided structure, evidence support, quality checks and export."
        ),
        "headline": "Build donor-ready proposals.",
        "subtext": "Draft donor-ready proposals with evidence support, quality checks and structured export.",
        "primary_label": "Open Proposal Studio",
        "primary_url": "/proposal",
        "primary_event": "open_proposal",
        "secondary_label": "View crisis data",
        "secondary_url": "/crisis",
        "hero_alt": "Sightline signal across a humanitarian data map",
        "proof_points": [
            "ECHO, USAID/BHA and OCHA CBPF structures",
            "SMART indicator review",
            "Cross-section consistency checks",
            "PDF and Markdown export",
        ],
        "workflow_title": "Move from call requirements to a coherent draft",
        "workflow": [
            {
                "title": "Frame",
                "body": "Start with the donor, call requirements, response context and the problem the intervention must address.",
            },
            {
                "title": "Draft",
                "body": "Develop the proposal through a guided sequence that keeps objectives, activities and indicators connected.",
            },
            {
                "title": "Check",
                "body": "Review SMART indicators, source quality, completeness and consistency across proposal sections.",
            },
            {
                "title": "Export",
                "body": "Prepare a reviewable PDF or Markdown output for the team and the next approval stage.",
            },
        ],
        "use_title": "Built for proposal teams that need traceability",
        "use_body": (
            "Proposal Studio connects programme logic, evidence and donor structure in one workflow. "
            "Quality checks help teams find weak sections before a draft reaches internal review."
        ),
        "use_points": [
            "Objectives, activities and indicators stay connected across sections.",
            "Evidence can be carried forward from Sightline crisis intelligence.",
            "Quality feedback remains review guidance, not an automatic approval decision.",
        ],
        "boundary_title": "A drafting system, not a funding guarantee",
        "boundary_body": (
            "Proposal Studio supports preparation and review. Donor eligibility, compliance, budget approval "
            "and final submission remain the responsibility of the applicant organization."
        ),
        "faqs": [
            {
                "question": "Which donor structures are supported?",
                "answer": (
                    "The current workflow supports proposal structures for ECHO HIP, USAID/BHA and OCHA CBPF use cases."
                ),
            },
            {
                "question": "Does Proposal Studio submit an application?",
                "answer": (
                    "No. It supports drafting, checking and export. Your organization retains review, approval and submission responsibility."
                ),
            },
        ],
    },
}


@seo_bp.route("/solutions/<slug>")
def solution_landing(slug: str):
    page = _SOLUTION_PAGES.get(slug)
    if not page:
        abort(404)

    from config import GOOGLE_ANALYTICS_ID

    canonical = f"{SITE_URL}/solutions/{slug}"
    json_ld = {
        "@context": "https://schema.org",
        "@graph": [
            {
                "@type": "SoftwareApplication",
                "name": page["product_name"],
                "applicationCategory": "BusinessApplication",
                "operatingSystem": "Web",
                "url": canonical,
                "description": page["page_description"],
                "featureList": page["proof_points"],
                "publisher": {"@type": "Organization", "name": "Sightline"},
            },
            {
                "@type": "FAQPage",
                "mainEntity": [
                    {
                        "@type": "Question",
                        "name": item["question"],
                        "acceptedAnswer": {"@type": "Answer", "text": item["answer"]},
                    }
                    for item in page["faqs"]
                ],
            },
        ],
    }
    record_page_view(f"/solutions/{slug}", request.headers.get("User-Agent", ""))
    return render_template(
        "solution_landing.html",
        page=page,
        solution_slug=slug,
        canonical=canonical,
        site_url=SITE_URL,
        analytics_id=GOOGLE_ANALYTICS_ID,
        json_ld=json.dumps(json_ld, ensure_ascii=False),
    )


# =============================================================================
# ROUTES — Bulletins
# =============================================================================


@seo_bp.route("/bulletins")
def bulletin_list():
    """List of all weekly bulletins (HTML)."""
    from sitrep.weekly_bulletin import list_bulletins

    record_page_view("/bulletins", request.headers.get("User-Agent", ""))
    items = [
        {
            "url": f"/bulletin/{_slugify_bulletin_filename(b['filename'])}",
            "title": b.get("week_label") or b["filename"],
            "eyebrow": "Weekly bulletin",
            "subtitle": f"{b.get('week_start', '')} to {b.get('week_end', '')}",
            "summary": (
                f"A sourced weekly briefing covering "
                f"{_count_label(b.get('countries_affected', 0), 'country', 'countries')} "
                f"and {_count_label(b.get('crises_count', 0), 'priority crisis', 'priority crises')}."
            ),
            "metrics": [
                _count_label(b.get("total_reports", 0), "report"),
                _count_label(b.get("countries_affected", 0), "country", "countries"),
            ],
        }
        for b in list_bulletins()
    ]
    return _render_list(
        "Weekly Humanitarian Bulletins",
        "Weekly humanitarian situation bulletins generated by Sightline from ReliefWeb, HDX and GDACS.",
        items,
        "bulletins",
    )


@seo_bp.route("/sitreps")
def sitrep_list():
    """Public archive of generated situation reports and their sources."""
    record_page_view("/sitreps", request.headers.get("User-Agent", ""))
    items = []
    for filename, slug in _sitrep_report_files():
        try:
            with open(OUTPUT_REPORTS_DIR / filename, encoding="utf-8") as fh:
                report = json.load(fh)
        except Exception:
            continue
        sources = _sitrep_sources(report)
        themes = report.get("themes") or []
        items.append(
            {
                "url": f"/sitrep/{slug}",
                "title": _sitrep_title(report, filename),
                "eyebrow": "Situation report",
                "subtitle": _lastmod(OUTPUT_REPORTS_DIR / filename),
                "summary": _text_excerpt(report.get("summary") or "A sourced humanitarian situation report."),
                "metrics": [_count_label(len(sources), "source"), _count_label(len(themes), "theme")],
            }
        )
    return _render_list(
        "Humanitarian Situation Reports",
        "Evidence-led SITREPs with traceable citations, operational findings and direct links to source material.",
        items,
        "sitreps",
    )


def _deep_dives_for_week(trimmed: dict) -> list[tuple[str, dict]]:
    """Deep dives for the bulletin's coverage week, read from disk at render.

    Coverage week is derived from week_start; the file convention matches
    generate_deep_dives.py ({ISO-week}/{Safe_Country}.json). Malformed or
    missing files are skipped silently — deep dives never break the page.
    """
    import json as _json

    from sitrep.utils import safe_filename

    week_start = str(trimmed.get("week_start") or "")[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", week_start):
        return []
    try:
        from datetime import date as _date

        monday = _date.fromisoformat(week_start)
        year, week, _ = monday.isocalendar()
    except ValueError:
        return []
    week_dir = _deep_dives_root() / f"{year}-W{week:02d}"
    if not week_dir.is_dir():
        return []
    dives: list[tuple[str, dict]] = []
    for crisis in trimmed.get("crises") or []:
        country = str(crisis.get("country") or "").strip()
        if not country or country.strip().lower() in ("world", "global"):
            continue
        path = week_dir / f"{safe_filename(country)}.json"
        if not path.exists():
            continue
        try:
            dive = _json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(dive, dict) and str(dive.get("headline") or "").strip():
            dives.append((country, dive))
    return dives


@seo_bp.route("/bulletin/<slug>")
def bulletin_detail(slug: str):
    from blueprints.public_bp import _trim_bulletin_for_preview
    from sitrep.weekly_bulletin import get_bulletin

    def _render() -> str:
        filename = _bulletin_slug_map().get(slug)
        if not filename and slug != slug.lower() and _bulletin_slug_map().get(slug.lower()):
            return redirect(f"/bulletin/{slug.lower()}")
        if not filename:
            abort(404)
        bulletin = get_bulletin(filename)
        if bulletin is None:
            abort(404)
        trimmed = _trim_bulletin_for_preview(bulletin)
        title = trimmed.get("week_label") or filename
        sections = []
        if trimmed.get("global_overview"):
            sections.append(
                '<section class="bulletin-overview"><p class="section-label">Weekly analysis</p>'
                f"<h2>Global overview</h2><p>{_sanitize_html(trimmed['global_overview'])}</p></section>"
            )
        crises = trimmed.get("crises", [])
        if crises:
            crisis_items = []
            for crisis in crises:
                c_title = _sanitize_html(crisis.get("headline", "Crisis"))
                c_summary = _sanitize_html(crisis.get("summary", ""))
                crisis_items.append(f'<article class="bulletin-crisis"><h3>{c_title}</h3><p>{c_summary}</p></article>')
            sections.append(
                '<section class="bulletin-crises"><p class="section-label">Country monitoring</p>'
                f"<h2>Priority crises</h2>{''.join(crisis_items)}</section>"
            )
        # Weekly deep dives (Tier C): read directly from output/deep_dives/
        # at render time — no bulletin JSON field (ordering deadlock, D10).
        dives = _deep_dives_for_week(trimmed)
        if dives:
            dive_items = []
            for country, dive in dives:
                what_changed = str(dive.get("what_changed") or "")
                dive_items.append(
                    '<article class="crisis-digest-field">'
                    f'<span class="crisis-digest-label">{_sanitize_html(country)}</span>'
                    f'<p class="crisis-digest-dive-headline">{_sanitize_html(str(dive.get("headline") or ""))}</p>'
                    f"<p>{_sanitize_html(what_changed)}</p></article>"
                )
            joined_dives = "".join(dive_items)
            sections.append(
                '<section class="bulletin-deep-dives crisis-digest"><p class="section-label">Deep dives</p>'
                f'<h2>Weekly deep dives</h2><div class="crisis-digest-grid">{joined_dives}</div></section>'
            )
        json_ld = {
            "@context": "https://schema.org",
            "@type": "Article",
            "headline": title,
            "datePublished": trimmed.get("generated_at", ""),
            "dateModified": trimmed.get("generated_at", ""),
            "description": f"Weekly humanitarian bulletin: {trimmed.get('week_label') or title}.",
            "mainEntityOfPage": f"{SITE_URL}/bulletin/{slug}",
            "author": {"@type": "Organization", "name": "Sightline"},
            "publisher": {"@type": "Organization", "name": "Sightline"},
            "image": f"{SITE_URL}/static/logo-signal-horizon.png",
        }
        return _render_detail(
            title,
            "Weekly humanitarian analysis, crisis signals and priority developments.",
            f"bulletin/{slug}",
            "".join(sections),
            json_ld,
        )

    return _cached(f"bulletin:{slug}", _bulletin_cache, _BULLETIN_CACHE_TTL, _render)


# =============================================================================
# ROUTES — Countries
# =============================================================================


@seo_bp.route("/countries")
def country_list():
    from sitrep.country_summary import list_country_summaries

    record_page_view("/countries", request.headers.get("User-Agent", ""))
    items = []
    for c in list_country_summaries():
        country = c.get("country", "")
        if not country:
            continue
        items.append(
            {
                "url": f"/country/{slugify(safe_country_filename(country))}",
                "title": country,
                "subtitle": f"{c.get('severity', '')} · {c.get('report_count', 0)} reports",
            }
        )
    return _render_list(
        "Country Intelligence Summaries",
        "Humanitarian intelligence cards per country: severity, reports, themes, HDX figures.",
        items,
        "countries",
    )


@seo_bp.route("/country/<slug>")
def country_detail(slug: str):
    """Full country card rendered server-side (D10: map endpoint already public)."""
    from sitrep.country_summary import get_country_summary

    filename = _country_slug_map().get(slug)
    if not filename:
        abort(404)
    summary = get_country_summary(filename[:-5])  # strip ".json"
    if summary is None:
        abort(404)
    record_page_view(f"/country/{slug}", request.headers.get("User-Agent", ""))
    country = summary.get("country", slug)
    sections = []
    headline = _sanitize_html(summary.get("headline", ""))
    if headline:
        sections.append(f"<h2>Headline</h2><p>{headline}</p>")
    narrative = _sanitize_html(summary.get("narrative") or "")
    if narrative:
        sections.append(f"<h2>Narrative</h2><p>{narrative}</p>")
    themes = summary.get("top_themes") or []
    if themes:
        chips = "".join(f"<li>{_sanitize_html(str(t))}</li>" for t in themes)
        sections.append(f"<h2>Top Themes</h2><ul>{chips}</ul>")
    alerts = summary.get("gdacs_alerts") or []
    for alert in alerts:
        alert_title = _sanitize_html(str(alert.get("title", "Alert")))
        sections.append(f"<h3>{alert_title}</h3>")
    json_ld = {
        "@context": "https://schema.org",
        "@type": "Dataset",
        "name": f"{country}: Humanitarian Intelligence Summary",
        "description": f"Aggregated humanitarian indicators for {country}",
        "url": f"{SITE_URL}/country/{slug}",
    }
    return _render_detail(
        f"{country}: Country Intelligence",
        f"Humanitarian situation summary for {country}: severity, reports, themes.",
        f"country/{slug}",
        "".join(sections),
        json_ld,
        page_heading=country,
    )


# =============================================================================
# ROUTES — SITREP reports
# =============================================================================


@seo_bp.route("/sitrep/<slug>")
def sitrep_detail(slug: str):
    """JSON-rendered SITREP page (no markdown dependency — D2)."""
    files = _sitrep_report_files()
    match = [f for f in files if f[1] == slug]
    if not match:
        abort(404)
    filename = match[0][0]
    try:
        with open(OUTPUT_REPORTS_DIR / filename, encoding="utf-8") as fh:
            report = json.load(fh)
    except Exception:
        abort(404)
    record_page_view(f"/sitrep/{slug}", request.headers.get("User-Agent", ""))
    title = _sitrep_title(report, filename)
    sources = _sitrep_sources(report)
    narrative_raw = report.get("narrative_html") or report.get("narrative") or ""
    narrative = _link_sitrep_citations(narrative_raw, sources)
    if not narrative and report.get("summary"):
        narrative = f"<h2>Executive overview</h2><p>{_sanitize_html(report['summary'])}</p>"
    sections = narrative if narrative else "<p>No narrative available.</p>"
    if sources:
        source_items = "".join(
            (
                f'<li id="source-{source["index"]}"><span>{source["index"]:02d}</span>'
                f'<a href="{html.escape(source["url"], quote=True)}" target="_blank" '
                f'rel="noopener noreferrer">{html.escape(source["title"])}</a></li>'
            )
            for source in sources
        )
        sections += (
            '<section class="source-register" aria-labelledby="source-register-title">'
            f'<div class="source-register-head"><p>Evidence register</p><h2 id="source-register-title">Sources</h2>'
            f"<span>{len(sources)} verified links</span></div><ol>{source_items}</ol></section>"
        )
    generated_at = report.get("generated_at") or report.get("date", "")
    json_ld = {
        "@context": "https://schema.org",
        "@type": "Article",
        "headline": title,
        "datePublished": generated_at if generated_at else None,
        "description": f"Humanitarian situation report: {title}.",
        "mainEntityOfPage": f"{SITE_URL}/sitrep/{slug}",
        "author": {"@type": "Organization", "name": "Sightline"},
        "publisher": {"@type": "Organization", "name": "Sightline"},
        "image": f"{SITE_URL}/static/logo-signal-horizon.png",
        "citation": [source["url"] for source in sources],
    }
    json_ld = {k: v for k, v in json_ld.items() if v is not None}
    return _render_detail(
        title,
        "Evidence-led situation report with traceable sources and operational findings.",
        f"sitrep/{slug}",
        sections,
        json_ld,
    )


@seo_bp.route("/demo")
def demo_sample():
    """Public, auth-free SITREP sample built from a real generated report."""
    record_page_view("/demo", request.headers.get("User-Agent", ""))
    files = _sitrep_report_files()
    report = None
    if files:
        try:
            latest = max(files, key=lambda item: (OUTPUT_REPORTS_DIR / item[0]).stat().st_mtime)
            with open(OUTPUT_REPORTS_DIR / latest[0], encoding="utf-8") as fh:
                report = json.load(fh)
        except Exception:
            report = None

    if report:
        title = _sitrep_title(report, latest[0])
        sources = _sitrep_sources(report)
        narrative = report.get("narrative_html") or report.get("narrative") or ""
        narrative = _link_sitrep_citations(narrative, sources)
        if not narrative and report.get("summary"):
            narrative = f"<h2>Executive overview</h2><p>{_sanitize_html(report['summary'])}</p>"
        if sources:
            source_items = "".join(
                (
                    f'<li><a href="{html.escape(source["url"], quote=True)}" target="_blank" '
                    f'rel="noopener noreferrer">{html.escape(source["title"])}</a></li>'
                )
                for source in sources
            )
            narrative += f'<h2>Source register</h2><ol class="demo-sources">{source_items}</ol>'
        description = f"A real, dated Sightline SITREP sample: {title}."
    else:
        title = "See a live Sightline SITREP"
        description = "A sample of how Sightline turns ReliefWeb and HDX data into a cited situation report."
        narrative = (
            "<h2>From source material to a cited SITREP</h2>"
            "<p>Sightline ingests trusted humanitarian reports, clusters the evidence, retrieves the "
            "relevant passages and writes a structured situation report with traceable citations.</p>"
        )

    lead_form = render_template(
        "partials/lead_form.html",
        source="demo",
        event="demo_request",
        button="Request a 15-min demo",
    )
    body = (
        "<div data-public-sample hidden></div>"
        '<div class="demo-intro">'
        '<p class="demo-kicker">Live product sample · no login</p>'
        '<p class="article-lede">This is a real generated SITREP, not a marketing mockup. '
        "Read the cited evidence, then request the same workflow for your own context.</p>"
        '<ul class="demo-meta">'
        "<li>Real dated report</li><li>Source register</li><li>No signup to read</li>"
        "</ul>"
        "</div>"
        f'<div class="demo-sample">{narrative}</div>'
        '<section class="demo-lead-card" aria-labelledby="demo-lead-title">'
        '<h2 id="demo-lead-title">Want this for your country or operation?</h2>'
        "<p>Tell us where you work and we will send a short walkthrough plus a sample for your context.</p>"
        f"{lead_form}"
        "</section>"
    )
    json_ld = {
        "@context": "https://schema.org",
        "@type": "Article",
        "headline": title,
        "description": description,
        "mainEntityOfPage": f"{SITE_URL}/demo",
        "author": {"@type": "Organization", "name": "Sightline"},
        "publisher": {"@type": "Organization", "name": "Sightline"},
    }
    return _render_detail(
        title,
        description,
        "demo",
        body,
        json_ld,
    )


@seo_bp.route("/newsletter/confirm/<token>")
def newsletter_confirm(token: str):
    from growth import newsletter

    result = newsletter.confirm(token)
    if result:
        newsletter.send_welcome(result.get("email", ""), result.get("token", ""), result.get("name", ""))
    record_page_view("/newsletter/confirm", request.headers.get("User-Agent", ""))
    return render_template(
        "newsletter_result.html",
        page_title="Subscription confirmed" if result else "Confirmation link expired",
        heading="You are in." if result else "This link is no longer valid.",
        message=(
            "Your Sightline weekly signal subscription is confirmed. The next brief will land in your inbox."
            if result
            else "The confirmation link may have expired. You can request a fresh one from the site footer."
        ),
        result_ok=bool(result),
        site_url=SITE_URL,
    )


@seo_bp.route("/newsletter/unsubscribe/<token>")
def newsletter_unsubscribe(token: str):
    from growth import newsletter

    result = newsletter.unsubscribe(token)
    record_page_view("/newsletter/unsubscribe", request.headers.get("User-Agent", ""))
    return render_template(
        "newsletter_result.html",
        page_title="Unsubscribed" if result else "Unsubscribe link expired",
        heading="You are unsubscribed." if result else "This link is no longer valid.",
        message=(
            "You will no longer receive the Sightline weekly signal. You can re-subscribe from the site footer anytime."
            if result
            else "The unsubscribe link may have expired."
        ),
        result_ok=bool(result),
        site_url=SITE_URL,
    )


# =============================================================================
# ROUTES — Crisis (Programmatic per-country pages, P2 real-data gate)
# =============================================================================

_CRISIS_PUBLISH_MIN_REPORTS = 3

# Country name variants → canonical English name for slug consistency
# (mirrors the alias table in public_bp.api_map_countries).
_CRISIS_ALIASES = {
    "Syrian Arab Republic": "Syria",
    "Türkiye": "Turkey",
    "Iran (Islamic Republic of)": "Iran",
    "Democratic Republic of the Congo": "DR Congo",
    "occupied Palestinian territory": "Palestine",
}


def _crisis_slug(country: str) -> str:
    """Stable URL slug for a country (English canonical name → hyphenated)."""
    name = _CRISIS_ALIASES.get(country, country)
    return slugify(name.replace(" ", "_"))


def _has_live_crisis_alert(entry: dict) -> bool:
    return any(
        str(alert.get("alert_level", "")).lower() in ("orange", "red")
        for alert in (entry.get("gdacs_alerts") or [])
        if isinstance(alert, dict)
    )


def _is_crisis_publishable(entry: dict) -> bool:
    """Require traceable report evidence, with live alerts as an override."""
    if _has_live_crisis_alert(entry):
        return True
    if int(entry.get("report_count") or 0) < _CRISIS_PUBLISH_MIN_REPORTS:
        return False

    primary_count = entry.get("primary_report_count")
    if primary_count is not None and int(primary_count or 0) < 1:
        return False

    has_report_link = any(
        str(report.get("title") or "").strip() and str(report.get("url") or "").startswith(("https://", "http://"))
        for report in (entry.get("recent_reports") or [])
        if isinstance(report, dict)
    )
    has_named_source = any(
        str(source.get("name") or "").strip() for source in (entry.get("top_sources") or []) if isinstance(source, dict)
    )
    return has_report_link and has_named_source


def _crisis_entry_lastmod(entry: dict) -> str:
    """Use the source coverage date instead of pretending every page changed today."""
    candidates = [
        (entry.get("data_freshness") or {}).get("coverage_through"),
        (entry.get("date_range") or {}).get("max_date"),
        entry.get("last_updated"),
    ]
    for candidate in candidates:
        value = str(candidate or "")[:10]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return value
    return time.strftime("%Y-%m-%d")


def _crisis_digest_entry(entry: dict) -> dict | None:
    """Newest digest (≤3 days old) for a crisis-page country, via the loader (D5).

    Returns the validated digest dict or None. All fields are LLM-derived —
    callers MUST sanitize every rendered value with _sanitize_html().
    """
    from sitrep.daily_digest import newest_digest

    country = str(entry.get("country") or "")
    if not country:
        return None
    try:
        return newest_digest(country)
    except Exception:
        logger.warning("Digest lookup failed for %s", country, exc_info=True)
        return None


def _crisis_digest_lastmod(slug: str) -> str:
    """Digest coverage date for a crisis slug — a legitimate lastmod candidate
    because the page genuinely changes when its latest digest changes (D12)."""
    from sitrep.daily_digest import cached_published_dates
    from sitrep.utils import safe_filename

    # Reverse slug lookup over crisis data entries (slug → country name).
    country = ""
    for entry in _crisis_country_data():
        if _crisis_slug(str(entry.get("country") or "")) == slug:
            country = str(entry.get("country") or "")
            break
    if not country:
        return ""
    fname = f"{safe_filename(country)}.json"
    for date_str in cached_published_dates():
        if (_digest_root() / date_str / fname).exists():
            return date_str
    return ""


def _digest_root():
    """Digest storage root — resolved lazily so tests can monkeypatch it."""
    from sitrep.daily_digest import DIGEST_ROOT

    return DIGEST_ROOT


def _deep_dives_root():
    """Deep-dive storage root — resolved lazily so tests can monkeypatch it."""
    from scripts.generate_deep_dives import DEEP_DIVES_DIR

    return DEEP_DIVES_DIR


def _crisis_country_data() -> list[dict]:
    """Country data for /crisis pages — reuses the public map endpoint so the
    data shape and caching stay in one place (no ChromaDB access here)."""
    from blueprints.public_bp import api_map_countries

    try:
        result = api_map_countries()
        resp = result[0] if isinstance(result, tuple) else result
        data = resp.get_json()
    except Exception:
        return []
    return data if isinstance(data, list) else []


def _crisis_page(slug: str, allow_noindex: bool = False):
    """Build a /crisis/<slug> SSR page. Returns (html, status) — 404 when the
    country is unknown; noindex only when below the evidence gate (and the
    route explicitly opts in, so crawlers only see the meta tag on thin pages,
    never on the real ones)."""

    data = _crisis_country_data()
    entry = next((c for c in data if _crisis_slug(c.get("country", "")) == slug), None)
    if entry is None:
        abort(404)
    country = entry.get("country", "")
    count = entry.get("report_count", 0) or 0

    # Live GDACS alerts for this country (from the same cached payload)
    gdacs = entry.get("gdacs_alerts") or []
    by_level = {str(a.get("alert_level", "")).lower(): a for a in gdacs if isinstance(a, dict)}
    alert_levels = sorted(
        by_level, key=lambda lv: ["green", "orange", "red"].index(lv) if lv in ("green", "orange", "red") else 99
    )
    has_live_alert = any(lv in ("orange", "red") for lv in by_level)

    published = _is_crisis_publishable(entry)
    noindex = allow_noindex and not published

    map_url = f"/app?{urlencode({'country': country})}#crisis-map"
    sitrep_filename = _country_sitrep_filename(country) if entry.get("has_sitrep") else ""
    sitrep_params = {"country": country}
    if sitrep_filename:
        sitrep_params["report"] = sitrep_filename
    sitrep_url = f"/app?{urlencode(sitrep_params)}#sitrep"
    summary_url = f"/country/{slugify(safe_country_filename(country))}"

    # Hero badges: real data only (P2). Availability badges link directly
    # to the matching country context instead of a generic destination.
    badges = []
    if by_level:
        for lv in alert_levels:
            badge_cls = {"green": "crisis-badge-green", "orange": "crisis-badge-orange", "red": "crisis-badge-red"}.get(
                lv, "crisis-badge-neutral"
            )
            evt = by_level[lv].get("event_type", "")
            suffix = f" ({_sanitize_html(str(evt))})" if evt else ""
            badges.append(f'<span class="crisis-badge {badge_cls}">{lv.title()} alert{suffix}</span>')
    elif has_live_alert:
        badges.append('<span class="crisis-badge crisis-badge-red">Live alert</span>')
    if count:
        reports_target = "#recent-reports" if entry.get("recent_reports") else map_url
        badges.append(f'<a class="crisis-badge crisis-badge-blue" href="{reports_target}">{count} reports</a>')
    if entry.get("has_summary"):
        badges.append(f'<a class="crisis-badge crisis-badge-blue" href="{summary_url}">Country summary</a>')
    if entry.get("has_sitrep"):
        badges.append(f'<a class="crisis-badge crisis-badge-blue" href="{sitrep_url}">Sitrep available</a>')
    hero_badges = f'<div class="crisis-badges">{"".join(badges)}</div>' if badges else ""

    # Hero enrichment: the LLM digest headline is the primary summary (when a
    # fresh digest exists); the metadata headline degrades to a kicker chip so
    # the page never shows two competing headlines. Date lines collapse into ONE
    # meta line: coverage window + freshness + updated date.
    digest = _crisis_digest_entry(entry)
    headline = str(entry.get("headline") or "")
    narrative = str(entry.get("narrative") or "")
    digest_headline = str((digest or {}).get("headline") or "").strip()
    kicker_bits = []
    if digest_headline:
        headline = digest_headline  # the synthesis reads better than "N reports · theme"
    if count:
        kicker_bits.append(f"{count} reports")
    if entry.get("top_themes"):
        kicker_bits.append(str(entry["top_themes"][0]))
    kicker = " · ".join(kicker_bits)
    hero_extra = ""
    if kicker and not headline:
        hero_extra += f'<p class="crisis-kicker-line">{_sanitize_html(kicker)}</p>'
    if headline:
        hero_extra += f'<p class="crisis-headline">{_sanitize_html(headline)}</p>'
    if narrative:
        # Keep deterministic context alongside the digest headline.
        hero_extra += f'<p class="crisis-narrative">{_sanitize_html(narrative)}</p>'
    # Sections (real data only — P2; per-source failure → "Data pending" card)
    headlines = entry.get("top_themes") or []
    recent = entry.get("recent_reports") or []
    figures = entry.get("hdx_key_figures") or []
    as_of = _crisis_entry_lastmod(entry)
    if isinstance(as_of, str) and len(as_of) > 10:
        as_of = as_of[:10]

    # Hero meta line: ONE date line replacing the previous three stacked lines
    # (coverage window + data freshness + updated date).
    meta_bits = []
    dr = entry.get("date_range") or {}
    lo, hi = dr.get("min_date"), dr.get("max_date")
    if lo and hi:
        meta_bits.append(f"reports {str(lo)[5:]} to {str(hi)}")
    freshness = entry.get("data_freshness") or {}
    freshness_status = str(freshness.get("status") or "").strip().lower()
    if freshness_status and freshness_status != "unknown":
        meta_bits.append(f"{_sanitize_html(freshness_status)} data")
    meta_bits.append(f"updated {as_of}")
    hero_extra += f'<p class="crisis-asof">{" · ".join(meta_bits)}</p>'

    parts = []
    if gdacs:
        lis = []
        seen_alerts = set()
        for a in gdacs[:8]:
            title = str(a.get("title", "")).strip()
            if title and title in seen_alerts:
                continue
            seen_alerts.add(title)
            level = str(a.get("alert_level", "")).lower()
            level_class = level if level in ("green", "orange", "red") else "neutral"
            level_label = _sanitize_html(str(a.get("alert_level", "Alert")))
            lis.append(
                f'<li><span class="crisis-alert-level crisis-alert-level-{level_class}">{level_label}</span>{_sanitize_html(title)}</li>'
            )
            if len(lis) >= 5:
                break
        parts.append(
            f'<section class="crisis-card crisis-card-wide" aria-labelledby="current-alerts"><h2 id="current-alerts">Current alerts</h2><ul>{"".join(lis)}</ul></section>'
        )
    if recent:
        lis = []
        for r in recent[:5]:
            src = str(r.get("source", ""))
            lis.append(
                f'<li class="crisis-reports"><a href="{_sanitize_html(str(r.get("url", "#")))}">{_sanitize_html(str(r.get("title", "")))}</a> <span class="crisis-report-source">({_sanitize_html(src)})</span></li>'
            )
        parts.append(
            f'<section class="crisis-card crisis-card-wide" aria-labelledby="recent-reports"><h2 id="recent-reports">Recent reports</h2><ul>{"".join(lis)}</ul></section>'
        )
    if figures:
        items = "".join(
            f'<div class="crisis-figure"><strong>{_sanitize_html(str(f.get("value", "")))}</strong><span>{_sanitize_html(str(f.get("label", "")))}</span></div>'
            for f in figures[:6]
        )
        parts.append(
            f'<section class="crisis-card crisis-card-wide" aria-labelledby="key-figures"><h2 id="key-figures">Key figures</h2><div class="crisis-figures">{items}</div></section>'
        )
    if headlines:
        chips = "".join(f'<span class="crisis-theme">{_sanitize_html(str(h))}</span>' for h in headlines[:8])
        parts.append(
            f'<section class="crisis-card" aria-labelledby="themes"><h2 id="themes">Themes</h2><div class="crisis-themes">{chips}</div></section>'
        )

    # Top sources: who reports on this country (real data — trust signal)
    sources = entry.get("top_sources") or []
    if sources:
        src_chips = "".join(
            f'<span class="crisis-theme">{_sanitize_html(str(s.get("name", "")))} · {_sanitize_html(str(s.get("count", "")))}</span>'
            for s in sources[:6]
        )
        parts.append(
            f'<section class="crisis-card" aria-labelledby="top-sources"><h2 id="top-sources">Top sources</h2><div class="crisis-themes">{src_chips}</div></section>'
        )

    # Latest developments — daily LLM digest (D1: every field is LLM-derived,
    # so every rendered value passes _sanitize_html; D5: newest ≤3 days).
    if not digest:
        digest = _crisis_digest_entry(entry)
    if digest:
        digest_rows = []
        for field, label in (
            ("key_developments", "Key developments"),
            ("key_concerns", "Key concerns"),
            ("humanitarian_impact", "Humanitarian impact"),
            ("information_gaps", "Information gaps"),
        ):
            value = str(digest.get(field) or "").strip()
            if value:
                digest_rows.append(
                    f'<div class="crisis-digest-field"><span class="crisis-digest-label">{_sanitize_html(label)}</span>'
                    f"<p>{_sanitize_html(value)}</p></div>"
                )
        if digest_rows:
            parts.append(
                '<section class="crisis-card crisis-card-wide crisis-digest" aria-labelledby="latest-developments">'
                '<div class="crisis-digest-head">'
                '<h2 id="latest-developments">Latest developments</h2>'
                f'<span class="crisis-digest-date">{_sanitize_html(as_of)}</span>'
                "</div>"
                f"{''.join(digest_rows)}</section>"
            )

    # Related: country summary + bulletins (internal linking for Google crawl)
    rel = []
    if entry.get("has_summary") and _country_slug_map().get(slug):
        rel.append(f'<li><a href="/country/{slug}">Country summary for {_sanitize_html(country)}</a></li>')
    for bs in list(_bulletin_slug_map())[:3]:
        rel.append(f'<li><a href="/bulletin/{bs}">Weekly bulletin {_sanitize_html(bs.upper())}</a></li>')
    if rel:
        parts.append(
            f'<section class="crisis-card crisis-card-wide" aria-labelledby="related"><h2 id="related">Related</h2><ul>{"".join(rel)}</ul></section>'
        )

    if not parts:
        parts.append(
            '<section class="crisis-card"><p class="crisis-pending">Data pending. Latest information will appear here as sources update.</p></section>'
        )
    body_html = "".join(parts)

    title = f"{country} humanitarian crisis overview"
    crisis_sub = (
        f"Humanitarian overview for {country}, built from {count} dated reports "
        "and the latest available HDX indicators. Figures reflect the coverage window below."
    )
    description = (
        f"{count} humanitarian reports for {country}, with source coverage through {as_of}, "
        "plus alerts and key figures from trusted sources."
    )
    json_ld = {
        "@context": "https://schema.org",
        "@type": "Dataset",
        "name": f"Sightline: {country} crisis data",
        "description": description,
        "datePublished": as_of,
        "dateModified": as_of,
        "mainEntityOfPage": f"{SITE_URL}/crisis/{slug}",
        "publisher": {"@type": "Organization", "name": "Sightline"},
        "spatialCoverage": {"@type": "Place", "name": country},
        "citation": [
            report.get("url")
            for report in recent[:5]
            if isinstance(report, dict) and str(report.get("url") or "").startswith(("https://", "http://"))
        ],
    }
    if lo and hi:
        json_ld["temporalCoverage"] = f"{lo}/{hi}"
    if noindex:
        json_ld["url"] = f"{SITE_URL}/crisis/{slug}"

    from config import GOOGLE_ANALYTICS_ID

    adsense_client, adsense_slot = _active_adsense_config()
    head_client = _adsense_head_client()
    if noindex:
        adsense_client, adsense_slot = "", ""
        head_client = ""

    html = render_template(
        "crisis_detail.html",
        page_title=title,
        page_heading=country,
        page_description=description,
        canonical=f"{SITE_URL}/crisis/{slug}",
        site_url=SITE_URL,
        body_html=body_html,
        crisis_sub=crisis_sub,
        hero_badges=hero_badges,
        hero_extra=hero_extra,
        map_url=map_url,
        sitrep_url=sitrep_url,
        as_of=as_of,
        json_ld=json.dumps(json_ld, ensure_ascii=False),
        analytics_id=GOOGLE_ANALYTICS_ID,
        adsense_client=adsense_client,
        adsense_slot=adsense_slot,
        adsense_head_client=head_client,
        robots="noindex,follow" if noindex else "index,follow,max-image-preview:large",
    )
    return html


@seo_bp.route("/crisis/<slug>")
def crisis_detail(slug: str):
    """Programmatic per-country crisis page (P2: real data only)."""
    record_page_view(f"/crisis/{slug}", request.headers.get("User-Agent", ""))
    return _crisis_page(slug, allow_noindex=True)


@seo_bp.route("/crisis")
def crisis_index():
    """SSR index of all publishable /crisis pages — link hub for visitors and
    crawlers; links to each country page with its report count."""
    data = _crisis_country_data()
    items = []
    for c in data:
        country = c.get("country", "")
        c_slug = _crisis_slug(country)
        if not c_slug:
            continue
        count = c.get("report_count", 0) or 0
        has_alert = _has_live_crisis_alert(c)
        if not _is_crisis_publishable(c):
            continue
        items.append(
            {
                "url": f"/crisis/{c_slug}",
                "title": country,
                "subtitle": f"{count} reports" + (" · live alert" if has_alert else ""),
                "sort_count": count,
            }
        )
    items.sort(key=lambda x: x["sort_count"], reverse=True)
    record_page_view("/crisis", request.headers.get("User-Agent", ""))
    return _render_list(
        "Crisis overviews: humanitarian country pages",
        "Per-country humanitarian overviews with dated reports, alerts and key figures from trusted sources.",
        items,
        "crisis",
    )


@seo_bp.route("/map")
def crisis_map():
    """Keep legacy links working while the interactive map lives in the app."""
    return redirect("/app#crisis-map", code=301)


# =============================================================================
# ROUTES — daily digest pages (Tier B)
# =============================================================================


def _digest_country_to_slug(country_stem: str) -> str:
    """Map a digest file stem (safe_filename form) back to a crisis slug."""
    for entry in _crisis_country_data():
        country = str(entry.get("country") or "")
        from sitrep.utils import safe_filename

        if safe_filename(country) == country_stem:
            crisis_slug = _crisis_slug(country)
            if crisis_slug:
                return crisis_slug
    return ""


def _crisis_url_for_digest(stem: str) -> str:
    """/crisis/<slug> link for a digest country stem; "" when no crisis page."""
    slug = _digest_country_to_slug(stem)
    return f"/crisis/{slug}" if slug else ""


@seo_bp.route("/digest")
def digest_archive():
    """Archive index grouped by month; current month open, older months collapsible."""
    from sitrep.daily_digest import cached_published_dates

    rows = []
    for date_str in cached_published_dates():
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
            continue
        day = load_day_safe(date_str)
        if not day:
            continue
        try:
            month_key = date_str[:7]
            year, month = month_key.split("-")
            month_label = f"{calendar.month_name[int(month)]} {year}"
            day_label = date_str[8:10].lstrip("0") or "1"
            weekday = calendar.day_name[calendar.weekday(int(year), int(month), int(date_str[8:10]))]
        except (ValueError, IndexError):
            month_key, month_label, day_label, weekday = date_str[:7], date_str[:7], date_str, ""
        rows.append(
            {
                "url": f"/digest/{date_str}",
                "date": date_str,
                "month": month_key,
                "month_label": month_label,
                "day": day_label,
                "weekday": weekday,
                "countries": len(day),
            }
        )
    if not rows:
        abort(404)
    rows.sort(key=lambda x: x["date"], reverse=True)
    grouped: dict[str, dict] = {}
    for row in rows:
        bucket = grouped.setdefault(row["month"], {"key": row["month"], "label": row["month_label"], "entries": []})
        bucket["entries"].append(row)
    groups = sorted(grouped.values(), key=lambda g: g["key"], reverse=True)
    total = len(rows)
    record_page_view("/digest", request.headers.get("User-Agent", ""))
    from config import GOOGLE_ANALYTICS_ID

    adsense_client, adsense_slot = _active_adsense_config()
    return render_template(
        "seo_digest.html",
        page_title="Daily briefings",
        page_description="Country-level humanitarian briefings by coverage date, grouped by month.",
        canonical=f"{SITE_URL}/digest",
        site_url=SITE_URL,
        groups=groups,
        total=total,
        analytics_id=GOOGLE_ANALYTICS_ID,
        adsense_client=adsense_client,
        adsense_slot=adsense_slot,
    )


def load_day_safe(date_str: str) -> dict:
    """load_day() guarded — malformed dirs or module errors never 500 the page."""
    try:
        from sitrep.daily_digest import load_day

        return load_day(date_str)
    except Exception:
        logger.warning("load_day failed for %s", date_str, exc_info=True)
        return {}


def _digest_detail_html(country_stem: str, digest: dict, coverage_date: str) -> str:
    """Render one single-country digest page body (all fields sanitized, D1)."""
    from sitrep.utils import safe_filename

    country = country_stem  # display fallback; reverse map below when found
    for entry in _crisis_country_data():
        entry_country = str(entry.get("country") or "")
        if safe_filename(entry_country) == country_stem:
            country = entry_country
            break
    rows = []
    for field, label in (
        ("key_developments", "Key developments"),
        ("key_concerns", "Key concerns"),
        ("humanitarian_impact", "Humanitarian impact"),
        ("information_gaps", "Information gaps"),
    ):
        value = str(digest.get(field) or "").strip()
        if value:
            rows.append(
                f'<div class="crisis-digest-field"><span class="crisis-digest-label">{_sanitize_html(label)}</span>'
                f"<p>{_sanitize_html(value)}</p></div>"
            )
    headline = str(digest.get("headline") or "").strip()
    headline_html = f'<p class="crisis-headline">{_sanitize_html(headline)}</p>' if headline else ""
    crisis_url = _crisis_url_for_digest(country_stem)
    crisis_link = (
        f'<a class="crisis-digest-cta" href="{_sanitize_html(crisis_url)}">Full {_sanitize_html(country)} overview</a>'
        if crisis_url
        else ""
    )
    return (
        '<div class="crisis-card crisis-card-wide crisis-digest">'
        '<div class="crisis-digest-head">'
        "<h2>Briefing</h2>"
        f'<span class="crisis-digest-date">{_sanitize_html(_human_date(coverage_date))}</span>'
        "</div>"
        f"{headline_html}{''.join(rows)}"
        f'<div class="crisis-digest-footer">{crisis_link}</div></div>'
    )


@seo_bp.route("/digest/<date_str>")
def digest_day(date_str: str):
    """SSR index of one coverage date's digests; 404 on empty days (P5)."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
        abort(404)
    day = load_day_safe(date_str)
    if not day:
        abort(404)
    items = []
    for stem, digest in day.items():
        crisis_url = _crisis_url_for_digest(stem)
        items.append(
            {
                "url": f"/digest/{date_str}/{stem}",
                "title": str(digest.get("headline") or stem)[:120],
                "subtitle": crisis_url,
                "sort_stem": stem,
            }
        )
    items.sort(key=lambda x: x["sort_stem"])
    record_page_view(f"/digest/{date_str}", request.headers.get("User-Agent", ""))
    return _render_list(
        _human_date(date_str),
        f"Country briefings published for coverage date {date_str}.",
        items,
        f"digest/{date_str}",
    )


@seo_bp.route("/digest/<date_str>/<country_stem>")
def digest_country(date_str: str, country_stem: str):
    """Single-country digest page; 'Data pending' fallback on malformed JSON."""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str):
        abort(404)
    day = load_day_safe(date_str)
    digest = day.get(country_stem)
    if digest is None:
        # Distinguish: valid date dir but bad file → pending card; no file → 404.
        from sitrep.daily_digest import DIGEST_ROOT

        raw_path = DIGEST_ROOT / date_str / f"{country_stem}.json"
        if not raw_path.exists():
            abort(404)
        body = (
            '<div class="crisis-card"><p class="crisis-pending">'
            "Data pending. Latest information will appear here as sources update.</p></div>"
        )
    else:
        body = _digest_detail_html(country_stem, digest, date_str)
    record_page_view(f"/digest/{date_str}/{country_stem}", request.headers.get("User-Agent", ""))
    country_display = country_stem.replace("_", " ").strip().title()
    return _render_detail_generic(
        body,
        country_stem,
        date_str,
        page_heading=country_display,
        title_override=f"{country_display} · {_human_date(date_str)}",
    )


def _render_detail_generic(
    body_html: str,
    country_stem: str,
    date_str: str,
    *,
    title_override: str | None = None,
    canonical_override: str | None = None,
    page_heading: str | None = None,
) -> str:
    """Digest detail wrapper on the crisis_detail template (accepts body_html).

    title_override / canonical_override exist for the weekly deep-dive pages,
    whose canonical URL must match their own /deep-dive/{week}/{slug} path —
    a digest-style canonical pointing at a nonexistent /digest/week URL makes
    Google drop every deep-dive page from the index.
    """
    from config import GOOGLE_ANALYTICS_ID

    adsense_client, adsense_slot = _active_adsense_config()
    composed_title = (
        f"{country_stem.replace('_', ' ').title()} · {_human_date(date_str)}"
        if title_override is None
        else title_override
    )
    canonical = f"{SITE_URL}/digest/{date_str}/{country_stem}" if canonical_override is None else canonical_override
    return render_template(
        "crisis_detail.html",
        page_title=composed_title,
        page_heading=page_heading or composed_title,
        page_description="ACAPS-style daily humanitarian digest synthesized from trusted sources.",
        canonical=canonical,
        site_url=SITE_URL,
        body_html=body_html,
        hero_badges="",
        hero_extra="",
        map_url="/app#crisis-map",
        sitrep_url="/app#sitrep",
        as_of=date_str,
        json_ld="",
        analytics_id=GOOGLE_ANALYTICS_ID,
        adsense_client=adsense_client,
        adsense_slot=adsense_slot,
        robots="index,follow",
    )


# =============================================================================
# ROUTES — weekly deep-dive pages (Tier C)
# =============================================================================


@seo_bp.route("/deep-dive/<week>/<slug>")
def deep_dive_detail(week: str, slug: str):
    """Single weekly deep-dive page; reads the file directly (no bulletin field)."""
    if not re.fullmatch(r"\d{4}-W\d{2}", week):
        abort(404)
    from sitrep.utils import safe_filename

    week_dir = _deep_dives_root() / week
    if not week_dir.is_dir():
        abort(404)
    # Resolve the slug to either a crisis country's safe filename or a raw stem.
    dive_path = None
    country = slug
    for entry in _crisis_country_data():
        entry_country = str(entry.get("country") or "")
        entry_slug = _crisis_slug(entry_country)
        if entry_slug == slug:
            dive_path = week_dir / f"{safe_filename(entry_country)}.json"
            country = entry_country
            break
    if dive_path is None:
        # Fallback: raw-stem lookup. Files are stored as safe_filename(Country)
        # (canonical case, e.g. Haiti.json); a slug like "haiti" may not match
        # on case-sensitive filesystems, so probe the slug and its title-case.
        for candidate_name in (slug, slug.replace("-", "_"), slug.title(), slug.replace("-", "_").title()):
            candidate = week_dir / f"{safe_filename(candidate_name)}.json"
            if candidate.exists():
                dive_path = candidate
                country = candidate_name
                break
    if dive_path is None or not dive_path.exists():
        abort(404)
    try:
        dive = json.loads(dive_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        dive = None
    if not (isinstance(dive, dict) and str(dive.get("headline") or "").strip()):
        abort(404)

    rows = []
    for field, label in (
        ("what_changed", "What changed"),
        ("why_it_matters", "Why it matters"),
        ("what_to_watch", "What to watch"),
        ("information_gaps", "Information gaps"),
    ):
        value = str(dive.get(field) or "").strip()
        if value:
            rows.append(
                f'<div class="crisis-digest-field"><span class="crisis-digest-label">{_sanitize_html(label)}</span>'
                f"<p>{_sanitize_html(value)}</p></div>"
            )
    headline = str(dive.get("headline") or "").strip()
    headline_html = f'<p class="crisis-headline">{_sanitize_html(headline)}</p>' if headline else ""
    body = (
        '<div class="crisis-card crisis-card-wide crisis-digest">'
        '<div class="crisis-digest-head">'
        f"<h1>Weekly deep dive: {_sanitize_html(country)}</h1>"
        f'<span class="crisis-digest-date">{_sanitize_html(week)}</span>'
        "</div>"
        f"{headline_html}{''.join(rows)}</div>"
    )
    record_page_view(f"/deep-dive/{week}/{slug}", request.headers.get("User-Agent", ""))
    return _render_detail_generic(
        body,
        country,
        week,
        title_override=f"Weekly deep dive: {country} ({week})",
        # SITE_URL-based (not request.base_url) so ProxyFix/backend-scheme
        # quirks can never emit an http://localhost canonical.
        canonical_override=f"{SITE_URL}/deep-dive/{week}/{slug}",
    )


# =============================================================================
# ROUTES — sitemap + robots
# =============================================================================


def _lastmod(path) -> str:
    """YYYY-MM-DD mtime of a content file; falls back to today on any error."""
    try:
        return time.strftime("%Y-%m-%d", time.localtime(path.stat().st_mtime))
    except OSError:
        return time.strftime("%Y-%m-%d")


def _sitemap_builder() -> str:
    from sitrep.country_summary import COUNTRY_SUMMARY_DIR
    from sitrep.weekly_bulletin import BULLETINS_DIR

    today = time.strftime("%Y-%m-%d")
    # (url, lastmod) pairs — static roots use today, content pages use the
    # underlying file's mtime so Search Console doesn't see stale dates.
    urls: list[tuple[str, str]] = [
        (f"{SITE_URL}/", today),
        (f"{SITE_URL}/solutions/sitrep", today),
        (f"{SITE_URL}/solutions/proposal", today),
        (f"{SITE_URL}/bulletins", today),
        (f"{SITE_URL}/sitreps", today),
        (f"{SITE_URL}/countries", today),
        (f"{SITE_URL}/crisis", today),
        (f"{SITE_URL}/demo", today),
    ]
    for slug, filename in _bulletin_slug_map().items():
        urls.append((f"{SITE_URL}/bulletin/{slug}", _lastmod(BULLETINS_DIR / filename)))
    for slug, filename in _country_slug_map().items():
        urls.append((f"{SITE_URL}/country/{slug}", _lastmod(COUNTRY_SUMMARY_DIR / filename)))
    for fname, slug in _sitrep_report_files():
        urls.append((f"{SITE_URL}/sitrep/{slug}", _lastmod(OUTPUT_REPORTS_DIR / fname)))
    # /crisis/<slug> — only pages with traceable country evidence or a live
    # orange/red alert enter the sitemap. Thin pages remain available but noindex.
    for c in _crisis_country_data():
        c_slug = _crisis_slug(c.get("country", ""))
        if not c_slug:
            continue
        if _is_crisis_publishable(c):
            lastmod = _crisis_entry_lastmod(c)
            # Digest date is a legitimate lastmod candidate (D12): the page
            # genuinely changes when its latest daily digest lands.
            digest_lastmod = _crisis_digest_lastmod(c_slug)
            if digest_lastmod > lastmod:
                lastmod = digest_lastmod
            urls.append((f"{SITE_URL}/crisis/{c_slug}", lastmod))
    # Single-country digest pages + day index pages (D10 reversal: all
    # digest surface submitted). Day index only when it has content.
    try:
        from sitrep.daily_digest import cached_published_dates

        for date_str in cached_published_dates():
            day = load_day_safe(date_str)
            if not day:
                continue
            urls.append((f"{SITE_URL}/digest/{date_str}", date_str))
            for stem in sorted(day):
                crisis_url = _crisis_url_for_digest(stem)
                if crisis_url:  # only countries with a live crisis page
                    urls.append((f"{SITE_URL}/digest/{date_str}/{stem}", date_str))
    except Exception:
        logger.warning("Digest sitemap entries failed", exc_info=True)
    # Weekly deep-dive pages (Tier C): coverage-week URLs with week lastmod.
    try:
        dives_root = _deep_dives_root()
        if dives_root.is_dir():
            for week_dir in sorted(dives_root.iterdir()):
                if not week_dir.is_dir() or not re.fullmatch(r"\d{4}-W\d{2}", week_dir.name):
                    continue
                for dive_path in sorted(week_dir.glob("*.json")):
                    if dive_path.name == "status.json":
                        continue
                    try:
                        dive = json.loads(dive_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        continue
                    if not (isinstance(dive, dict) and str(dive.get("headline") or "").strip()):
                        continue
                    stem = dive_path.stem
                    # URL uses the crisis slug when the country has one, else the stem.
                    dive_slug = _digest_country_to_slug(stem) or stem.lower().replace("_", "-")
                    urls.append((f"{SITE_URL}/deep-dive/{week_dir.name}/{dive_slug}", _lastmod(dive_path)))
    except Exception:
        logger.warning("Deep-dive sitemap entries failed", exc_info=True)
    if len(urls) <= 3:
        # An empty sitemap violates the protocol and triggers Search Console
        # errors — serve 404 instead (D16).
        abort(404)
    entries = "".join(f"<url><loc>{u}</loc><lastmod>{lm}</lastmod></url>" for u, lm in urls)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"{entries}\n"
        "</urlset>"
    )


@seo_bp.route("/sitemap.xml")
def sitemap_xml():
    record_page_view("/sitemap.xml", request.headers.get("User-Agent", ""))
    body = _cached("sitemap", _sitemap_cache, _SITEMAP_CACHE_TTL, _sitemap_builder)
    return body, 200, {"Content-Type": "application/xml; charset=utf-8"}


@seo_bp.route("/robots.txt")
def robots_txt():
    ai_bots = [
        "GPTBot",
        "OAI-SearchBot",
        "ChatGPT-User",
        "PerplexityBot",
        "Perplexity-User",
        "ClaudeBot",
        "Claude-User",
        "Google-Extended",
        "Applebot-Extended",
        "meta-externalagent",
    ]
    # Explicit allow-by-name groups for AI crawlers (they read
    # group-specific records before the * fallback, so be unambiguous
    # that all public SSR content is welcome in AI search surfaces).
    blocks = "".join(f"User-agent: {b}\nAllow: /\nDisallow: /api/\nDisallow: /proposal\n" for b in ai_bots)
    return (
        f"User-agent: *\nAllow: /\nDisallow: /api/\nDisallow: /proposal\n{blocks}Sitemap: {SITE_URL}/sitemap.xml\n",
        200,
        {"Content-Type": "text/plain; charset=utf-8"},
    )


def _llms_txt_builder() -> str:
    """llms.txt (llmstxt.org): a short, curated, markdown index of the real
    content for LLM-based search surfaces. Rebuilt from the same sources as
    the sitemap so it never lists routes that do not exist.
    """
    lines: list[str] = [
        "# Sightline",
        "",
        "> Situational awareness for the humanitarian sector: continuously "
        "updated crisis intelligence per country (ReliefWeb reports, HDX "
        "indicators, GDACS disaster alerts, weather and press monitoring in "
        "one place), structured weekly bulletins, ACAPS-style daily digests, "
        "and weekly deep-dive analyses on the world's largest emergencies.",
        "",
    ]

    # Latest weekly bulletin (highest-value deep content first).
    bulletins = _bulletin_slug_map()
    if bulletins:
        latest = sorted(bulletins, reverse=True)[0]
        lines += ["## Latest weekly bulletin", "", f"- [Weekly bulletin {latest}]({SITE_URL}/bulletin/{latest})"]
        lines += [f"- [All weekly bulletins]({SITE_URL}/bulletins)", ""]

    # Crisis trackers, heaviest coverage first (these are the evergreen pages).
    countries = [c for c in _crisis_country_data() if _crisis_slug(c.get("country", "")) and _is_crisis_publishable(c)]
    countries.sort(key=lambda c: int(c.get("report_count") or 0), reverse=True)
    if countries:
        lines += ["## Country crisis trackers (evergreen, continuously updated)", ""]
        for c in countries[:15]:
            country = str(c.get("country") or "").strip()
            slug = _crisis_slug(country)
            count = int(c.get("report_count") or 0)
            lines.append(
                f"- [{country}: humanitarian crisis overview]({SITE_URL}/crisis/{slug}), {count} tracked reports"
            )
        lines += [""]

    # Deep dives from the most recent coverage week.
    dives_root = _deep_dives_root()
    latest_dive_week = ""
    if dives_root.is_dir():
        weeks = sorted(d.name for d in dives_root.iterdir() if re.fullmatch(r"\d{4}-W\d{2}", d.name))
        if weeks:
            latest_dive_week = weeks[-1]
            lines += [f"## Weekly deep dives: {latest_dive_week}", ""]
            for dive_path in sorted((dives_root / latest_dive_week).glob("*.json")):
                if dive_path.name == "status.json":
                    continue
                try:
                    dive = json.loads(dive_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if not (isinstance(dive, dict) and str(dive.get("headline") or "").strip()):
                    continue
                stem = dive_path.stem
                slug = _digest_country_to_slug(stem) or stem.lower().replace("_", "-")
                country = stem.replace("_", " ")
                lines.append(f"- [{country}: weekly deep dive]({SITE_URL}/deep-dive/{latest_dive_week}/{slug})")
            lines += [""]

    # Index pages + country intelligence summaries.
    lines += [
        "## Index pages",
        "",
        f"- [Countries overview]({SITE_URL}/countries)",
        f"- [Crisis map and global alerts]({SITE_URL}/crisis)",
        f"- [SITREP report library]({SITE_URL}/sitreps)",
        f"- [About the SITREP pipeline]({SITE_URL}/solutions/sitrep)",
        "",
        "## Country intelligence summaries",
        "",
        "Per-country weekly summaries with severity rating, top sources, and key HDX indicators live under",
        f"`{SITE_URL}/country/<country-slug>`: see [the countries overview]({SITE_URL}/countries) for the full list.",
        "",
        "## Daily digests",
        "",
        "Structured, ACAPS-style daily digests for the day's priority countries live under",
        f"`{SITE_URL}/digest/<date>/<Country>` (e.g. recent days are linked from the [crisis overview]({SITE_URL}/crisis)).",
        "",
    ]
    return "\n".join(lines)


@seo_bp.route("/llms.txt")
def llms_txt():
    body = _cached("llms", _llms_cache, _SITEMAP_CACHE_TTL, _llms_txt_builder)
    return body, 200, {"Content-Type": "text/markdown; charset=utf-8"}


@seo_bp.route(f"/{INDEXNOW_KEY}.txt")
def indexnow_key_file():
    """IndexNow ownership verification: the raw key must be served at
    https://<host>/<key>.txt exactly as-is (search engines fetch it once)."""
    return (INDEXNOW_KEY, 200, {"Content-Type": "text/plain; charset=utf-8"})


@seo_bp.route("/ads.txt")
def ads_txt():
    """AdSense ownership verification file. 404 until a publisher ID is
    configured — empty env means no ads and no ads.txt (safe default)."""
    from config import GOOGLE_ADSENSE_CLIENT

    if not GOOGLE_ADSENSE_CLIENT:
        abort(404)
    pub_id = GOOGLE_ADSENSE_CLIENT.removeprefix("ca-")
    # Format: <ad-network>, <publisher-id>, DIRECT, <certification-id>
    return (
        f"google.com, {pub_id}, DIRECT, f08c47fec0942fa0\n",
        200,
        {"Content-Type": "text/plain; charset=utf-8"},
    )
