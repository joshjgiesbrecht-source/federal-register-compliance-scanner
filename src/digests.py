"""Ready-to-use compliance digest outputs: executive Markdown brief + Slack Block Kit payload."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

TIERS = ("critical", "soon", "watch")
TIER_LABELS = {
    "critical": "CRITICAL - deadline within 7 days",
    "soon": "SOON - deadline in 8-30 days",
    "watch": "WATCH - later (>30 days) or no upcoming deadline",
}
TIER_EMOJI = {"critical": ":rotating_light:", "soon": ":hourglass_flowing_sand:", "watch": ":eyes:"}

# Slack Block Kit limits (https://api.slack.com/reference/block-kit/blocks)
SLACK_MAX_BLOCKS = 50
SLACK_HEADER_MAX = 150
SLACK_SECTION_MAX = 3000
MAX_ITEMS_PER_TIER_IN_SLACK = 5
MAX_ITEMS_PER_TIER_IN_MARKDOWN = 25

URGENCY_RULE = (
    "Urgency = nearest upcoming (today or later) comment-close or effective date: "
    "critical 0-7 days, soon 8-30 days, watch >30 days or no upcoming deadline. "
    "Past/closed deadlines never count as critical."
)


def _counts(records: list[dict[str, Any]], key: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in records:
        k = str(r.get(key) or "n/a")
        out[k] = out.get(k, 0) + 1
    return out


def group_by_tier(records: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = {t: [] for t in TIERS}
    for r in records:
        groups.get(r.get("urgency_tier") or "watch", groups["watch"]).append(r)
    for t in TIERS:
        groups[t].sort(
            key=lambda r: (
                r.get("days_until_next_deadline") is None,
                r.get("days_until_next_deadline") if r.get("days_until_next_deadline") is not None else 0,
                r.get("publication_date") or "",
            )
        )
    return groups


def _deadline_text(r: dict[str, Any]) -> str:
    kind = r.get("next_deadline_type")
    days = r.get("days_until_next_deadline")
    if kind == "comment_close":
        return f"comments close {r.get('comments_close_on')} ({days}d)"
    if kind == "effective_date":
        return f"effective {r.get('effective_on')} ({days}d)"
    if r.get("comments_close_on"):
        return f"comment period closed {r.get('comments_close_on')}"
    if r.get("effective_on"):
        return f"effective date passed {r.get('effective_on')}"
    return "no deadline listed"


def _agencies(r: dict[str, Any]) -> str:
    return ", ".join(r.get("agency_names") or []) or "Unknown agency"


def _cfr(r: dict[str, Any]) -> str:
    return ", ".join(r.get("cfr_citations") or []) or "-"


def _dockets(r: dict[str, Any]) -> str:
    return ", ".join(r.get("docket_ids") or []) or "-"


def _delta_tag(r: dict[str, Any]) -> str:
    status = r.get("delta_status") or "untracked"
    if status == "changed" and r.get("changed_fields"):
        return f"changed ({', '.join(r['changed_fields'])})"
    return status


def _md_escape(text: str) -> str:
    return (text or "").replace("[", "\\[").replace("]", "\\]").replace("|", "\\|")


def build_markdown_digest(
    records: list[dict[str, Any]],
    summary: dict[str, Any] | None = None,
    title: str = "Federal Register Compliance Brief",
    generated_on: date | None = None,
) -> str:
    """Executive Markdown brief grouped by urgency tier."""
    summary = summary or {}
    gen = (generated_on or date.today()).isoformat()
    groups = group_by_tier(records)
    delta_counts = _counts(records, "delta_status")

    lines = [
        f"# {title}",
        "",
        f"_Generated {gen} - source: Federal Register API v1 (federalregister.gov)_",
        "",
        "## Executive summary",
        "",
        f"- Records in this brief: **{len(records)}**"
        + (f" (API matches for query: {summary['total_api_matches']})" if "total_api_matches" in summary else ""),
        f"- Critical: **{len(groups['critical'])}** | Soon: **{len(groups['soon'])}** | Watch: **{len(groups['watch'])}**",
        "- Delta status: " + (", ".join(f"{k}: {v}" for k, v in sorted(delta_counts.items())) or "n/a"),
    ]
    if summary.get("published_from"):
        window = f"{summary.get('published_from')} to {summary.get('published_to') or 'latest'}"
        lines.append(f"- Publication window: {window}")
    if summary.get("agencies_filter"):
        lines.append(f"- Agency filter: {', '.join(summary['agencies_filter'])}")
    lines += ["", f"_{URGENCY_RULE}_", ""]

    for tier in TIERS:
        items = groups[tier]
        lines += [f"## {TIER_LABELS[tier]} ({len(items)})", ""]
        if not items:
            lines += ["_None._", ""]
            continue
        for r in items[:MAX_ITEMS_PER_TIER_IN_MARKDOWN]:
            link = r.get("html_url") or ""
            title_txt = _md_escape(r.get("title") or "(untitled)")
            head = f"[{title_txt}]({link})" if link else title_txt
            lines.append(f"- **{head}** - {_agencies(r)} | {r.get('document_type') or ''}")
            lines.append(
                f"  - Doc {r.get('document_number')} ({r.get('citation') or 'n/a'}), "
                f"published {r.get('publication_date')}; {_deadline_text(r)}"
            )
            lines.append(
                f"  - CFR: {_cfr(r)} | Docket: {_dockets(r)} | "
                f"Significant: {r.get('significant') if r.get('significant') is not None else 'n/a'} | "
                f"Delta: {_delta_tag(r)}"
            )
        if len(items) > MAX_ITEMS_PER_TIER_IN_MARKDOWN:
            lines.append(f"- _...and {len(items) - MAX_ITEMS_PER_TIER_IN_MARKDOWN} more (see CSV/JSON output)._")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: max(0, limit - 1)].rstrip() + "\u2026"


def _slack_escape(text: str) -> str:
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _slack_item(r: dict[str, Any]) -> str:
    title = _truncate(_slack_escape(r.get("title") or "(untitled)"), 220)
    url = r.get("html_url") or ""
    head = f"<{url}|{title}>" if url.startswith("https://") else f"*{title}*"
    return (
        f"\u2022 {head}\n"
        f"   {_slack_escape(_agencies(r))} | {_deadline_text(r)} | "
        f"CFR: {_slack_escape(_cfr(r))} | Docket: {_slack_escape(_dockets(r))} | {_delta_tag(r)}"
    )


def build_slack_blocks(
    records: list[dict[str, Any]],
    summary: dict[str, Any] | None = None,
    title: str = "Federal Register Compliance Digest",
    generated_on: date | None = None,
) -> dict[str, Any]:
    """Slack Block Kit payload {"text", "blocks"} for Incoming Webhooks / n8n / Make."""
    summary = summary or {}
    gen = (generated_on or date.today()).isoformat()
    groups = group_by_tier(records)
    delta_counts = _counts(records, "delta_status")

    blocks: list[dict[str, Any]] = [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": _truncate(title, SLACK_HEADER_MAX), "emoji": True},
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": _truncate(
                    f"*{len(records)} record(s)* in this digest"
                    + (f" (API matches: {summary['total_api_matches']})" if "total_api_matches" in summary else "")
                    + f"\n{TIER_EMOJI['critical']} Critical: *{len(groups['critical'])}*   "
                    f"{TIER_EMOJI['soon']} Soon: *{len(groups['soon'])}*   "
                    f"{TIER_EMOJI['watch']} Watch: *{len(groups['watch'])}*"
                    + "\nDelta: "
                    + (", ".join(f"{k} {v}" for k, v in sorted(delta_counts.items())) or "n/a"),
                    SLACK_SECTION_MAX,
                ),
            },
        },
        {"type": "divider"},
    ]

    for tier in ("critical", "soon"):
        items = groups[tier]
        if not items:
            continue
        shown = items[:MAX_ITEMS_PER_TIER_IN_SLACK]
        text = f"*{TIER_EMOJI[tier]} {TIER_LABELS[tier]}* ({len(items)})\n" + "\n".join(
            _slack_item(r) for r in shown
        )
        if len(items) > len(shown):
            text += f"\n_...and {len(items) - len(shown)} more._"
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": _truncate(text, SLACK_SECTION_MAX)}})

    if groups["watch"]:
        names = "; ".join(
            _truncate(_slack_escape(r.get("title") or ""), 80) for r in groups["watch"][:3]
        )
        blocks.append(
            {
                "type": "section",
                "text": {
                    "type": "mrkdwn",
                    "text": _truncate(
                        f"*{TIER_EMOJI['watch']} {TIER_LABELS['watch']}* ({len(groups['watch'])})\n{names}"
                        + (" ..." if len(groups["watch"]) > 3 else ""),
                        SLACK_SECTION_MAX,
                    ),
                },
            }
        )

    blocks.append(
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": _truncate(
                        f"Generated {gen} | Source: federalregister.gov API v1 | {URGENCY_RULE}",
                        SLACK_SECTION_MAX,
                    ),
                }
            ],
        }
    )
    blocks = blocks[:SLACK_MAX_BLOCKS]

    fallback = (
        f"{title}: {len(records)} record(s) - "
        f"{len(groups['critical'])} critical, {len(groups['soon'])} soon, {len(groups['watch'])} watch"
    )
    return {"text": fallback, "blocks": blocks}


def write_text(content: str, path: str | Path) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p


def write_slack_json(payload: dict[str, Any], path: str | Path) -> Path:
    return write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", path)
