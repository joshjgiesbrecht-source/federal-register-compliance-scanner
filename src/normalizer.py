"""Input validation, Federal Register record normalization, and compliance triage."""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

VALID_DOCUMENT_TYPES = ("RULE", "PRORULE", "NOTICE", "PRESDOCU")
VALID_ORDERS = ("newest", "oldest", "relevance")
VALID_URGENCY_TIERS = ("critical", "soon", "watch")
DELTA_STATUSES = ("new", "changed", "baseline", "unchanged", "untracked")

CSV_COLUMNS = [
    "compliance_priority",
    "urgency_tier",
    "next_deadline_type",
    "days_until_next_deadline",
    "delta_status",
    "changed_fields",
    "document_number",
    "citation",
    "publication_date",
    "document_type",
    "subtype",
    "title",
    "agency_names",
    "agency_slugs",
    "cfr_citations",
    "cfr_references",
    "significant",
    "comment_window_status",
    "comments_close_on",
    "days_until_comment_close",
    "effective_on",
    "days_until_effective_date",
    "action",
    "dates_text",
    "docket_ids",
    "regulation_id_numbers",
    "topics",
    "abstract",
    "html_url",
    "pdf_url",
    "body_html_url",
    "scraped_at",
]


class InputValidationError(ValueError):
    """Raised when actor input parameters are invalid."""


@dataclass(frozen=True)
class ActorInput:
    query: str = ""
    agencies: tuple[str, ...] = ()
    document_types: tuple[str, ...] = ("RULE", "PRORULE")
    cfr_title: int | None = None
    cfr_part: str | None = None
    lookback_days: int = 30
    published_from: date | None = None
    published_to: date | None = None
    significant_only: bool = False
    open_for_comment_only: bool = False
    max_results: int = 50
    order: str = "newest"
    urgency_tiers: tuple[str, ...] = ()
    enable_delta_tracking: bool = False
    baseline_mode: bool = False


def _parse_iso_date(value: Any, field_name: str) -> date | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise InputValidationError(f"{field_name} must be an ISO YYYY-MM-DD string")
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise InputValidationError(f"{field_name} must be valid YYYY-MM-DD, got: {value!r}") from exc


def parse_and_validate_input(raw: dict[str, Any] | None, today: date | None = None) -> ActorInput:
    """Validate raw Apify/CLI JSON input and apply sensible defaults."""
    data = raw or {}
    if not isinstance(data, dict):
        raise InputValidationError("Actor input must be a JSON object")

    ref_today = today or date.today()

    query = str(data.get("query") or "").strip()

    raw_agencies = data.get("agencies") or []
    if not isinstance(raw_agencies, list) or not all(isinstance(a, str) for a in raw_agencies):
        raise InputValidationError("agencies must be a list of agency slug strings")
    agencies = tuple(a.strip().lower() for a in raw_agencies if a.strip())

    raw_types = data.get("documentTypes")
    if raw_types is None:
        doc_types = ("RULE", "PRORULE")
    else:
        if not isinstance(raw_types, list) or not raw_types:
            raise InputValidationError("documentTypes must be a non-empty list")
        normalized_types: list[str] = []
        for item in raw_types:
            if not isinstance(item, str) or item.upper() not in VALID_DOCUMENT_TYPES:
                raise InputValidationError(
                    f"Invalid documentType {item!r}; allowed: {', '.join(VALID_DOCUMENT_TYPES)}"
                )
            upper = item.upper()
            if upper not in normalized_types:
                normalized_types.append(upper)
        doc_types = tuple(normalized_types)

    cfr_title_raw = data.get("cfrTitle")
    cfr_title: int | None = None
    if cfr_title_raw is not None and cfr_title_raw != "":
        if isinstance(cfr_title_raw, bool) or not isinstance(cfr_title_raw, int):
            raise InputValidationError("cfrTitle must be an integer between 1 and 50")
        if not (1 <= cfr_title_raw <= 50):
            raise InputValidationError("cfrTitle must be between 1 and 50")
        cfr_title = cfr_title_raw

    cfr_part_raw = data.get("cfrPart")
    cfr_part = str(cfr_part_raw).strip() if cfr_part_raw not in (None, "") else None
    if cfr_part and cfr_title is None:
        raise InputValidationError("cfrPart requires cfrTitle to be set")

    lookback_raw = data.get("lookbackDays", 30)
    if isinstance(lookback_raw, bool) or not isinstance(lookback_raw, int) or not (1 <= lookback_raw <= 3650):
        raise InputValidationError("lookbackDays must be an integer between 1 and 3650")

    published_from = _parse_iso_date(data.get("publishedFrom"), "publishedFrom")
    published_to = _parse_iso_date(data.get("publishedTo"), "publishedTo")
    if published_from is None:
        published_from = ref_today - timedelta(days=lookback_raw)
    if published_to is not None and published_from > published_to:
        raise InputValidationError("publishedFrom cannot be after publishedTo")

    significant_only = bool(data.get("significantOnly", False))
    open_for_comment_only = bool(data.get("openForCommentOnly", False))

    max_results_raw = data.get("maxResults", 50)
    if isinstance(max_results_raw, bool) or not isinstance(max_results_raw, int) or not (1 <= max_results_raw <= 1000):
        raise InputValidationError("maxResults must be an integer between 1 and 1000")

    order = str(data.get("order") or "newest").strip().lower()
    if order not in VALID_ORDERS:
        raise InputValidationError(f"order must be one of {', '.join(VALID_ORDERS)}")

    raw_tiers = data.get("urgencyTiers") or []
    if not isinstance(raw_tiers, list):
        raise InputValidationError("urgencyTiers must be a list")
    tiers: list[str] = []
    for t in raw_tiers:
        if not isinstance(t, str) or t.strip().lower() not in VALID_URGENCY_TIERS:
            raise InputValidationError(
                f"Invalid urgencyTier {t!r}; allowed: {', '.join(VALID_URGENCY_TIERS)}"
            )
        lt = t.strip().lower()
        if lt not in tiers:
            tiers.append(lt)

    for flag in ("enableDeltaTracking", "baselineMode"):
        if flag in data and data[flag] is not None and not isinstance(data[flag], bool):
            raise InputValidationError(f"{flag} must be a boolean")
    enable_delta = bool(data.get("enableDeltaTracking", False))
    baseline_mode = bool(data.get("baselineMode", False))
    if baseline_mode and not enable_delta:
        raise InputValidationError("baselineMode requires enableDeltaTracking to be true")

    return ActorInput(
        query=query,
        agencies=agencies,
        document_types=doc_types,
        cfr_title=cfr_title,
        cfr_part=cfr_part,
        lookback_days=lookback_raw,
        published_from=published_from,
        published_to=published_to,
        significant_only=significant_only,
        open_for_comment_only=open_for_comment_only,
        max_results=max_results_raw,
        order=order,
        urgency_tiers=tuple(tiers),
        enable_delta_tracking=enable_delta,
        baseline_mode=baseline_mode,
    )


def format_cfr_citations(cfr_references: list[dict[str, Any]] | None) -> list[str]:
    """Normalize Federal Register cfr_references into deduplicated human-readable citations."""
    citations: list[str] = []
    seen: set[str] = set()
    for ref in cfr_references or []:
        if not isinstance(ref, dict):
            continue
        title = ref.get("title")
        part = ref.get("part")
        chapter = ref.get("chapter")
        if title is None:
            continue
        if part not in (None, ""):
            label = f"{title} CFR {part}"
        elif chapter not in (None, ""):
            label = f"{title} CFR Ch. {chapter}"
        else:
            label = f"{title} CFR"
        if label not in seen:
            seen.add(label)
            citations.append(label)
    return citations


def compute_deadline_metrics(
    comments_close_on: str | None,
    effective_on: str | None,
    today: date | None = None,
) -> dict[str, Any]:
    """Compute deadline countdowns and comment window status relative to today."""
    ref_today = today or date.today()

    days_until_comment: int | None = None
    comment_status = "NONE"
    if comments_close_on:
        try:
            close_dt = date.fromisoformat(comments_close_on)
            days_until_comment = (close_dt - ref_today).days
            if days_until_comment < 0:
                comment_status = "CLOSED"
            elif days_until_comment <= 14:
                comment_status = "OPEN_URGENT"
            else:
                comment_status = "OPEN"
        except ValueError:
            comment_status = "UNKNOWN"

    days_until_effective: int | None = None
    if effective_on:
        try:
            eff_dt = date.fromisoformat(effective_on)
            days_until_effective = (eff_dt - ref_today).days
        except ValueError:
            days_until_effective = None

    return {
        "days_until_comment_close": days_until_comment,
        "days_until_effective_date": days_until_effective,
        "comment_window_status": comment_status,
    }


def structured_cfr_references(cfr_references: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Keep CFR references as a clean structured list (deduplicated)."""
    out: list[dict[str, Any]] = []
    seen: set[tuple[Any, Any, Any]] = set()
    for ref in cfr_references or []:
        if not isinstance(ref, dict) or ref.get("title") is None:
            continue
        key = (ref.get("title"), ref.get("part"), ref.get("chapter"))
        if key in seen:
            continue
        seen.add(key)
        out.append({"title": ref.get("title"), "part": ref.get("part"), "chapter": ref.get("chapter")})
    return out


def compute_urgency(
    days_until_comment_close: int | None,
    days_until_effective_date: int | None,
) -> dict[str, Any]:
    """Deterministic deadline urgency.

    Rule (reference date = run date):
    - Consider only UPCOMING deadlines, i.e. comment close or effective date with days >= 0.
      Past deadlines (days < 0) and missing dates are ignored, so closed/past deadlines are
      never labeled "critical".
    - next deadline = the nearest upcoming deadline (ties prefer comment_close).
    - "critical": nearest upcoming deadline in 0..7 days (today counts).
    - "soon":     nearest upcoming deadline in 8..30 days.
    - "watch":    nearest upcoming deadline > 30 days, OR no upcoming deadline at all
                  (no dates, or all deadlines already passed).
    """
    candidates: list[tuple[int, int, str]] = []
    if days_until_comment_close is not None and days_until_comment_close >= 0:
        candidates.append((days_until_comment_close, 0, "comment_close"))
    if days_until_effective_date is not None and days_until_effective_date >= 0:
        candidates.append((days_until_effective_date, 1, "effective_date"))
    if not candidates:
        return {"urgency_tier": "watch", "next_deadline_type": None, "days_until_next_deadline": None}
    days, _, kind = min(candidates)
    tier = "critical" if days <= 7 else "soon" if days <= 30 else "watch"
    return {"urgency_tier": tier, "next_deadline_type": kind, "days_until_next_deadline": days}


def compute_compliance_priority(
    document_type: str | None,
    significant: bool | None,
    comment_window_status: str,
    days_until_effective_date: int | None,
    cfr_citations: list[str],
) -> str:
    """Deterministic compliance triage priority: HIGH, MEDIUM, or LOW."""
    if significant is True:
        return "HIGH"
    if comment_window_status == "OPEN_URGENT":
        return "HIGH"
    if (
        document_type == "Rule"
        and days_until_effective_date is not None
        and 0 <= days_until_effective_date <= 30
    ):
        return "HIGH"
    if document_type in ("Rule", "Proposed Rule") and (
        comment_window_status == "OPEN" or len(cfr_citations) > 0
    ):
        return "MEDIUM"
    return "LOW"


def normalize_document(
    raw_doc: dict[str, Any],
    today: date | None = None,
    scraped_at: str | None = None,
) -> dict[str, Any]:
    """Transform a raw Federal Register API document into a normalized B2B compliance record."""
    agencies_raw = raw_doc.get("agencies") or []
    agency_names: list[str] = []
    agency_slugs: list[str] = []
    for ag in agencies_raw:
        if not isinstance(ag, dict):
            continue
        name = (ag.get("name") or ag.get("raw_name") or "").strip()
        slug = (ag.get("slug") or "").strip()
        if name and name not in agency_names:
            agency_names.append(name)
        if slug and slug not in agency_slugs:
            agency_slugs.append(slug)

    cfr_citations = format_cfr_citations(raw_doc.get("cfr_references"))
    cfr_structured = structured_cfr_references(raw_doc.get("cfr_references"))
    comments_close_on = raw_doc.get("comments_close_on") or None
    effective_on = raw_doc.get("effective_on") or None
    metrics = compute_deadline_metrics(comments_close_on, effective_on, today=today)

    doc_type = raw_doc.get("type") or ""
    significant = raw_doc.get("significant")
    priority = compute_compliance_priority(
        document_type=doc_type,
        significant=significant,
        comment_window_status=metrics["comment_window_status"],
        days_until_effective_date=metrics["days_until_effective_date"],
        cfr_citations=cfr_citations,
    )

    ts = scraped_at or datetime.now(timezone.utc).replace(microsecond=0).isoformat()

    record = {
        "compliance_priority": priority,
        "urgency_tier": "",
        "next_deadline_type": None,
        "days_until_next_deadline": None,
        "delta_status": "untracked",
        "changed_fields": [],
        "document_number": raw_doc.get("document_number") or "",
        "citation": raw_doc.get("citation") or "",
        "publication_date": raw_doc.get("publication_date") or "",
        "document_type": doc_type,
        "subtype": raw_doc.get("subtype") or "",
        "title": (raw_doc.get("title") or "").strip(),
        "agency_names": agency_names,
        "agency_slugs": agency_slugs,
        "cfr_citations": cfr_citations,
        "cfr_references": cfr_structured,
        "significant": significant,
        "comment_window_status": metrics["comment_window_status"],
        "comments_close_on": comments_close_on,
        "days_until_comment_close": metrics["days_until_comment_close"],
        "effective_on": effective_on,
        "days_until_effective_date": metrics["days_until_effective_date"],
        "action": (raw_doc.get("action") or "").strip(),
        "dates_text": (raw_doc.get("dates") or "").strip(),
        "docket_ids": [str(d) for d in (raw_doc.get("docket_ids") or []) if d],
        "regulation_id_numbers": [
            str(r) for r in (raw_doc.get("regulation_id_numbers") or []) if r
        ],
        "topics": [str(t) for t in (raw_doc.get("topics") or []) if t],
        "abstract": (raw_doc.get("abstract") or "").strip(),
        "html_url": raw_doc.get("html_url") or "",
        "pdf_url": raw_doc.get("pdf_url") or "",
        "body_html_url": raw_doc.get("body_html_url") or "",
        "scraped_at": ts,
    }
    rec = dict(record)
    rec.update(
        compute_urgency(
            metrics["days_until_comment_close"], metrics["days_until_effective_date"]
        )
    )
    return rec


def write_json(records: list[dict[str, Any]], output_path: str | Path) -> Path:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        json.dump(records, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    return path


def write_csv(records: list[dict[str, Any]], output_path: str | Path) -> Path:
    path = Path(output_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for rec in records:
            flat: dict[str, Any] = {}
            for col in CSV_COLUMNS:
                val = rec.get(col)
                if col == "cfr_references" and isinstance(val, list):
                    flat[col] = "; ".join(
                        format_cfr_citations([x])[0] if format_cfr_citations([x]) else "" for x in val
                    )
                elif isinstance(val, list):
                    flat[col] = "; ".join(str(x) for x in val)
                elif val is None:
                    flat[col] = ""
                else:
                    flat[col] = val
            writer.writerow(flat)
    return path
