# US Federal Register Regulatory Compliance & Horizon Scanner (v0.2, hardened)

> **Status:** v0.2.0 release candidate (unpublished). Not yet published to Apify Store or GitHub.

Turns the official public-domain **US Federal Register API v1** (`https://www.federalregister.gov/api/v1/documents.json`, no API key, no login) into a compliance-monitoring workflow: normalized CFR/docket metadata, deadline countdowns, **urgency tiers**, **cross-run delta tracking (new/changed only)**, and **ready-to-use Markdown + Slack Block Kit digests**. Ships with a **stdio MCP server** and **n8n / Make templates** for distribution beyond Apify Store search.

## Why it beats calling the raw API
| Capability | Raw Federal Register API | This actor |
|---|---|---|
| New vs. already-seen items | You must store and diff yourself | `delta_status` = new / changed / baseline; unchanged items suppressed; `changed_fields` lists what changed |
| Deadline math | Raw dates only | `days_until_comment_close`, `days_until_effective_date`, `next_deadline_type`, `urgency_tier` |
| Deliverables | JSON pages | JSON, CSV, executive Markdown brief, Slack Block Kit payload (also saved to KV as `DIGEST_MARKDOWN`, `SLACK_BLOCKS`) |
| AI-agent access | Build your own client | Local MCP server with 3 tools |
| Automation | Build your own | n8n + Make templates |

## Urgency rule (`src/normalizer.py::compute_urgency`)
Only **upcoming** deadlines count (comment close or effective date with days >= 0 relative to the run date). The nearest upcoming deadline decides the tier:
- `critical`: 0-7 days (today counts)
- `soon`: 8-30 days
- `watch`: >30 days, or no upcoming deadline (no dates, or all deadlines already passed). Past/closed deadlines are never `critical`.

`compliance_priority` (HIGH/MEDIUM/LOW, v0.1 logic) is kept for backward compatibility.

## Delta tracking (`src/delta.py`)
- Keyed by `document_number`; fingerprint = SHA-256 of canonical `effective_on`, `comments_close_on`, `significant`, `cfr_references`, `docket_ids`, `action`, `title` (list order ignored).
- First tracked run emits all as `new`. Later runs emit only `new` and `changed` (with `changed_fields`).
- `baselineMode: true` (requires `enableDeltaTracking`): seeds/updates state and emits every record as `baseline`, so onboarding doesn't flood alerts.
- State: local `--state-file` (default `delta_state.json` when delta enabled), or Apify key-value store key `DELTA_STATE` when `APIFY_IS_AT_HOME=1`.
- Caveat: urgency/day counters are recomputed each run and are **not** part of the fingerprint, so a deadline merely getting closer does not mark an item `changed`. Use `urgencyTiers` filters for deadline alerts.

## Input parameters
All v0.1 filters (`query`, `agencies`, `documentTypes`, `cfrTitle`, `cfrPart`, `lookbackDays`, `publishedFrom`, `publishedTo`, `significantOnly`, `openForCommentOnly`, `maxResults`, `order`) plus:
| Field | Type | Default | Description |
|---|---|---|---|
| `urgencyTiers` | string[] | `[]` | Keep only `critical` / `soon` / `watch` |
| `enableDeltaTracking` | boolean | `false` | Emit only new/changed vs. prior state |
| `baselineMode` | boolean | `false` | Seed state, mark all as `baseline` |

## Local CLI ($0, no Apify account)
```bash
cd federal-register-compliance-scanner

# Full scan + all four outputs (sample_input.json has enableDeltaTracking=true)
python3 -m src --local --input sample_input.json --state-file .local/fr_state.json \
  --output-json sample_output.json --output-csv sample_output.csv \
  --output-markdown sample_digest.md --output-slack sample_slack_blocks.json

# Onboarding baseline (no alert flood), then scheduled delta runs
python3 -m src --local --input sample_input.json --baseline --state-file .local/fr_state.json --output-json .local/baseline.json
python3 -m src --local --input sample_input.json --state-file .local/fr_state.json --output-json .local/delta.json --output-slack .local/delta_slack.json

# MCP server (stdio JSON-RPC)
python3 -m src.mcp_server
```
CLI flags: `--delta` / `--baseline` force delta/baseline regardless of the input JSON.

## MCP server (`src/mcp_server.py`)
Zero-dependency, newline-delimited JSON-RPC 2.0 over stdio. Handles `initialize`, `notifications/initialized`, `ping`, `tools/list`, `tools/call`. Read-only (never writes state).

| Tool | Purpose |
|---|---|
| `scan_federal_register` | Filtered scan (agency/keyword/CFR/lookback/`urgencyTiers`) -> structured records |
| `get_critical_deadlines` | `critical` (+ `soon` unless `includeSoon: false`) items, soonest first |
| `generate_compliance_digest` | Markdown brief and/or Slack Block Kit JSON (`format`: markdown / slack / both) |

Claude Desktop / MCP client config snippet:
```json
{
  "mcpServers": {
    "federal-register-compliance": {
      "command": "python3",
      "args": ["-m", "src.mcp_server"],
      "cwd": "/path/to/federal-register-compliance-scanner"
    }
  }
}
```

## Workflow templates (`templates/`)
- `templates/n8n-weekly-agency-watchlist-digest.json`: Weekly Schedule -> Apify run-sync HTTP request (delta on) -> drop baseline -> Code node builds Markdown + Slack payload -> Slack Incoming Webhook + Markdown file -> Email.
- `templates/make-critical-comment-deadline-alert.json`: scheduled trigger placeholder -> Apify run-sync HTTP request (`urgencyTiers: ["critical"]`, delta on) -> iterator -> filter `urgency_tier == critical` and not baseline -> Slack webhook alert.
- Both are structurally validated JSON with placeholders (`YOUR_APIFY_USERNAME`, webhook URLs). They have **not** been imported into n8n/Make (no accounts), so import compatibility is unverified.

## Tests
```bash
python3 -m unittest tests/test_unit.py -v        # offline deterministic
python3 -m unittest tests/test_smoke_live.py -v  # live API + real MCP subprocess
```

## Target buyer, pricing, kill risks
- **Buyers:** lean GRC/compliance teams (fintech, medtech/pharma, environmental), regulatory law/policy firms tracking comment deadlines, RegTech/AI-agent builders.
- **WTP proof:** Bloomberg Regology $1,700/user/mo (https://complianceofficer.ai/alternatives/regology); RegWatch from $799/mo (https://www.regwatch.io/blog/best-regulatory-horizon-scanning-tools); ComplianceOfficer.ai $149-298/mo.
- **Proposed pricing (if approved):** pay-per-event ~$5 / 1,000 emitted records + small run-start fee, or $19-29/mo rental. Apify Store: $0 upfront, 80% creator share.
- **Kill risk 1 - free API substitution:** reduced by delta state, urgency triage and digests, but power users can still script the free API.
- **Kill risk 2 - modest organic Apify discovery:** only one dedicated Federal Register actor exists and it has 13 total users (https://apify.com/pink_comic/federal-register-search). MCP + n8n/Make templates are the off-Store channels; their actual traction is unproven.
- See `STORE_LISTING.md` and `VERIFICATION.md`.
