# Apify Store Listing Draft (unpublished)

**Title:** US Federal Register Compliance Monitor - Delta Alerts, Deadline Urgency, Slack Digests

**Short description:** Track new and changed Federal Register rules and proposed rules for your agencies. Get CFR citations, docket IDs, comment/effective-date countdowns, urgency tiers, and Slack-ready digests. Official public-domain data, no API key.

## Who it's for
- Compliance / GRC leads at fintechs, medtech and pharma companies, and environmental consultancies
- Regulatory attorneys and policy analysts who track comment deadlines
- Automation and AI-agent builders (n8n, Make, MCP clients) who need a clean regulatory feed

## What you get
- **Only what's new or changed.** Cross-run delta tracking (`enableDeltaTracking`) compares each document against the previous run and emits only new or changed items, with `changed_fields`. `baselineMode` seeds state without flooding alerts on the first run.
- **Deadline urgency.** `urgency_tier` is critical (0-7 days), soon (8-30 days) or watch, based on the nearest upcoming comment-close or effective date. Past deadlines are never flagged critical.
- **Structured compliance metadata.** CFR citations (structured + flattened), docket IDs, RINs, agencies, significant flag, comment window status.
- **Ready-to-send outputs.** Dataset JSON/CSV, an executive Markdown brief, and a Slack Block Kit payload for Incoming Webhooks.
- **Filters.** Agency slugs, keyword, document type, CFR title/part, date window or lookback days, significant-only, open-for-comment-only, urgency tiers.

## Compared with calling the Federal Register API directly
The API is free, but it returns raw pages. You would still need to store previous results, detect changes, compute deadline countdowns, and format alerts. This actor does that work and saves the digest formats.

## Sample output
See `sample_output.json`, `sample_output.csv`, `sample_digest.md`, `sample_slack_blocks.json` (real records from a live run on 2026-12-19 PT).

## Integrations
- **MCP:** `python3 -m src.mcp_server` exposes `scan_federal_register`, `get_critical_deadlines`, `generate_compliance_digest`.
- **n8n:** `templates/n8n-weekly-agency-watchlist-digest.json`
- **Make:** `templates/make-critical-comment-deadline-alert.json`

## Pricing options (proposal, not live)
- Pay per event: about $5 per 1,000 emitted records plus a small per-run start fee. Delta mode means users mostly pay for new/changed items.
- Monthly rental: $19-29/mo for scheduled monitoring.
- Apify Store terms: $0 upfront, 80% creator revenue share.

## Honest limits
- Covers US federal documents only.
- Day counters change daily but don't count as a "change" in delta mode. Use urgency filters for deadline alerts.
- Not legal advice. Always check the linked Federal Register document.
