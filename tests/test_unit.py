"""Deterministic unit tests for the hardened Federal Register Compliance Scanner (offline)."""

from __future__ import annotations

import csv
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

from src.client import build_query_params
from src.delta import TRACKED_FIELDS, apply_delta, empty_state, fingerprint, load_state_file, save_state_file
from src.digests import SLACK_MAX_BLOCKS, build_markdown_digest, build_slack_blocks
from src.main import finalize_records, run_scan
from src.mcp_server import McpServer
from src.normalizer import (
    CSV_COLUMNS,
    InputValidationError,
    compute_compliance_priority,
    compute_deadline_metrics,
    compute_urgency,
    format_cfr_citations,
    normalize_document,
    parse_and_validate_input,
    write_csv,
    write_json,
)

ROOT = Path(__file__).resolve().parent.parent
REF = date(2026, 12, 19)


def raw_doc(num: str, **over):
    d = {
        "document_number": num,
        "citation": f"91 FR {num[-3:]}",
        "title": f"Document {num}",
        "type": "Proposed Rule",
        "abstract": "Abstract.",
        "action": "Proposed rule.",
        "dates": "",
        "publication_date": "2026-12-15",
        "effective_on": None,
        "comments_close_on": "2027-02-19",
        "significant": None,
        "agencies": [{"name": "Food and Drug Administration", "slug": "food-and-drug-administration"}],
        "cfr_references": [{"title": 21, "part": "880", "chapter": None}],
        "docket_ids": [f"FDA-{num}"],
        "regulation_id_numbers": [],
        "topics": [],
        "html_url": f"https://www.federalregister.gov/d/{num}",
        "pdf_url": "",
        "body_html_url": "",
    }
    d.update(over)
    return d


class FakeClient:
    def __init__(self, docs):
        self.docs = docs

    def fetch_documents(self, cfg, today=None):
        return list(self.docs)[: cfg.max_results], len(self.docs)


def norm(docs):
    return [normalize_document(d, today=REF, scraped_at="2026-12-19T00:00:00+00:00") for d in docs]


class TestInputValidation(unittest.TestCase):
    def test_defaults(self) -> None:
        cfg = parse_and_validate_input({}, today=REF)
        self.assertEqual(cfg.document_types, ("RULE", "PRORULE"))
        self.assertEqual(cfg.published_from, date(2026, 11, 19))
        self.assertFalse(cfg.enable_delta_tracking)
        self.assertEqual(cfg.urgency_tiers, ())

    def test_rejects_invalid_document_type(self) -> None:
        with self.assertRaises(InputValidationError):
            parse_and_validate_input({"documentTypes": ["BADTYPE"]})

    def test_rejects_cfr_part_without_title(self) -> None:
        with self.assertRaises(InputValidationError):
            parse_and_validate_input({"cfrPart": "240"})

    def test_rejects_out_of_range_cfr_title(self) -> None:
        with self.assertRaises(InputValidationError):
            parse_and_validate_input({"cfrTitle": 99})

    def test_rejects_inverted_date_range(self) -> None:
        with self.assertRaises(InputValidationError):
            parse_and_validate_input({"publishedFrom": "2026-12-19", "publishedTo": "2026-12-01"})

    def test_rejects_invalid_max_results(self) -> None:
        for bad in (0, True):
            with self.assertRaises(InputValidationError):
                parse_and_validate_input({"maxResults": bad})

    def test_delta_and_urgency_flags(self) -> None:
        cfg = parse_and_validate_input(
            {"enableDeltaTracking": True, "baselineMode": True, "urgencyTiers": ["Critical", "soon"]}, today=REF
        )
        self.assertTrue(cfg.enable_delta_tracking and cfg.baseline_mode)
        self.assertEqual(cfg.urgency_tiers, ("critical", "soon"))
        with self.assertRaises(InputValidationError):
            parse_and_validate_input({"baselineMode": True})
        with self.assertRaises(InputValidationError):
            parse_and_validate_input({"urgencyTiers": ["urgent"]})
        with self.assertRaises(InputValidationError):
            parse_and_validate_input({"enableDeltaTracking": "yes"})


class TestQueryBuilder(unittest.TestCase):
    def test_builds_expected_params(self) -> None:
        cfg = parse_and_validate_input(
            {
                "query": "cybersecurity",
                "agencies": ["securities-and-exchange-commission"],
                "documentTypes": ["RULE"],
                "cfrTitle": 17,
                "cfrPart": "240",
                "significantOnly": True,
                "openForCommentOnly": True,
                "publishedFrom": "2026-11-01",
                "publishedTo": "2026-12-19",
            },
            today=REF,
        )
        params = build_query_params(cfg, page=2, per_page=25, today=REF)
        for expected in [
            ("conditions[term]", "cybersecurity"),
            ("conditions[agencies][]", "securities-and-exchange-commission"),
            ("conditions[type][]", "RULE"),
            ("conditions[cfr][title]", "17"),
            ("conditions[cfr][part]", "240"),
            ("conditions[significant]", "1"),
            ("conditions[comment_date][gte]", "2026-12-19"),
            ("page", "2"),
        ]:
            self.assertIn(expected, params)
        for field in ("effective_on", "comments_close_on", "cfr_references", "docket_ids", "significant"):
            self.assertIn(("fields[]", field), params)


class TestNormalizationAndTriage(unittest.TestCase):
    def test_format_cfr_citations_deduplicates(self) -> None:
        refs = [
            {"title": 21, "part": "880"},
            {"title": 21, "part": "880"},
            {"title": 40, "part": None, "chapter": "I"},
            {"title": 17},
        ]
        self.assertEqual(format_cfr_citations(refs), ["21 CFR 880", "40 CFR Ch. I", "17 CFR"])

    def test_deadline_metrics_and_priority(self) -> None:
        urgent = compute_deadline_metrics("2026-12-28", None, today=REF)
        self.assertEqual(urgent["comment_window_status"], "OPEN_URGENT")
        self.assertEqual(urgent["days_until_comment_close"], 9)
        self.assertEqual(compute_compliance_priority("Proposed Rule", False, "OPEN_URGENT", None, ["21 CFR 880"]), "HIGH")
        closed = compute_deadline_metrics("2026-11-01", "2027-01-05", today=REF)
        self.assertEqual(closed["comment_window_status"], "CLOSED")
        self.assertEqual(compute_compliance_priority("Rule", False, "CLOSED", 17, ["17 CFR 240"]), "HIGH")

    def test_normalize_structured_fields(self) -> None:
        rec = norm([raw_doc("2026-00001")])[0]
        self.assertEqual(rec["cfr_references"], [{"title": 21, "part": "880", "chapter": None}])
        self.assertEqual(rec["cfr_citations"], ["21 CFR 880"])
        self.assertEqual(rec["docket_ids"], ["FDA-2026-00001"])
        self.assertIsNone(rec["significant"])
        self.assertEqual(rec["delta_status"], "untracked")


class TestUrgencyMath(unittest.TestCase):
    def test_boundaries(self) -> None:
        cases = [
            (0, None, "critical"),
            (7, None, "critical"),
            (8, None, "soon"),
            (30, None, "soon"),
            (31, None, "watch"),
            (None, None, "watch"),
            (-1, None, "watch"),   # comment period closed -> never critical
            (-5, -2, "watch"),     # both past
            (-5, 3, "critical"),   # closed comments but effective date in 3 days
            (20, 2, "critical"),   # nearest upcoming wins
            (None, 45, "watch"),
        ]
        for c, e, expected in cases:
            with self.subTest(comment=c, effective=e):
                self.assertEqual(compute_urgency(c, e)["urgency_tier"], expected)

    def test_next_deadline_metadata_and_days_until_comment_close(self) -> None:
        u = compute_urgency(20, 2)
        self.assertEqual((u["next_deadline_type"], u["days_until_next_deadline"]), ("effective_date", 2))
        rec = norm([raw_doc("2026-00002", comments_close_on="2026-12-10")])[0]
        self.assertEqual(rec["days_until_comment_close"], -9)
        self.assertEqual(rec["comment_window_status"], "CLOSED")
        self.assertEqual(rec["urgency_tier"], "watch")
        rec2 = norm([raw_doc("2026-00003", comments_close_on=None)])[0]
        self.assertIsNone(rec2["days_until_comment_close"])

    def test_urgency_filter_in_run(self) -> None:
        docs = [
            raw_doc("2026-10001", comments_close_on="2026-12-22"),  # critical
            raw_doc("2026-10002", comments_close_on="2027-01-10"),  # soon
            raw_doc("2026-10003", comments_close_on="2027-06-01"),  # watch
        ]
        records, summary = run_scan({"urgencyTiers": ["critical", "soon"]}, client=FakeClient(docs), today=REF)
        self.assertEqual([r["document_number"] for r in records], ["2026-10001", "2026-10002"])
        self.assertEqual(summary["urgency_breakdown"], {"critical": 1, "soon": 1})


class TestDeltaTracking(unittest.TestCase):
    def setUp(self) -> None:
        self.docs = [raw_doc("2026-20001"), raw_doc("2026-20002")]

    def test_run1_new_run2_zero_then_changed(self) -> None:
        r1, s1, counts1 = apply_delta(norm(self.docs), empty_state())
        self.assertEqual([r["delta_status"] for r in r1], ["new", "new"])
        self.assertEqual(counts1["new"], 2)

        r2, s2, counts2 = apply_delta(norm(self.docs), s1)
        self.assertEqual(r2, [])
        self.assertEqual(counts2["unchanged"], 2)

        modified = [raw_doc("2026-20001", comments_close_on="2027-03-01"), self.docs[1], raw_doc("2026-20003")]
        r3, s3, counts3 = apply_delta(norm(modified), s2)
        by_num = {r["document_number"]: r for r in r3}
        self.assertEqual(set(by_num), {"2026-20001", "2026-20003"})
        self.assertEqual(by_num["2026-20001"]["delta_status"], "changed")
        self.assertEqual(by_num["2026-20001"]["changed_fields"], ["comments_close_on"])
        self.assertEqual(by_num["2026-20003"]["delta_status"], "new")
        self.assertEqual(len(s3["documents"]), 3)

    def test_other_tracked_metadata_changes(self) -> None:
        _, s1, _ = apply_delta(norm(self.docs), empty_state())
        changed = [raw_doc("2026-20001", significant=True, title="Retitled", cfr_references=[{"title": 21, "part": "11"}])]
        r, _, _ = apply_delta(norm(changed), s1)
        self.assertEqual(r[0]["delta_status"], "changed")
        self.assertEqual(r[0]["changed_fields"], ["significant", "cfr_references", "title"])
        self.assertEqual(set(TRACKED_FIELDS), {"effective_on", "comments_close_on", "significant",
                                               "cfr_references", "docket_ids", "action", "title"})

    def test_list_order_does_not_trigger_change(self) -> None:
        a = raw_doc("2026-20009", docket_ids=["A", "B"])
        b = raw_doc("2026-20009", docket_ids=["B", "A"])
        self.assertEqual(fingerprint(norm([a])[0]), fingerprint(norm([b])[0]))

    def test_baseline_mode_marks_all_and_seeds_state(self) -> None:
        r1, s1, _ = apply_delta(norm(self.docs), empty_state(), baseline_mode=True)
        self.assertEqual([r["delta_status"] for r in r1], ["baseline", "baseline"])
        self.assertEqual(len(s1["documents"]), 2)
        r2, _, _ = apply_delta(norm(self.docs + [raw_doc("2026-20004")]), s1)
        self.assertEqual([(r["document_number"], r["delta_status"]) for r in r2], [("2026-20004", "new")])

    def test_state_file_roundtrip_via_pipeline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            cfg = parse_and_validate_input({"enableDeltaTracking": True}, today=REF)
            recs = norm(self.docs)
            e1, summ1, st1 = finalize_records(recs, {}, cfg, load_state_file(path))
            save_state_file(st1, path)
            e2, summ2, st2 = finalize_records(recs, {}, cfg, load_state_file(path))
            self.assertEqual(len(e1), 2)
            self.assertEqual(e2, [])
            self.assertEqual(summ2["delta_counts"]["unchanged"], 2)

    def test_untracked_when_disabled(self) -> None:
        records, summary = run_scan({}, client=FakeClient(self.docs), today=REF)
        self.assertTrue(all(r["delta_status"] == "untracked" for r in records))
        self.assertFalse(summary["delta_tracking"])


class TestDigestsAndExports(unittest.TestCase):
    def setUp(self) -> None:
        self.records = norm([
            raw_doc("2026-30001", comments_close_on="2026-12-23"),
            raw_doc("2026-30002", comments_close_on="2027-01-12"),
            raw_doc("2026-30003", comments_close_on=None, type="Rule", effective_on="2027-04-01"),
        ])

    def test_markdown_sections(self) -> None:
        md = build_markdown_digest(self.records, {"total_api_matches": 3}, generated_on=REF)
        self.assertIn("## Executive summary", md)
        self.assertIn("## CRITICAL", md)
        self.assertIn("## SOON", md)
        self.assertIn("## WATCH", md)
        self.assertIn("21 CFR 880", md)
        self.assertIn("FDA-2026-30001", md)
        self.assertIn("https://www.federalregister.gov/d/2026-30001", md)

    def test_slack_block_kit_structure_and_limits(self) -> None:
        many = norm([raw_doc(f"2026-4{i:04d}", comments_close_on="2026-12-21", title="T" * 400) for i in range(60)])
        payload = build_slack_blocks(self.records + many, generated_on=REF)
        json.loads(json.dumps(payload))
        self.assertIsInstance(payload["text"], str)
        self.assertLessEqual(len(payload["blocks"]), SLACK_MAX_BLOCKS)
        self.assertEqual(payload["blocks"][0]["type"], "header")
        self.assertLessEqual(len(payload["blocks"][0]["text"]["text"]), 150)
        self.assertEqual(payload["blocks"][-1]["type"], "context")
        for b in payload["blocks"]:
            if b["type"] == "section":
                self.assertLessEqual(len(b["text"]["text"]), 3000)
        self.assertIn("<https://www.federalregister.gov/d/2026-30002|", json.dumps(payload))
        self.assertIn("<https://www.federalregister.gov/d/2026-4", json.dumps(payload))

    def test_json_csv_export_has_new_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            jp = write_json(self.records, Path(tmp) / "o.json")
            cp = write_csv(self.records, Path(tmp) / "o.csv")
            self.assertEqual(len(json.loads(jp.read_text())), 3)
            with cp.open(newline="", encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            self.assertEqual(list(rows[0].keys()), CSV_COLUMNS)
            for col in ("urgency_tier", "delta_status", "days_until_comment_close", "cfr_references", "docket_ids", "significant"):
                self.assertIn(col, rows[0])
            self.assertEqual(rows[0]["cfr_references"], "21 CFR 880")
            self.assertEqual(rows[0]["urgency_tier"], "critical")


class TestMcpServer(unittest.TestCase):
    def setUp(self) -> None:
        docs = [
            raw_doc("2026-50001", comments_close_on="2026-12-23"),
            raw_doc("2026-50002", comments_close_on="2027-01-12"),
            raw_doc("2026-50003", comments_close_on=None),
        ]
        fake = FakeClient(docs)
        self.server = McpServer(scanner=lambda raw, today=None: run_scan(raw, client=fake, today=REF), today=REF)

    def test_initialize_and_notification(self) -> None:
        r = self.server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                "params": {"protocolVersion": "2025-06-18"}})
        self.assertEqual(r["result"]["protocolVersion"], "2025-06-18")
        self.assertIn("tools", r["result"]["capabilities"])
        self.assertIsNone(self.server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_tools_list(self) -> None:
        r = self.server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = [t["name"] for t in r["result"]["tools"]]
        self.assertEqual(names, ["scan_federal_register", "get_critical_deadlines", "generate_compliance_digest"])

    def test_tools_call_mocked(self) -> None:
        r = self.server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                "params": {"name": "scan_federal_register", "arguments": {"urgencyTiers": ["critical"]}}})
        data = r["result"]["structuredContent"]
        self.assertEqual([x["document_number"] for x in data["records"]], ["2026-50001"])
        self.assertFalse(r["result"]["isError"])

        r = self.server.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                                "params": {"name": "get_critical_deadlines", "arguments": {}}})
        self.assertEqual([x["urgency_tier"] for x in r["result"]["structuredContent"]["records"]], ["critical", "soon"])

        r = self.server.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/call",
                                "params": {"name": "generate_compliance_digest", "arguments": {"format": "slack"}}})
        data = r["result"]["structuredContent"]
        self.assertIn("slack", data)
        self.assertNotIn("markdown", data)
        self.assertIn("blocks", data["slack"])

    def test_errors(self) -> None:
        r = self.server.handle({"jsonrpc": "2.0", "id": 6, "method": "tools/call",
                                "params": {"name": "nope", "arguments": {}}})
        self.assertEqual(r["error"]["code"], -32602)
        r = self.server.handle({"jsonrpc": "2.0", "id": 7, "method": "resources/list"})
        self.assertEqual(r["error"]["code"], -32601)
        r = self.server.handle({"jsonrpc": "2.0", "id": 8, "method": "tools/call",
                                "params": {"name": "scan_federal_register", "arguments": {"maxResults": 0}}})
        self.assertTrue(r["result"]["isError"])


class TestTemplates(unittest.TestCase):
    def test_n8n_template_valid(self) -> None:
        wf = json.loads((ROOT / "templates/n8n-weekly-agency-watchlist-digest.json").read_text())
        names = {n["name"] for n in wf["nodes"]}
        self.assertTrue({"nodes", "connections"} <= set(wf))
        types = {n["type"] for n in wf["nodes"]}
        self.assertIn("n8n-nodes-base.scheduleTrigger", types)
        self.assertIn("n8n-nodes-base.emailSend", types)
        for src, outs in wf["connections"].items():
            self.assertIn(src, names)
            for branch in outs["main"]:
                for link in branch:
                    self.assertIn(link["node"], names)
        body = json.loads(next(n for n in wf["nodes"] if n["id"] == "a2-apify")["parameters"]["jsonBody"])
        self.assertTrue(body["enableDeltaTracking"])

    def test_make_blueprint_valid(self) -> None:
        bp = json.loads((ROOT / "templates/make-critical-comment-deadline-alert.json").read_text())
        self.assertIn("flow", bp)
        self.assertIn("metadata", bp)
        http = bp["flow"][1]
        self.assertEqual(http["module"], "http:MakeRequest")
        self.assertEqual(json.loads(http["mapper"]["data"])["urgencyTiers"], ["critical"])
        alert = bp["flow"][3]["routes"][0]["flow"][0]
        conds = alert["filter"]["conditions"][0]
        self.assertIn({"a": "{{3.urgency_tier}}", "b": "critical", "o": "text:equal"}, conds)
        json.loads(alert["mapper"]["data"])


if __name__ == "__main__":
    unittest.main()
