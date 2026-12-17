"""Analysis MCP server: document-level tools for the Classifier and PDF Analyst agents.

Each tool does one meaningful job on one document (read text, suggest a type, extract fields,
scan the maps). The LLM of the calling agent decides which of them to use and in what order.

Tools that return a lot of data give two views:
* ``model_view`` - the compact part the LLM reads (the agent loop sends only this);
* everything else - the full data, which the agent's code saves to the database.

The work itself reuses the existing engines in-process: PDF reading, OCR and the map
scanner from ``pdf_server`` and the asset-owner tables from ``knowledge_server``.
"""
from __future__ import annotations

import sys
from types import SimpleNamespace
from typing import Any

import pymupdf
from mcp.server.fastmcp import FastMCP

from app.analysis.classification import OTHER, decide, definitive_type, score_by_content, score_by_name
from app.analysis.extractors import EXTRACTORS, MapQuestionExtractor
from app.mcp_servers import knowledge_server, pdf_server
from app.mcp_servers.runtime import repos

server = FastMCP("safedig-analysis")
PAGE_TEXT_CHARS = 3000      # text of one page the model may read in one call
MAX_PAGES_PER_CALL = 5


class _InProcessTools:
    """Lets the extractors call pdf and knowledge tools as plain functions inside this server."""

    _MODULES = {"pdf": pdf_server, "knowledge": knowledge_server}

    def call(self, server_name: str, tool: str, **arguments: Any) -> dict:
        return getattr(self._MODULES[server_name], tool)(**arguments)


def _context() -> SimpleNamespace:
    return SimpleNamespace(tools=_InProcessTools(), repos=repos())


def _pages(path: str, doc_type: str) -> list[dict]:
    """Every page with its kind and text. Cached on disk by pdf_server, so OCR runs once per document."""
    return pdf_server.triage_pages(path, stop_ocr_after_plan=doc_type == "WATER")["pages"]


def _iso(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


# ------------------------------------------------------------------- reading
@server.tool()
def read_pages_text(path: str, first_page: int = 1, last_page: int | None = None) -> dict:
    """Read the text of pages first_page..last_page (at most 5 per call). Pages without a
    text layer are read with OCR. Use it to see what a document says in its own words."""
    with pymupdf.open(path) as document:
        total = document.page_count
    last = min(last_page or first_page + 1, total, first_page + MAX_PAGES_PER_CALL - 1)
    pages = []
    for number in range(max(1, first_page), last + 1):
        text = pdf_server.read_text_layer_page(path, number)
        source = "text layer"
        if not text.strip():
            text, source = pdf_server.ocr_full_page(path, number), "OCR"
        pages.append({"page": number, "source": source, "text": text[:PAGE_TEXT_CHARS]})
    return {"page_count": total, "pages": pages}


@server.tool()
def triage_document(path: str, doc_type: str) -> dict:
    """Overview of every page: its kind (MAP, LEGEND, CROSS_SECTION, LETTER or OTHER), whether its
    text came from the text layer or OCR, and the first words. Call it first to plan the analysis."""
    pages = _pages(path, doc_type)
    overview = [{"page": p["page"], "kind": p["kind"], "text_source": p["text_source"], "starts_with": " ".join(p["text"].split())[:120]} for p in pages]
    kinds = {kind: sum(p["kind"] == kind for p in pages) for kind in sorted({p["kind"] for p in pages})}
    return {"model_view": {"page_count": len(pages), "kinds": kinds, "pages": overview},
            "page_map": [{"page": p["page"], "kind": p["kind"], "text_source": p["text_source"]} for p in pages]}


# ------------------------------------------------------------ classification
@server.tool()
def score_document_type(path: str, file_name: str) -> dict:
    """Rule-based suggestion for the document type, from keywords in the file name and the text
    of the first pages (OCR for scanned pages). Returns the suggested type, a confidence and the scores."""
    rules = repos().settings.get("classifier_rules")
    with pymupdf.open(path) as document:
        text = "\n".join(document[i].get_text() for i in range(min(5, document.page_count)))
    if not text.strip():  # a scanned document: read the first two pages with OCR
        text = "\n".join(p["text"] for p in read_pages_text(path, 1, 2)["pages"])
    name_scores = score_by_name(file_name, rules)
    content_scores = score_by_content(text, rules)
    doc_type, confidence, method = definitive_type(text, rules) or decide(name_scores, content_scores)
    return {"suggested_type": doc_type or OTHER, "confidence": confidence, "method": method,
            "file_name_scores": name_scores, "content_scores": content_scores, "text_found": bool(text.strip())}


# ------------------------------------------------------------------ analysis
@server.tool()
def extract_document_fields(path: str, doc_type: str) -> dict:
    """Read the document's facts: order number (Scheme/Reference), Date Requested and asset owner.
    LSBUD documents also give start/end dates, site location and the affected-members table.
    asset_owner=null means the owner tables did not recognise it; owner_text shows where to look."""
    document = {"temp_path": path, "doc_type": doc_type}
    result = EXTRACTORS.get(doc_type, EXTRACTORS[OTHER]).fields(document, _pages(path, doc_type), _context())
    data = {
        "order_no": result.order_no, "scheme_ref": result.scheme_ref, "date_requested": _iso(result.date_requested),
        "asset_owner": result.asset_owner, "owner_is_new": result.owner_is_new, "extracted": result.extracted,
        "lsbud_rows": result.lsbud_rows, "owner_user_id": result.owner_user_id, "notes": result.notes,
    }
    view = {k: data[k] for k in ("order_no", "date_requested", "asset_owner", "notes")}
    if result.lsbud_rows is not None:
        view |= {"lsbud_details": {k: v for k, v in result.extracted.items() if not k.startswith("_")},
                 "affected_members": [r["asset_owner"] for r in result.lsbud_rows][:25]}
    if not result.asset_owner and result.owner_text:
        view["owner_text"] = result.owner_text[:1500]
    return data | {"model_view": view}


@server.tool()
def scan_map_questions(path: str, doc_type: str) -> dict:
    """Run the colour scanner on every MAP page and answer the safety questionnaire for GAS or
    ELECTRIC plans. Each answer has a confidence, the evidence (page, colour, symbol) and needs_vision
    when part of the check needs eyes on the map. Other types have no questionnaire."""
    extractor = EXTRACTORS.get(doc_type)
    if not isinstance(extractor, MapQuestionExtractor):
        return {"questions": [], "map_pages": [], "model_view": {"note": f"{doc_type} documents have no map questionnaire."}}
    answers, map_pages = extractor.questions({"temp_path": path, "doc_type": doc_type}, _pages(path, doc_type), _context())
    view = [{"question_key": a["question_key"], "question": a["question"], "answer": a["scan_answer"], "confidence": float(a["confidence"]),
             "source": a["source"], "needs_vision": a["needs_vision"], "reason": a["reason"]} for a in answers]
    return {"questions": answers, "map_pages": map_pages, "model_view": {"map_pages": map_pages, "answers": view}}


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")  # tools write protocol frames to stdout
    server.run()
