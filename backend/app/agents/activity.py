"""Plain-language progress for the Live Monitor."""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

log = logging.getLogger(__name__)

_TOOL_ACTIONS = {
    # Tools the LLM chooses (agentic design)
    "mailbox.check_message_rules": "AI chose: checking the mail against the spam and sender rules",
    "storage.check_attachment": "AI chose: checking the attached file",
    "storage.parse_folder_file_name": "AI chose: checking the folder file name",
    "analysis.score_document_type": "AI chose: scoring the document type from keywords",
    "analysis.read_pages_text": "AI chose: reading the text of the pages",
    "analysis.triage_document": "AI chose: reviewing every page of the document",
    "analysis.extract_document_fields": "AI chose: extracting order number, dates and asset owner",
    "analysis.scan_map_questions": "AI chose: scanning the maps for pipes and cables",
    "pdf.view_page": "AI chose: looking at page {page}",
    "workflow.run_validation_rules": "AI chose: running the validation rules",
    "workflow.get_document_facts": "AI chose: reading the document facts",
    "workflow.get_order_details": "AI chose: comparing with the order",
    "client.prepare_upload": "AI chose: preparing the client package",
    # Tools the agent code calls itself
    "mailbox.fetch_new_messages": "Checking the mailbox for new mail",
    "storage.list_stable_files": "Checking the intake folder",
    "storage.stage_folder_file": "Collecting the file from the folder",
    "storage.finish_folder_file": "Clearing the file from the intake folder",
    "storage.file_sha256": "Fingerprinting the file to catch duplicates",
    "storage.promote_to_store": "Filing the document under Year/Month/Day/Order",
    "storage.file_under_order": "Moving the document to its order folder",
    "storage.discard_file": "Removing a file that was not accepted",
    "pdf.inspect_pdf": "Checking the PDF is valid",
    "pdf.read_text_layer": "Reading the text in the PDF",
    "pdf.triage_pages": "Reading every page, with OCR where needed",
    "pdf.page_words": "Reading the layout of page {page}",
    "pdf.scan_map_page": "Scanning map page {page} for coloured pipes and cables",
    "pdf.render_map_image": "Preparing map page {page} for the AI model",
    "pdf.render_full_page_image": "Rendering page {page}",
    "pdf.ocr_page_panel": "Reading the title panel on page {page}",
    "pdf.zoom_map_region": "AI model zooming into map page {page}",
    "pdf.ocr_map_region": "AI model reading labels on map page {page}",
    "knowledge.list_asset_owners": "Loading the known asset owners",
    "knowledge.match_asset_owner": "Matching the asset owner",
    "knowledge.register_asset_owner": "Adding a new asset owner to the meta table",
    "knowledge.recent_corrections": "Reading past reviewer corrections",
    "client.deliver_files_to_receiver": "Copying files to the client path",
    "client.post_payload": "Posting the JSON to the client endpoint",
}


def describe_tool(server: str, tool: str, arguments: dict[str, Any]) -> str:
    name = f"{server}.{tool}"
    return _TOOL_ACTIONS.get(name, name).format(page=arguments.get("page", ""))


def progress_reporter(repos, run_ids: list[int]) -> Callable[[str, str | None, int], None]:
    """Return a tool-belt watcher. Reporting must never be able to stop real work."""

    def report(action: str, tool: str | None, calls: int) -> None:
        try:
            for run_id in run_ids:
                repos.runs.progress(run_id, action, tool, calls)
        except Exception:
            log.warning("Could not report agent progress", exc_info=True)

    return report
