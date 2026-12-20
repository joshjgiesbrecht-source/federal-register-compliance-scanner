"""Official US Federal Register REST API v1 client (zero API key required)."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from typing import Any

from .normalizer import ActorInput

FEDERAL_REGISTER_API_BASE = "https://www.federalregister.gov/api/v1/documents.json"

REQUESTED_FIELDS = (
    "document_number",
    "citation",
    "title",
    "type",
    "subtype",
    "abstract",
    "action",
    "dates",
    "publication_date",
    "effective_on",
    "comments_close_on",
    "significant",
    "agencies",
    "cfr_references",
    "docket_ids",
    "regulation_id_numbers",
    "topics",
    "html_url",
    "pdf_url",
    "body_html_url",
)


def build_query_params(
    cfg: ActorInput,
    page: int = 1,
    per_page: int = 50,
    today: date | None = None,
) -> list[tuple[str, str]]:
    """Build Federal Register API v1 query parameter tuples."""
    params: list[tuple[str, str]] = [
        ("page", str(page)),
        ("per_page", str(min(max(per_page, 1), 100))),
        ("order", cfg.order),
    ]
    if cfg.query:
        params.append(("conditions[term]", cfg.query))
    for doc_type in cfg.document_types:
        params.append(("conditions[type][]", doc_type))
    for agency in cfg.agencies:
        params.append(("conditions[agencies][]", agency))
    if cfg.cfr_title is not None:
        params.append(("conditions[cfr][title]", str(cfg.cfr_title)))
    if cfg.cfr_part:
        params.append(("conditions[cfr][part]", cfg.cfr_part))
    if cfg.published_from is not None:
        params.append(("conditions[publication_date][gte]", cfg.published_from.isoformat()))
    if cfg.published_to is not None:
        params.append(("conditions[publication_date][lte]", cfg.published_to.isoformat()))
    if cfg.significant_only:
        params.append(("conditions[significant]", "1"))
    if cfg.open_for_comment_only:
        ref_today = today or date.today()
        params.append(("conditions[comment_date][gte]", ref_today.isoformat()))
    for field in REQUESTED_FIELDS:
        params.append(("fields[]", field))
    return params


class FederalRegisterClient:
    """Polite HTTP client for the public Federal Register v1 JSON API."""

    def __init__(
        self,
        base_url: str = FEDERAL_REGISTER_API_BASE,
        timeout_seconds: int = 20,
        max_retries: int = 3,
        request_delay_seconds: float = 0.25,
        user_agent: str = "FederalRegisterComplianceScanner/0.2 (local-prototype)",
    ) -> None:
        self.base_url = base_url
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.request_delay_seconds = request_delay_seconds
        self.user_agent = user_agent

    def _get_json(self, url: str) -> dict[str, Any]:
        last_error: Exception | None = None
        for attempt in range(self.max_retries):
            req = urllib.request.Request(
                url,
                headers={
                    "Accept": "application/json",
                    "User-Agent": self.user_agent,
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                    body = resp.read().decode("utf-8")
                    return json.loads(body)
            except urllib.error.HTTPError as exc:
                last_error = exc
                if exc.code in (429, 500, 502, 503, 504) and attempt + 1 < self.max_retries:
                    time.sleep(1.0 * (2**attempt))
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                last_error = exc
                if attempt + 1 < self.max_retries:
                    time.sleep(1.0 * (2**attempt))
                    continue
                raise
        raise RuntimeError(f"Federal Register API request failed: {last_error}")

    def fetch_documents(
        self,
        cfg: ActorInput,
        today: date | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """Fetch up to cfg.max_results raw documents and return (docs, api_total_count)."""
        collected: list[dict[str, Any]] = []
        seen_doc_numbers: set[str] = set()
        per_page = min(cfg.max_results, 100)
        page = 1
        max_pages = max(1, (cfg.max_results + per_page - 1) // per_page + 2)
        total_available = 0

        while len(collected) < cfg.max_results and page <= max_pages:
            params = build_query_params(cfg, page=page, per_page=per_page, today=today)
            url = f"{self.base_url}?{urllib.parse.urlencode(params)}"
            payload = self._get_json(url)
            if page == 1:
                total_available = int(payload.get("count") or 0)

            results = payload.get("results") or []
            if not results:
                break

            for doc in results:
                doc_num = str(doc.get("document_number") or "")
                if doc_num and doc_num in seen_doc_numbers:
                    continue
                if doc_num:
                    seen_doc_numbers.add(doc_num)
                collected.append(doc)
                if len(collected) >= cfg.max_results:
                    break

            if not payload.get("next_page_url") or len(results) < per_page:
                break

            page += 1
            if self.request_delay_seconds > 0:
                time.sleep(self.request_delay_seconds)

        return collected, total_available
