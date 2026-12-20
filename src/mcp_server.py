"""Zero-dependency stdio MCP server (JSON-RPC 2.0, newline-delimited JSON) for the scanner.

Run:  python3 -m src.mcp_server

Implements: initialize, notifications/initialized (no response), ping, tools/list, tools/call.
Tools:
  - scan_federal_register
  - get_critical_deadlines
  - generate_compliance_digest
Read-only: never writes state files; delta tracking is disabled for MCP calls.
"""

from __future__ import annotations

import json
import sys
from datetime import date
from typing import Any, Callable, TextIO

from .digests import build_markdown_digest, build_slack_blocks
from .main import run_scan
from .normalizer import InputValidationError

SERVER_NAME = "federal-register-compliance-scanner"
SERVER_VERSION = "0.2.0"
SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL = "2024-11-05"

_FILTER_PROPS: dict[str, Any] = {
    "query": {"type": "string", "description": "Full-text keyword/phrase (optional)."},
    "agencies": {
        "type": "array",
        "items": {"type": "string"},
        "description": "Federal Register agency slugs, e.g. 'food-and-drug-administration'.",
    },
    "documentTypes": {
        "type": "array",
        "items": {"type": "string", "enum": ["RULE", "PRORULE", "NOTICE", "PRESDOCU"]},
        "description": "Defaults to RULE + PRORULE.",
    },
    "cfrTitle": {"type": "integer", "minimum": 1, "maximum": 50},
    "cfrPart": {"type": "string", "description": "Requires cfrTitle."},
    "lookbackDays": {"type": "integer", "minimum": 1, "maximum": 3650, "description": "Default 30."},
    "publishedFrom": {"type": "string", "description": "YYYY-MM-DD"},
    "publishedTo": {"type": "string", "description": "YYYY-MM-DD"},
    "significantOnly": {"type": "boolean"},
    "openForCommentOnly": {"type": "boolean"},
    "maxResults": {"type": "integer", "minimum": 1, "maximum": 1000, "description": "Default 50."},
}
_FILTER_KEYS = tuple(_FILTER_PROPS.keys())

TOOLS: list[dict[str, Any]] = [
    {
        "name": "scan_federal_register",
        "description": (
            "Scan US Federal Register rules/proposed rules/notices with agency, keyword, CFR, "
            "lookback and urgency filters. Returns normalized records with CFR citations, docket IDs, "
            "deadline countdowns and urgency_tier (critical/soon/watch)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                **_FILTER_PROPS,
                "urgencyTiers": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["critical", "soon", "watch"]},
                    "description": "Keep only records in these urgency tiers.",
                },
            },
        },
    },
    {
        "name": "get_critical_deadlines",
        "description": (
            "Return Federal Register items whose nearest upcoming comment-close or effective date is "
            "within 7 days (critical) or 8-30 days (soon), soonest first."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                **_FILTER_PROPS,
                "includeSoon": {
                    "type": "boolean",
                    "description": "Include 'soon' (8-30 day) items as well as 'critical'. Default true.",
                },
            },
        },
    },
    {
        "name": "generate_compliance_digest",
        "description": (
            "Generate an executive Markdown compliance brief and/or a Slack Block Kit JSON payload "
            "for a Federal Register query, grouped by urgency tier."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                **_FILTER_PROPS,
                "urgencyTiers": {
                    "type": "array",
                    "items": {"type": "string", "enum": ["critical", "soon", "watch"]},
                },
                "format": {
                    "type": "string",
                    "enum": ["markdown", "slack", "both"],
                    "description": "Which digest format(s) to return. Default both.",
                },
            },
        },
    },
]


def _filters(args: dict[str, Any]) -> dict[str, Any]:
    out = {k: args[k] for k in _FILTER_KEYS if k in args}
    out.setdefault("maxResults", 50)
    return out


class McpServer:
    def __init__(self, scanner: Callable[..., tuple[list[dict[str, Any]], dict[str, Any]]] = run_scan,
                 today: date | None = None) -> None:
        self.scanner = scanner
        self.today = today

    # ---- tools -----------------------------------------------------------------
    def tool_scan(self, args: dict[str, Any]) -> dict[str, Any]:
        raw = _filters(args)
        if "urgencyTiers" in args:
            raw["urgencyTiers"] = args["urgencyTiers"]
        records, summary = self.scanner(raw, today=self.today)
        return {"summary": summary, "records": records}

    def tool_deadlines(self, args: dict[str, Any]) -> dict[str, Any]:
        raw = _filters(args)
        include_soon = args.get("includeSoon", True)
        if not isinstance(include_soon, bool):
            raise InputValidationError("includeSoon must be a boolean")
        raw["urgencyTiers"] = ["critical", "soon"] if include_soon else ["critical"]
        # Fetch a broad set, then filter; deadlines can belong to older publications.
        raw["maxResults"] = max(int(raw.get("maxResults", 50)), 100) if "maxResults" not in args else raw["maxResults"]
        records, summary = self.scanner(raw, today=self.today)
        order = {"critical": 0, "soon": 1}
        records = sorted(
            records,
            key=lambda r: (order.get(r.get("urgency_tier"), 9), r.get("days_until_next_deadline") or 0),
        )
        return {"summary": summary, "records": records}

    def tool_digest(self, args: dict[str, Any]) -> dict[str, Any]:
        fmt = args.get("format", "both")
        if fmt not in ("markdown", "slack", "both"):
            raise InputValidationError("format must be one of markdown, slack, both")
        raw = _filters(args)
        if "urgencyTiers" in args:
            raw["urgencyTiers"] = args["urgencyTiers"]
        records, summary = self.scanner(raw, today=self.today)
        out: dict[str, Any] = {"summary": summary}
        if fmt in ("markdown", "both"):
            out["markdown"] = build_markdown_digest(records, summary, generated_on=self.today)
        if fmt in ("slack", "both"):
            out["slack"] = build_slack_blocks(records, summary, generated_on=self.today)
        return out

    # ---- JSON-RPC ----------------------------------------------------------------
    @staticmethod
    def _error(req_id: Any, code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    def handle(self, msg: Any) -> dict[str, Any] | None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
            return self._error(msg.get("id") if isinstance(msg, dict) else None, -32600, "Invalid Request")
        method = msg["method"]
        is_notification = "id" not in msg
        req_id = msg.get("id")
        params = msg.get("params") or {}

        if is_notification:
            return None  # notifications/initialized, notifications/cancelled, etc.

        if method == "initialize":
            requested = params.get("protocolVersion") if isinstance(params, dict) else None
            version = requested if requested in SUPPORTED_PROTOCOLS else DEFAULT_PROTOCOL
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    "instructions": "Read-only US Federal Register compliance scanner (public-domain data).",
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
        if method == "tools/call":
            if not isinstance(params, dict):
                return self._error(req_id, -32602, "Invalid params")
            name = params.get("name")
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                return self._error(req_id, -32602, "arguments must be an object")
            handlers = {
                "scan_federal_register": self.tool_scan,
                "get_critical_deadlines": self.tool_deadlines,
                "generate_compliance_digest": self.tool_digest,
            }
            if name not in handlers:
                return self._error(req_id, -32602, f"Unknown tool: {name}")
            try:
                result = handlers[name](args)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
                        "structuredContent": result,
                        "isError": False,
                    },
                }
            except InputValidationError as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": f"Invalid arguments: {exc}"}], "isError": True},
                }
            except Exception as exc:  # network / upstream errors
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": f"Tool error: {type(exc).__name__}: {exc}"}],
                               "isError": True},
                }
        return self._error(req_id, -32601, f"Method not found: {method}")

    def serve(self, stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout) -> None:
        for line in stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                resp: dict[str, Any] | None = self._error(None, -32700, "Parse error")
            else:
                if isinstance(msg, list):  # batch
                    responses = [r for r in (self.handle(m) for m in msg) if r is not None]
                    resp = responses or None
                else:
                    resp = self.handle(msg)
            if resp is not None:
                stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                stdout.flush()


def main() -> int:
    McpServer().serve()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
