"""Live smoke tests against federalregister.gov/api/v1 (network) + real MCP subprocess."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from src.digests import SLACK_MAX_BLOCKS, build_markdown_digest, build_slack_blocks
from src.main import run_scan_with_state
from src.delta import load_state_file, save_state_file

ROOT = Path(__file__).resolve().parent.parent
LIVE_INPUT = {
    "agencies": ["food-and-drug-administration", "securities-and-exchange-commission"],
    "documentTypes": ["RULE", "PRORULE"],
    "lookbackDays": 45,
    "maxResults": 25,
    "enableDeltaTracking": True,
}


def mcp_exchange(requests: list[dict]) -> list[dict]:
    payload = "".join(json.dumps(r) + "\n" for r in requests)
    proc = subprocess.run(
        [sys.executable, "-m", "src.mcp_server"],
        input=payload, capture_output=True, text=True, cwd=ROOT, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    return [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]


class TestLiveFederalRegisterSmoke(unittest.TestCase):
    def test_live_fetch_returns_structured_records(self) -> None:
        records, summary, _ = run_scan_with_state(
            {"documentTypes": ["RULE", "PRORULE"], "lookbackDays": 30, "maxResults": 3}, None
        )
        self.assertGreaterEqual(len(records), 1)
        self.assertLessEqual(len(records), 3)
        self.assertGreater(summary["total_api_matches"], 0)
        first = records[0]
        self.assertTrue(first["document_number"])
        self.assertTrue(first["html_url"].startswith("https://www.federalregister.gov/"))
        self.assertIn(first["urgency_tier"], ("critical", "soon", "watch"))

    def test_live_delta_urgency_and_digests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "delta_state.json"
            r1, s1, st1 = run_scan_with_state(LIVE_INPUT, load_state_file(state))
            save_state_file(st1, state)
            r2, s2, st2 = run_scan_with_state(LIVE_INPUT, load_state_file(state))
            save_state_file(st2, state)
            print(f"\nLIVE delta run1 emitted={len(r1)} counts={s1['delta_counts']} "
                  f"urgency={s1['urgency_breakdown']}")
            print(f"LIVE delta run2 emitted={len(r2)} counts={s2['delta_counts']}")
            self.assertGreater(len(r1), 0)
            self.assertTrue(all(r["delta_status"] == "new" for r in r1))
            self.assertEqual(len(r2), 0)
            self.assertEqual(s2["delta_counts"]["unchanged"], len(r1))
            for r in r1:
                self.assertIn(r["urgency_tier"], ("critical", "soon", "watch"))
                d = r["days_until_next_deadline"]
                if r["urgency_tier"] == "critical":
                    self.assertTrue(d is not None and 0 <= d <= 7)
                if r["urgency_tier"] == "soon":
                    self.assertTrue(d is not None and 8 <= d <= 30)
            md = build_markdown_digest(r1, s1)
            self.assertIn("## CRITICAL", md)
            slack = build_slack_blocks(r1, s1)
            self.assertLessEqual(len(slack["blocks"]), SLACK_MAX_BLOCKS)

    def test_live_mcp_subprocess(self) -> None:
        responses = mcp_exchange([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                        "clientInfo": {"name": "smoke", "version": "0"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "get_critical_deadlines",
                        "arguments": {"lookbackDays": 60, "maxResults": 100}}},
        ])
        self.assertEqual([r["id"] for r in responses], [1, 2, 3])  # notification produced no response
        self.assertEqual(len(responses[1]["result"]["tools"]), 3)
        result = responses[2]["result"]
        self.assertFalse(result["isError"])
        recs = result["structuredContent"]["records"]
        print(f"LIVE MCP get_critical_deadlines returned {len(recs)} critical/soon records; "
              f"summary={result['structuredContent']['summary']['urgency_breakdown']}")
        for r in recs:
            self.assertIn(r["urgency_tier"], ("critical", "soon"))
            self.assertTrue(r["html_url"].startswith("https://www.federalregister.gov/"))


if __name__ == "__main__":
    unittest.main()
