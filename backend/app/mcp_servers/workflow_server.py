"""Workflow MCP server: order and document facts, and the business validation rules.

Used by the Validator and User Confirmation agents. Each tool works on one document,
whose id the agent binds, so the model can never read another document.
"""
from __future__ import annotations

from mcp.server.fastmcp import FastMCP

from app.analysis.validation_rules import Facts, evaluate, status_of
from app.mcp_servers.runtime import repos

server = FastMCP("safedig-workflow")


def _document(document_id: str) -> dict:
    document = repos().documents.get(document_id)
    if document is None:
        raise ValueError("Document not found.")
    return document


def _plain(value):
    return value.isoformat() if hasattr(value, "isoformat") else (float(value) if value.__class__.__name__ == "Decimal" else value)


@server.tool()
def get_document_facts(document_id: str) -> dict:
    """The document as extracted: type and confidence, order number, asset owner, dates, page kinds,
    questionnaire answers with confidence and reviewer decisions, and current validation issues."""
    document = _document(document_id)
    keys = ("doc_type", "classification_confidence", "classification_method", "source_type", "order_no", "scheme_ref", "asset_owner",
            "asset_owner_is_new", "date_requested", "page_count", "htp_required", "validation_status", "confirmation_status", "upload_status", "document_name")
    questions = [{"question_key": q["question_key"], "question": q["question"], "scan_answer": q["scan_answer"], "confidence": float(q["confidence"]),
                  "source": q["source"], "reason": q["reason"], "reviewer_decision": q["user_decision"], "final_answer": q["final_answer"]}
                 for q in repos().questions.for_document(document_id)]
    issues = [{"severity": i["severity"], "message": i["message"]} for i in repos().documents.validation_issues(document_id)]
    kinds: dict[str, int] = {}
    for page in document["page_map"] or []:
        kinds[page["kind"]] = kinds.get(page["kind"], 0) + 1
    return {"document": {k: _plain(document[k]) for k in keys}, "page_kinds": kinds, "questions": questions, "validation_issues": issues}


@server.tool()
def run_validation_rules(document_id: str) -> dict:
    """Run the configured business rules (Admin > Validation) on the document: classification confidence,
    order number, required fields, plan age, scheme matches order, owner in the LSBUD list, map page present,
    answer confidence. Returns each issue with severity ERROR, WARNING or INFO and the resulting status."""
    store = repos()
    document = _document(document_id)
    owners = store.orders.lsbud_owners(document["order_no"]) if document["order_no"] else []
    facts = Facts(document, store.settings.get("validation_rules"), store.settings.get("upload_settings"), store.questions.for_document(document_id), owners)
    issues = evaluate(facts)
    return {"rule_status": status_of(issues), "issues": issues}


@server.tool()
def get_order_details(document_id: str) -> dict:
    """The order this document belongs to: LSBUD enquiry details (reference, dates, site), the affected
    LSBUD members, and every other document received for the order with its type and status."""
    store = repos()
    order_no = _document(document_id)["order_no"]
    if not order_no:
        return {"order_no": None, "note": "This document has no order number yet."}
    order = store.orders.get(order_no) or {}
    documents = [{"document_name": d["document_name"] or d["original_name"], "doc_type": d["doc_type"], "asset_owner": d["asset_owner"],
                  "scheme_ref": d["scheme_ref"], "validation_status": d["validation_status"], "is_this_document": str(d["id"]) == str(document_id)}
                 for d in store.orders.documents(order_no)]
    return {
        "order_no": order_no,
        "order": {k: _plain(order.get(k)) for k in ("lsbud_ref", "start_date", "end_date", "date_of_enquiry", "site_location")},
        "lsbud_affected_members": [{"asset_owner": r["asset_owner"], "asset_type": r["asset_type"], "status": r["status"]} for r in store.orders.lsbud_owners(order_no)],
        "documents": documents,
    }


if __name__ == "__main__":
    server.run()
