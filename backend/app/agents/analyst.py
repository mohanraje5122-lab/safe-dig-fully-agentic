"""PDF Analyst agent: the LLM reads the document through MCP tools and answers the questionnaire.

Stage: CLASSIFIED -> ANALYZED.

1. The orchestrator claims a CLASSIFIED document and calls ``PdfAnalystAgent.run``.
2. ``run`` loads ``prompts/pdf_analyst_agent.md`` and grants the analysis tools (triage, field
   extraction, map scan, text/OCR readers, past corrections, and page images if the model sees images).
3. ``AgentLoop`` lets the LLM call those tools in its own order and returns its final JSON.
4. ``merge_answers`` applies the safety rule: the LLM may add a "Yes" or lower a confidence,
   but never turns the scanner's "Yes" into "No".
5. ``run`` saves fields, answers, HTP flag and LSBUD rows, and files the PDF under its order.
"""
from __future__ import annotations

import re
from datetime import date

from app.agents.agent_loop import AgentLoop, LoopResult, ToolGrant, computed
from app.agents.base import AgentContext, AgentResult, DocumentAgent, file_under_order, remove_if_already_received
from app.agents.prompts import prompt
from app.services.order_number import order_like

QUESTION_TYPES = ("GAS", "ELECTRIC")
ANSWERS = {"YES": "Yes", "NO": "No", "UNKNOWN": "Unknown"}
SEEING_TOOLS = {"view_page", "zoom_map_region"}  # tools that put the map in front of the model


class PdfAnalystAgent(DocumentAgent):
    name = "PDF Analyst"
    handles_stage = "CLASSIFIED"

    def run(self, document: dict, context: AgentContext) -> AgentResult:
        repos = context.repos
        doc_type, path = document["doc_type"], document["temp_path"]
        repos.documents.set_ocr_status(document["id"], "NOT_REQUIRED" if doc_type == "OTHER" else "PROCESSING")
        if doc_type == "OTHER" and document["order_no"]:
            # Nothing to read: an other document is only searched for its order number, which is already known.
            return AgentResult("ANALYZED", "Other document: not read or scanned, by design (order number already known).")

        # 1. Task and tools. Path and type are bound; the model only chooses what to read.
        task = {"document_name": document["document_name"] or document["original_name"], "doc_type": doc_type, "source": document["source_type"],
                "order_no_already_known": document["order_no"], "page_count": document["page_count"]}
        same_document = {"path": path, "doc_type": doc_type}
        grants = [
            ToolGrant("triage_document", same_document),
            ToolGrant("extract_document_fields", same_document),
            ToolGrant("scan_map_questions", same_document),
            ToolGrant("read_pages_text", {"path": path}),
            ToolGrant("ocr_page_panel", {"path": path}),
            ToolGrant("ocr_map_region", {"path": path}),
            ToolGrant("recent_corrections", self._bind_corrections(context)),
            ToolGrant("view_page", {"path": path}),
            ToolGrant("zoom_map_region", {"path": path}),
        ]
        required = ["triage_document", "extract_document_fields"] + (["scan_map_questions"] if doc_type in QUESTION_TYPES else [])

        # 2. The agentic loop.
        # The analyst has the most tools, so it gets 4 turns more than the other agents.
        loop = AgentLoop(context, self.name, prompt("pdf_analyst_agent"), document_id=document["id"], order_no=document["order_no"], extra_turns=4, source_type=document["source_type"], source_label=document["original_name"])
        outcome = loop.run(task, grants, required_keys=["order_no", "asset_owner", "answers", "summary"], required_tools=required)
        fields = outcome.last("extract_document_fields")
        page_map = outcome.last("triage_document")["page_map"]

        # 3. Order number: printed Scheme/Reference first; the model may fill it only with something order-like.
        order_no = document["order_no"] or fields["order_no"] or order_like(outcome.answer.get("order_no"))
        if order_no and not document["order_no"] and remove_if_already_received(document, order_no, context):
            return AgentResult("DONE", f"Already received for order {order_no}. Removed as a duplicate.")

        if doc_type == "OTHER":  # not analysed by design: only its order number matters
            if order_no and not document["order_no"]:
                repos.documents.set_order(id=document["id"], order_no=order_no)
                file_under_order(document, order_no, context)
            return AgentResult("ANALYZED", f"Other document, order {order_no or 'not found'}. {outcome.answer['summary']}", {"tools_used": outcome.tools_used()})

        # 4. Asset owner: the owner tables first; otherwise the owner the model read, added to the meta table.
        owner, owner_is_new = fields["asset_owner"], fields["owner_is_new"]
        if not owner and outcome.answer.get("asset_owner") and doc_type != "LSBUD":
            registered = context.tools.call("knowledge", "register_asset_owner", doc_type=doc_type, name=str(outcome.answer["asset_owner"]))
            owner, owner_is_new = registered["name"], bool(registered["inserted"])

        # 5. Answers: scanner evidence merged with the model's review (safety rule inside).
        scan = outcome.last("scan_map_questions") or {"questions": [], "map_pages": []}
        model_saw_map = any(r.name in SEEING_TOOLS and r.result for r in outcome.records)
        questions = merge_answers(scan["questions"], outcome.answer.get("answers") or [], model_saw_map=model_saw_map,
                                  min_confidence=float(context.llm.settings.get("min_vision_confidence", 0.6)))

        # 6. Save everything.
        extracted = fields["extracted"] | {"map_pages": scan["map_pages"], "ai_summary": outcome.answer["summary"], "ai_tools_used": outcome.tools_used()}
        repos.documents.set_analysis(
            id=document["id"], order_no=order_no, asset_owner=owner, owner_is_new=owner_is_new,
            date_requested=date.fromisoformat(fields["date_requested"]) if fields["date_requested"] else None,
            scheme_ref=fields["scheme_ref"], extracted=extracted, page_map=page_map, ocr_status="COMPLETED", page_count=len(page_map),
            owner_user_id=fields["owner_user_id"],
        )
        if order_no and not document["order_no"]:  # arrived without one, so it was filed under NoOrder
            file_under_order(document, order_no, context)
        if questions:
            repos.questions.replace(document["id"], questions)
            repos.questions.recompute_htp(document["id"])
        if fields["lsbud_rows"] is not None:
            repos.orders.replace_lsbud_owners(document["id"], order_no, fields["lsbud_rows"])
            if order_no:
                repos.orders.record_lsbud_enquiry(order_no, fields["extracted"])

        yes = [q["question_key"] for q in questions if q["scan_answer"] == "Yes"]
        summary = f"Owner: {owner or 'not found'}. Ref: {fields['scheme_ref'] or 'not found'}. {outcome.answer['summary']}"
        return AgentResult("ANALYZED", summary, {"yes_answers": yes, "tools_used": outcome.tools_used()})

    @staticmethod
    def _bind_corrections(context: AgentContext):
        """recent_corrections is filtered to the owner found by extract_document_fields."""
        @computed(hides=("asset_owner", "limit"))
        def bind(arguments: dict, so_far: LoopResult) -> dict:
            fields = so_far.last("extract_document_fields") or {}
            return {"asset_owner": fields.get("asset_owner"), "limit": int(context.llm.settings.get("feedback_examples", 8))}
        return bind


def merge_answers(scanned: list[dict], reviewed: list[dict], *, model_saw_map: bool, min_confidence: float) -> list[dict]:
    """Combine the scanner's answers with the LLM's review. The LLM can add, never remove:

    * scanner Yes          -> stays Yes (the LLM agreeing raises confidence a little);
    * scanner No, LLM Yes  -> Yes, when the LLM is confident enough (a missed asset is the costlier mistake);
    * both No              -> No; confidence may rise only if the model actually looked at the map;
    * scanner Unknown      -> stays Unknown unless the LLM found a Yes (no map page to check).
    """
    by_key = {str(a.get("question_key")): a for a in reviewed if isinstance(a, dict)}
    merged = []
    for question in scanned:
        row = {k: v for k, v in question.items() if k != "needs_vision"}
        review = by_key.get(question["question_key"])
        if review is None:
            merged.append(row)
            continue
        answer = ANSWERS.get(str(review.get("answer", "")).upper(), "Unknown")
        confidence = min(max(float(review.get("confidence") or 0), 0.0), 1.0)
        note = str(review.get("reason", ""))[:400]
        scanned_confidence = float(question["confidence"])

        if question["scan_answer"] == "Yes":
            if answer == "Yes":
                row |= {"confidence": min(0.99, max(scanned_confidence, confidence) + 0.03), "source": "SCAN+AI", "reason": f"{question['reason']} AI agrees: {note}"}
            else:
                row["reason"] = f"{question['reason']} (AI review said {answer}, but the scanner finding stands: {note})"
        elif answer == "Yes" and confidence >= min_confidence:
            row |= {"scan_answer": "Yes", "confidence": round(confidence * 0.9, 3), "source": "AI", "reason": f"AI review: {note}",
                    "evidence": question["evidence"] + _page_evidence(note)}
        elif question["scan_answer"] == "No":
            new_confidence = max(scanned_confidence, min(confidence, 0.9)) if model_saw_map else min(scanned_confidence, confidence or scanned_confidence)
            row |= {"confidence": round(new_confidence, 3), "source": "SCAN+AI", "reason": f"{question['reason']} AI review: {note}"}
        merged.append(row)
    return merged


def _page_evidence(note: str) -> list[dict]:
    """A page the LLM named, so the "Page N" link on the questionnaire can open it."""
    match = re.search(r"page\s*(\d+)", note, re.I)
    return [{"signal": "ai_review", "page": int(match.group(1)), "bbox": [], "detail": note}] if match else []
