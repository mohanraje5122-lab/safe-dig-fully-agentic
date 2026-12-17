"""Client API MCP server: delivery to the customer's endpoint and receiver path."""
from __future__ import annotations

import base64
import json
import time
import uuid
from pathlib import Path

import httpx
from mcp.server.fastmcp import FastMCP

from app.mcp_servers.file_sources import FileSource, open_source
from app.mcp_servers.runtime import repos, storage_dir
from app.services.upload_payload import build_payload, file_name, json_default, storage_folder

server = FastMCP("safedig-client-api")
RETRYABLE = {408, 425, 429, 500, 502, 503, 504}


def _integration() -> dict:
    return repos().uploads.integration()


def _headers(config: dict) -> dict[str, str]:
    secret = repos().box.decrypt(config["auth_secret_ciphertext"])
    headers = {"Content-Type": "application/json"}
    if config["auth_type"] == "BEARER":
        headers["Authorization"] = f"Bearer {secret}"
    elif config["auth_type"] == "API_KEY":
        headers[config["auth_header"]] = secret or ""
    elif config["auth_type"] == "BASIC":
        token = base64.b64encode(f"{config['auth_username']}:{secret}".encode()).decode()
        headers["Authorization"] = f"Basic {token}"
    return headers


def _receiver(config: dict) -> FileSource:
    if not config["receiver_path"]:
        raise ValueError("Receiver path is not configured.")
    return open_source(config["receiver_path"], config["receiver_username"], repos().box.decrypt(config["receiver_secret_ciphertext"]))


# Internal helper (not an MCP tool): the Admin "Test" button calls it directly.
def test_endpoint() -> dict:
    """Send a harmless ping so an administrator can verify the URL and credentials."""
    config = _integration()
    if not config["endpoint_url"]:
        raise ValueError("Client endpoint is not configured.")
    response = httpx.post(config["endpoint_url"], headers=_headers(config), json={"ping": True}, timeout=config["timeout_seconds"])
    return {"http_status": response.status_code, "response": response.text[:500]}


# Internal helper (not an MCP tool): the Admin "Test" button calls it directly.
def test_receiver_path() -> dict:
    """Check that the receiver path can be listed."""
    return {"message": f"Receiver path is reachable and holds {len(_receiver(_integration()).list_files())} file(s)."}


# Internal helper (not an MCP tool): prepare_upload delivers the files.
def deliver_files_to_receiver(files: list[dict]) -> dict:
    """Copy documents to the receiver path. Each file is {source, name, folder}, where folder is
    Year/Month/Day/OrderNo, the same layout as our own store. Returns the new paths."""
    receiver = _receiver(_integration())
    return {"paths": {f["name"]: receiver.upload(Path(f["source"]), f["name"], subdir=f["folder"]) for f in files}}


@server.tool()
def prepare_upload(order_no: str, document_ids: list[str]) -> dict:
    """Build the client JSON for an order's approved documents (order details, LSBUD owners,
    each document's answers and its PDF) and, in PATH mode, copy the PDFs to the client folder.
    Returns a summary to check; the package itself is kept for post_payload."""
    store = repos()
    config = _integration()
    documents = [store.documents.get(i) for i in document_ids]
    missing = [i for i, d in zip(document_ids, documents) if d is None]
    if missing:
        raise ValueError(f"Documents not found: {missing}")
    paths = {}
    if config["upload_format"] == "PATH":
        files = [{"source": d["temp_path"], "name": file_name(d), "folder": storage_folder(d)} for d in documents]
        paths = deliver_files_to_receiver(files)["paths"]
    payload = build_payload(store, order_no, documents, config["upload_format"], paths)
    payload_file = storage_dir("outbox") / f"{uuid.uuid4().hex}.json"
    payload_file.write_text(json.dumps(payload, default=json_default), encoding="utf-8")
    summary = {
        "order_no": order_no, "upload_format": config["upload_format"], "endpoint_configured": bool(config["endpoint_url"]),
        "lsbud_asset_owners": len(payload["lsbudAssetOwners"]),
        "documents": [{"document_name": d["documentName"], "type": d["documentType"], "asset_owner": d["assetOwner"],
                       "answers": len(d["questions"]), "htp_team_required": d["htpTeamRequired"]} for d in payload["documents"]],
    }
    return {"payload_path": str(payload_file), "model_view": summary}


@server.tool()
def post_payload(payload_path: str) -> dict:
    """Send the package built by prepare_upload to the client endpoint (HTTP POST), retrying
    temporary failures. ok=true means the client accepted it."""
    config = _integration()
    if not config["endpoint_url"]:
        raise ValueError("Client endpoint is not configured.")
    body = json.loads(Path(payload_path).read_text(encoding="utf-8"))
    attempts, last = max(1, config["max_retries"]), {"ok": False, "http_status": None, "response": "No attempt made", "attempts": 0}
    for attempt in range(1, attempts + 1):
        try:
            response = httpx.post(config["endpoint_url"], headers=_headers(config), json=body, timeout=config["timeout_seconds"])
            last = {"ok": response.is_success, "http_status": response.status_code, "response": response.text[:2000], "attempts": attempt}
            if response.is_success or response.status_code not in RETRYABLE:
                return last
        except httpx.HTTPError as exc:
            last = {"ok": False, "http_status": None, "response": f"{type(exc).__name__}: {exc}"[:2000], "attempts": attempt}
        if attempt < attempts:
            time.sleep(2 ** attempt)
    return last


if __name__ == "__main__":
    server.run()
