"""The client JSON for one order: order details, LSBUD owners and every approved document.

Built inside the client MCP server by the ``prepare_upload`` tool, so the PDF bytes (Base64)
never pass through the LLM. Format unchanged from the earlier Publisher.
"""
from __future__ import annotations

import base64
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

from app.core.paths import order_folder


def iso(value):
    return value.isoformat() if isinstance(value, (date, datetime)) else value


def json_default(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return str(value)


def storage_folder(document: dict) -> str:
    """The received date, not today's, so a retry lands in the same folder and matches our store."""
    return order_folder(document["order_no"], document["received_at"])


def file_name(document: dict) -> str:
    return f"{document['order_no']}_{document['doc_type']}_{str(document['id'])[:8]}.pdf"


def build_payload(repos, order_no: str, documents: list[dict], upload_format: str, paths: dict[str, str]) -> dict:
    order = repos.orders.get(order_no) or {}
    lsbud = repos.orders.lsbud_owners(order_no)
    return {
        "messageId": str(uuid.uuid4()),
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "uploadFormat": upload_format,
        "orderNo": order_no,
        "order": {
            "lsbudReference": order.get("lsbud_ref"), "startDate": iso(order.get("start_date")), "endDate": iso(order.get("end_date")),
            "dateOfEnquiry": iso(order.get("date_of_enquiry")), "siteLocation": order.get("site_location"),
        },
        "lsbudAssetOwners": [
            {"assetOwner": r["asset_owner"], "assetType": r["asset_type"], "phoneEmail": r["phone_email"], "emergencyOnly": r["emergency_only"], "status": r["status"]}
            for r in lsbud
        ],
        "documents": [_document(repos, d, upload_format, paths) for d in documents],
    }


def _document(repos, document: dict, upload_format: str, paths: dict[str, str]) -> dict:
    name = file_name(document)
    questions = repos.questions.for_document(document["id"])
    entry = {
        "documentId": str(document["id"]), "documentType": document["doc_type"], "documentName": document["document_name"] or document["original_name"],
        "fileName": name, "storageFolder": storage_folder(document), "sha256": document["sha256"], "pageCount": document["page_count"], "assetOwner": document["asset_owner"],
        "dateRequested": iso(document["date_requested"]), "schemeReference": document["scheme_ref"], "htpTeamRequired": document["htp_required"],
        "questions": [
            {"key": q["question_key"], "question": q["question"], "answer": q["final_answer"] or q["scan_answer"], "scannedAnswer": q["scan_answer"], "userConfirmed": q["user_decision"] is not None}
            for q in questions
        ],
    }
    if upload_format == "PATH":
        entry["filePath"] = paths[name]
    else:
        entry["fileBase64"] = base64.b64encode(Path(document["temp_path"]).read_bytes()).decode()
    return entry
