"""Dual-mode entrypoint: Apify Actor SDK runtime or standalone $0 local CLI.

Pipeline: validate input -> fetch Federal Register -> normalize + urgency -> optional
delta tracking -> urgency filter -> JSON / CSV / Markdown brief / Slack Block Kit.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from .client import FederalRegisterClient
from .delta import (
    APIFY_STATE_KEY,
    apply_delta,
    load_state_file,
    normalize_state,
    save_state_file,
)
from .digests import build_markdown_digest, build_slack_blocks, write_slack_json, write_text
from .normalizer import (
    InputValidationError,
    normalize_document,
    parse_and_validate_input,
    write_csv,
    write_json,
)

DEFAULT_STATE_FILE = "delta_state.json"
# Named key-value store so delta state survives across Actor runs (the default
# key-value store is created fresh for every run).
APIFY_STATE_STORE_NAME = "federal-register-compliance-scanner-state"


def scan_records(
    raw_input: dict[str, Any] | None,
    client: Any | None = None,
    today: date | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], Any]:
    """Fetch + normalize (no delta). Returns (records, base_summary, cfg)."""
    ref_today = today or date.today()
    cfg = parse_and_validate_input(raw_input, today=ref_today)
    api_client = client or FederalRegisterClient()

    raw_docs, total_available = api_client.fetch_documents(cfg, today=ref_today)
    scraped_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

    records: list[dict[str, Any]] = []
    for doc in raw_docs:
        rec = normalize_document(doc, today=ref_today, scraped_at=scraped_at)
        if cfg.open_for_comment_only and rec["comment_window_status"] not in ("OPEN", "OPEN_URGENT"):
            continue
        records.append(rec)

    summary = {
        "total_api_matches": total_available,
        "records_scanned": len(records),
        "published_from": cfg.published_from.isoformat() if cfg.published_from else None,
        "published_to": cfg.published_to.isoformat() if cfg.published_to else None,
        "agencies_filter": list(cfg.agencies),
        "document_types_filter": list(cfg.document_types),
        "reference_date": ref_today.isoformat(),
        "scraped_at": scraped_at,
    }
    return records, summary, cfg


def finalize_records(
    records: list[dict[str, Any]],
    summary: dict[str, Any],
    cfg: Any,
    prior_state: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any] | None]:
    """Apply delta tracking (if enabled) and urgency filter. Returns (emitted, summary, new_state)."""
    new_state: dict[str, Any] | None = None
    delta_counts: dict[str, int] | None = None
    if cfg.enable_delta_tracking:
        emitted, new_state, delta_counts = apply_delta(
            records, normalize_state(prior_state), baseline_mode=cfg.baseline_mode
        )
    else:
        emitted = [dict(r, delta_status="untracked", changed_fields=[]) for r in records]

    if cfg.urgency_tiers:
        emitted = [r for r in emitted if r.get("urgency_tier") in cfg.urgency_tiers]

    out = dict(summary)
    out.update(
        {
            "records_returned": len(emitted),
            "priority_breakdown": dict(Counter(r["compliance_priority"] for r in emitted)),
            "urgency_breakdown": dict(Counter(r["urgency_tier"] for r in emitted)),
            "comment_window_breakdown": dict(Counter(r["comment_window_status"] for r in emitted)),
            "delta_tracking": cfg.enable_delta_tracking,
            "baseline_mode": cfg.baseline_mode,
            "delta_counts": delta_counts,
            "urgency_filter": list(cfg.urgency_tiers),
            "state_documents_tracked": len(new_state["documents"]) if new_state else None,
        }
    )
    return emitted, out, new_state


def run_scan(
    raw_input: dict[str, Any] | None,
    client: Any | None = None,
    today: date | None = None,
    prior_state: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Backward-compatible scan (delta state passed in-memory; not persisted here)."""
    records, summary, cfg = scan_records(raw_input, client=client, today=today)
    emitted, out, _ = finalize_records(records, summary, cfg, prior_state)
    return emitted, out


def run_scan_with_state(
    raw_input: dict[str, Any] | None,
    prior_state: dict[str, Any] | None,
    client: Any | None = None,
    today: date | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any] | None]:
    records, summary, cfg = scan_records(raw_input, client=client, today=today)
    return finalize_records(records, summary, cfg, prior_state)


async def _run_apify_mode() -> None:
    from apify import Actor  # type: ignore[import-not-found]

    async with Actor:
        raw_input = await Actor.get_input() or {}
        records, summary, cfg = scan_records(raw_input)
        prior_state = None
        state_store = None
        if cfg.enable_delta_tracking:
            state_store = await Actor.open_key_value_store(name=APIFY_STATE_STORE_NAME)
            prior_state = await state_store.get_value(APIFY_STATE_KEY)
            if prior_state is None:
                # Fall back to state left in this run's default store (older builds).
                prior_state = await Actor.get_value(APIFY_STATE_KEY)
        emitted, summary, new_state = finalize_records(records, summary, cfg, prior_state)
        if emitted:
            await Actor.push_data(emitted)
        if new_state is not None:
            if state_store is None:
                state_store = await Actor.open_key_value_store(name=APIFY_STATE_STORE_NAME)
            await state_store.set_value(APIFY_STATE_KEY, new_state)
            # Mirror into the run's default store for easy inspection in Console.
            await Actor.set_value(APIFY_STATE_KEY, new_state)
        await Actor.set_value("OUTPUT_SUMMARY", summary)
        await Actor.set_value(
            "DIGEST_MARKDOWN", build_markdown_digest(emitted, summary), content_type="text/markdown"
        )
        await Actor.set_value("SLACK_BLOCKS", build_slack_blocks(emitted, summary))
        Actor.log.info(
            f"Emitted {summary['records_returned']} records (scanned {summary['records_scanned']}, "
            f"API matches {summary['total_api_matches']}, delta={summary['delta_counts']})."
        )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="US Federal Register Regulatory Compliance & Horizon Scanner (local mode)"
    )
    parser.add_argument("--input", dest="input_path", default="sample_input.json",
                        help="Path to JSON input file (default: sample_input.json)")
    parser.add_argument("--output-json", dest="output_json", default="sample_output.json",
                        help="Path to write normalized JSON output (default: sample_output.json)")
    parser.add_argument("--output-csv", dest="output_csv", default="sample_output.csv",
                        help="Path to write flattened CSV output (default: sample_output.csv)")
    parser.add_argument("--output-markdown", dest="output_markdown", default=None,
                        help="Path to write executive Markdown brief")
    parser.add_argument("--output-slack", dest="output_slack", default=None,
                        help="Path to write Slack Block Kit JSON payload")
    parser.add_argument("--state-file", dest="state_file", default=None,
                        help=f"Local JSON delta state file (default when delta enabled: {DEFAULT_STATE_FILE})")
    parser.add_argument("--delta", action="store_true",
                        help="Enable delta tracking regardless of input JSON")
    parser.add_argument("--baseline", action="store_true",
                        help="Baseline mode: seed state and mark emitted records as 'baseline'")
    parser.add_argument("--local", action="store_true",
                        help="Force local CLI execution even if APIFY_IS_AT_HOME is set")
    return parser


def _run_cli_mode(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)

    input_file = Path(args.input_path)
    if not input_file.exists():
        print(f"ERROR: Input file not found: {input_file}", file=sys.stderr)
        return 2
    with input_file.open("r", encoding="utf-8") as fh:
        raw_input = json.load(fh)
    if not isinstance(raw_input, dict):
        print("ERROR: Input JSON must be an object", file=sys.stderr)
        return 2
    if args.delta or args.baseline:
        raw_input["enableDeltaTracking"] = True
    if args.baseline:
        raw_input["baselineMode"] = True

    try:
        records, summary, cfg = scan_records(raw_input)
    except InputValidationError as exc:
        print(f"ERROR: invalid input: {exc}", file=sys.stderr)
        return 2

    state_path = args.state_file or (DEFAULT_STATE_FILE if cfg.enable_delta_tracking else None)
    prior_state = load_state_file(state_path) if (state_path and cfg.enable_delta_tracking) else None
    emitted, summary, new_state = finalize_records(records, summary, cfg, prior_state)
    if new_state is not None and state_path:
        save_state_file(new_state, state_path)
        summary["state_file"] = str(state_path)

    if args.output_json:
        write_json(emitted, args.output_json)
    if args.output_csv:
        write_csv(emitted, args.output_csv)
    if args.output_markdown:
        write_text(build_markdown_digest(emitted, summary), args.output_markdown)
    if args.output_slack:
        write_slack_json(build_slack_blocks(emitted, summary), args.output_slack)

    print(json.dumps(summary, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    cli_args = list(sys.argv[1:] if argv is None else argv)
    use_apify = os.environ.get("APIFY_IS_AT_HOME") == "1" and "--local" not in cli_args
    if use_apify:
        asyncio.run(_run_apify_mode())
        return 0
    return _run_cli_mode(cli_args)


if __name__ == "__main__":
    raise SystemExit(main())
