"""Cross-run delta tracking / dedupe by document_number + metadata fingerprint.

State format (JSON, identical for local --state-file and Apify KV key DELTA_STATE):
{
  "version": 1,
  "updated_at": "<iso8601 utc>",
  "documents": {
    "<document_number>": {
      "fingerprint": "<sha256 hex>",
      "fields": {<tracked metadata fields>},
      "first_seen_at": "<iso8601 utc>",
      "last_seen_at": "<iso8601 utc>"
    }
  }
}
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

STATE_VERSION = 1
APIFY_STATE_KEY = "DELTA_STATE"

# Metadata fields covered by the fingerprint (per hardening spec).
TRACKED_FIELDS = (
    "effective_on",
    "comments_close_on",
    "significant",
    "cfr_references",
    "docket_ids",
    "action",
    "title",
)


def _canonical(value: Any) -> Any:
    """Normalize a field value so ordering differences don't create false changes."""
    if isinstance(value, list):
        items = [_canonical(v) for v in value]
        return sorted(items, key=lambda v: json.dumps(v, sort_keys=True, default=str))
    if isinstance(value, dict):
        return {k: _canonical(v) for k, v in sorted(value.items())}
    if isinstance(value, str):
        return value.strip()
    return value


def tracked_snapshot(record: dict[str, Any]) -> dict[str, Any]:
    return {f: _canonical(record.get(f)) for f in TRACKED_FIELDS}


def fingerprint(record: dict[str, Any]) -> str:
    payload = json.dumps(tracked_snapshot(record), sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def empty_state() -> dict[str, Any]:
    return {"version": STATE_VERSION, "updated_at": None, "documents": {}}


def normalize_state(state: Any) -> dict[str, Any]:
    if not isinstance(state, dict) or not isinstance(state.get("documents"), dict):
        return empty_state()
    return state


def load_state_file(path: str | Path) -> dict[str, Any]:
    p = Path(path)
    if not p.exists():
        return empty_state()
    with p.open("r", encoding="utf-8") as fh:
        return normalize_state(json.load(fh))


def save_state_file(state: dict[str, Any], path: str | Path) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2, sort_keys=True, ensure_ascii=False)
        fh.write("\n")
    tmp.replace(p)
    return p


def apply_delta(
    records: list[dict[str, Any]],
    state: dict[str, Any] | None,
    baseline_mode: bool = False,
    emit_unchanged: bool = False,
    now: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, int]]:
    """Compare records against prior state.

    Returns (emitted_records, updated_state, counts).
    - Not in prior state            -> delta_status "new"
    - In prior state, fingerprint differs -> "changed" (+ changed_fields)
    - In prior state, same fingerprint    -> "unchanged" (suppressed unless emit_unchanged)
    - baseline_mode=True: every record is emitted with delta_status "baseline" and the state
      is seeded/updated, so the next non-baseline run only emits genuinely new/changed items.
    State entries for documents not seen in this run are retained.
    """
    ts = now or datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    prior = normalize_state(state)
    prior_docs: dict[str, Any] = prior.get("documents", {})
    new_docs: dict[str, Any] = dict(prior_docs)
    emitted: list[dict[str, Any]] = []
    counts = {"new": 0, "changed": 0, "unchanged": 0, "baseline": 0}

    for rec in records:
        doc_num = str(rec.get("document_number") or "")
        snap = tracked_snapshot(rec)
        fp = fingerprint(rec)
        prev = prior_docs.get(doc_num) if doc_num else None
        changed_fields: list[str] = []

        if prev is None:
            status = "new"
        elif prev.get("fingerprint") != fp:
            status = "changed"
            prev_fields = prev.get("fields") or {}
            changed_fields = [f for f in TRACKED_FIELDS if prev_fields.get(f) != snap.get(f)]
        else:
            status = "unchanged"
        counts[status] += 1

        if doc_num:
            new_docs[doc_num] = {
                "fingerprint": fp,
                "fields": snap,
                "first_seen_at": (prev or {}).get("first_seen_at") or ts,
                "last_seen_at": ts,
            }

        out = dict(rec)
        if baseline_mode:
            out["delta_status"] = "baseline"
            out["changed_fields"] = []
            counts["baseline"] += 1
            emitted.append(out)
            continue
        out["delta_status"] = status
        out["changed_fields"] = changed_fields
        if status != "unchanged" or emit_unchanged:
            emitted.append(out)

    updated = {"version": STATE_VERSION, "updated_at": ts, "documents": new_docs}
    return emitted, updated, counts
