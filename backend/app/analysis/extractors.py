"""Deterministic extraction, one extractor per document type.

Runs inside the analysis MCP server (``app/mcp_servers/analysis_server.py``) behind two tools:
* ``extract_document_fields``  -> :meth:`Extractor.fields`
* ``scan_map_questions``       -> :meth:`MapQuestionExtractor.questions`

There is no LLM in here. The PDF Analyst agent's LLM decides when to call these tools,
fills gaps they leave (for example an unknown asset owner) and reviews their answers.

To support a new document type, write a class and register it in ``EXTRACTORS``.
"""
from __future__ import annotations

import re
from abc import ABC
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from app.analysis.fields import lsbud_fields, owner_from_statement, parse_affected_members, plan_header
from app.analysis.resolver import resolve_question

PIPE_SIGNALS = ["gas_lp_red", "gas_mp_cyan", "gas_ip_green", "gas_hp_amber", "gas_nhp_purple"]
BUILT_UP = "gas_built_up_no_pipes"
NO_MODEL_OPINIONS: dict = {}


class ToolContext(Protocol):
    """What an extractor needs: tool calls (in-process here) and the repositories."""

    tools: Any
    repos: Any


@dataclass
class Extraction:
    order_no: str | None = None
    asset_owner: str | None = None
    owner_is_new: bool = False
    date_requested: object = None
    scheme_ref: str | None = None
    extracted: dict = field(default_factory=dict)
    questions: list[dict] = field(default_factory=list)
    lsbud_rows: list[dict] | None = None
    owner_user_id: str | None = None
    owner_text: str = ""  # text the owner was looked for in, so the LLM can name an owner the tables do not know
    notes: list[str] = field(default_factory=list)


def _json_safe(value):
    return value.isoformat() if hasattr(value, "isoformat") else value


class Extractor(ABC):
    def fields(self, document: dict, pages: list[dict], context: ToolContext) -> Extraction:
        """Order number, dates and asset owner. Types without fields return an empty result."""
        return Extraction()


class LsbudExtractor(Extractor):
    """Text only. The affected-members table goes to job_lsbud_asset_owner."""

    def fields(self, document, pages, context) -> Extraction:
        tools = context.tools
        path = document["temp_path"]
        word_pages = [tools.call("pdf", "page_words", path=path, page=p["page"])["words"] for p in pages]
        fields = lsbud_fields(word_pages[0])
        rows = parse_affected_members(word_pages)

        known = self._known_types(context)
        added = 0
        for row in rows:
            row["asset_type"] = row["asset_type"] or known.get(row["asset_owner"].lower())
            added += tools.call("knowledge", "register_asset_owner", doc_type="LSBUD", name=row["asset_owner"])["inserted"]

        enquiry = None
        if fields["date_of_enquiry_date"]:
            enquiry = datetime.combine(fields["date_of_enquiry_date"], datetime.min.time())
            if fields["time_of_enquiry"]:
                try:
                    enquiry = datetime.strptime(f"{fields['date_of_enquiry_date']:%d/%m/%Y} {fields['time_of_enquiry']}", "%d/%m/%Y %H:%M")
                except ValueError:
                    pass
        owner_user = context.repos.users.find_owner(email=fields["enquirer_email"]) if fields["enquirer_email"] else None
        summary = {
            "start_date": _json_safe(fields["start_date"]), "end_date": _json_safe(fields["end_date"]),
            "date_of_enquiry": enquiry.strftime("%d/%m/%Y %H:%M") if enquiry else None, "date_of_enquiry_date": _json_safe(fields["date_of_enquiry_date"]),
            "scheme_reference": fields["scheme_ref"], "lsbud_ref": fields["lsbud_ref"], "site_location": fields["site_location"],
            "enquirer_email": fields["enquirer_email"], "_enquiry_timestamp": enquiry.isoformat() if enquiry else None,
        }
        notes = [f"{len(rows)} affected members read, {added} new owner(s) added to the meta table."]
        return Extraction(order_no=fields["scheme_ref"], scheme_ref=fields["scheme_ref"], date_requested=fields["date_of_enquiry_date"],
                          asset_owner=", ".join(r["asset_owner"] for r in rows) or None, extracted=summary, lsbud_rows=rows,
                          owner_user_id=str(owner_user) if owner_user else None, notes=notes)

    @staticmethod
    def _known_types(context: ToolContext) -> dict[str, str]:
        known: dict[str, str] = {}
        for doc_type in ("GAS", "ELECTRIC", "WATER"):
            for owner in context.tools.call("knowledge", "list_asset_owners", doc_type=doc_type)["owners"]:
                for name in [owner["name"], *owner["aliases"]]:
                    known[name.lower()] = owner["asset_type"]
        return known


class OtherExtractor(Extractor):
    """Other documents are not analysed, by design: they are only searched for their order number."""

    def fields(self, document, pages, context) -> Extraction:
        reference = plan_header("\n".join(p["text"] for p in pages))["scheme_ref"]
        return Extraction(order_no=reference, scheme_ref=reference, notes=["Other document: read only for its Scheme/Reference."])


class PlanExtractor(Extractor):
    """Shared by plan-style documents: title block fields and asset owner."""

    doc_type: str

    def fields(self, document, pages, context) -> Extraction:
        tools = context.tools
        path = document["temp_path"]
        map_pages = [p for p in pages if p["kind"] == "MAP"]
        readable = map_pages or pages
        header = plan_header("\n".join(p["text"] for p in readable))
        if not header["date_requested"] or not header["scheme_ref"]:
            header = self._merge(header, plan_header("\n".join(p["text"] for p in pages)))

        # A file can bundle several prints. The plan issued for this enquiry is the
        # one with a "Date Requested" block, so its text decides the owner.
        issued = [p for p in map_pages if re.search(r"date\s*requested", p["text"], re.I)]
        owner_text = "\n".join(p["text"] for p in (issued or [p for p in pages if p["kind"] in ("MAP", "LETTER")]))
        owner = tools.call("knowledge", "match_asset_owner", doc_type=self.doc_type, text=owner_text)["owner"]
        panel_text = ""
        if not owner and map_pages:
            # Logos and legal notes are often pictures, so read the panel with OCR.
            panel_text = tools.call("pdf", "ocr_page_panel", path=path, page=(issued or map_pages)[0]["page"])["text"]
            owner = tools.call("knowledge", "match_asset_owner", doc_type=self.doc_type, text=panel_text)["owner"]
        is_new = False
        if not owner:
            # A statement such as "plant owned by X" names an owner the tables do not know yet.
            name = owner_from_statement(owner_text + "\n" + panel_text)
            if name:
                registered = tools.call("knowledge", "register_asset_owner", doc_type=self.doc_type, name=name)
                owner, is_new = registered["name"], bool(registered["inserted"])

        return Extraction(order_no=header["scheme_ref"], asset_owner=owner, owner_is_new=is_new, date_requested=header["date_requested"],
                          scheme_ref=header["scheme_ref"], owner_text=(owner_text + "\n" + panel_text).strip(),
                          extracted={"date_requested": _json_safe(header["date_requested"]), "scheme_reference": header["scheme_ref"], "asset_owner": owner})

    @staticmethod
    def _merge(first: dict, second: dict) -> dict:
        return {k: first[k] or second[k] for k in first}


class WaterExtractor(PlanExtractor):
    doc_type = "WATER"


class MapQuestionExtractor(PlanExtractor):
    """Adds the questionnaire: every map page is scanned, then answers are resolved from the evidence."""

    ocr_map = False

    def questions(self, document, pages, context) -> tuple[list[dict], list[int]]:
        definitions = context.repos.questions.definitions(doc_type=self.doc_type)
        map_pages = [p["page"] for p in pages if p["kind"] == "MAP"]
        signals = self._signals(definitions)
        path = document["temp_path"]

        scans = [context.tools.call("pdf", "scan_map_page", path=path, page=page, signals=signals, ocr_map=self.ocr_map) for page in map_pages]
        evidence = [e for scan in scans for e in scan["evidence"]]
        evidence += self._derived_evidence(scans, context)
        answers = [
            resolve_question(d, evidence, [], has_map=bool(map_pages), model_used=False, min_model_confidence=1.0) | {"needs_vision": d["needs_vision"]}
            for d in definitions
        ]
        return answers, map_pages

    def _signals(self, definitions: list[dict]) -> list[str]:
        wanted = {s for d in definitions for s in d["signals"]}
        wanted.discard(BUILT_UP)
        return sorted(wanted | self._extra_signals())

    def _extra_signals(self) -> set[str]:
        return set()

    def _derived_evidence(self, scans: list[dict], context: ToolContext) -> list[dict]:
        return []


class GasExtractor(MapQuestionExtractor):
    doc_type = "GAS"

    def _extra_signals(self) -> set[str]:
        return set(PIPE_SIGNALS)

    def _derived_evidence(self, scans, context) -> list[dict]:
        """A built-up map page showing no gas pipelines suggests private gas."""
        minimum = context.repos.settings.get("scan_profile")["built_up"]["min_ink_ratio"]
        derived = []
        for scan in scans:
            has_pipe = any(e["signal"] in PIPE_SIGNALS for e in scan["evidence"])
            if not has_pipe and scan["ink_ratio"] >= minimum:
                derived.append({"signal": BUILT_UP, "page": scan["page"], "length_pt": 0, "area_ratio": 0, "count": 1, "bbox": scan["map_box"], "detail": ""})
        return derived


class ElectricExtractor(MapQuestionExtractor):
    doc_type = "ELECTRIC"
    ocr_map = True  # voltage labels and embedded-network notes are often pictures


EXTRACTORS: dict[str, Extractor] = {
    "LSBUD": LsbudExtractor(),
    "GAS": GasExtractor(),
    "ELECTRIC": ElectricExtractor(),
    "WATER": WaterExtractor(),
    "OTHER": OtherExtractor(),
}
