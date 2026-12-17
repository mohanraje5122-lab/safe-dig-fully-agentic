"""Storage MCP server: intake folders, quarantine and the document store."""
from __future__ import annotations

import hashlib
import re
import time
import uuid
from datetime import datetime
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from app.core.paths import move_to_order_folder, order_folder, place_file
from app.mcp_servers.file_sources import FileSource, open_source
from app.mcp_servers.pdf_server import inspect_pdf
from app.mcp_servers.runtime import repos, storage_dir

server = FastMCP("safedig-storage")
PROCESSED = "_processed"
REJECTED = "_rejected"


def _source(folder_id: str) -> FileSource:
    folder = repos().intake.folder(folder_id)
    if folder is None:
        raise ValueError("Folder not found")
    return open_source(folder["path"], folder["username"], repos().box.decrypt(folder["secret_ciphertext"]))


# Not an MCP tool: the Admin "Test" button calls it directly. Agents never need it.
def test_folder(folder_id: str) -> dict:
    """Check that a configured folder can be listed."""
    return {"message": f"Folder is reachable and holds {len(_source(folder_id).list_files())} file(s)."}


@server.tool()
def list_stable_files(folder_id: str, stable_seconds: int = 10) -> dict:
    """List files that have stopped changing, so a half-copied file is never read."""
    cutoff = time.time() - stable_seconds
    files = [{"name": f.name, "size": f.size} for f in _source(folder_id).list_files() if f.modified <= cutoff]
    return {"files": sorted(files, key=lambda f: f["name"])}


@server.tool()
def stage_folder_file(folder_id: str, name: str) -> dict:
    """Copy a file from an intake folder to quarantine."""
    target = storage_dir("quarantine") / f"{uuid.uuid4().hex}{Path(name).suffix.lower()}"
    _source(folder_id).download(name, target)
    return {"path": str(target), "size": target.stat().st_size}


@server.tool()
def finish_folder_file(folder_id: str, name: str, accepted: bool) -> dict:
    """Move a handled file to _processed or _rejected, when the folder is configured to."""
    folder = repos().intake.folder(folder_id)
    if folder["post_action"] == "MOVE":
        _source(folder_id).move(name, PROCESSED if accepted else REJECTED)
    return {"ok": True}


@server.tool()
def check_attachment(path: str, file_name: str, order_no: str | None = None) -> dict:
    """Check one received file: allowed file type, size limit, a readable unencrypted PDF,
    and (when the order is known) not already received for that order.
    accepted=false means the file must be rejected; reason says why."""
    rules = repos().settings.get("intake_rules")
    size = Path(path).stat().st_size
    extension = Path(file_name).suffix.lstrip(".").lower()
    result = {"file_name": file_name, "size_kb": size // 1024, "pages": None, "sha256": None}
    if extension not in [e.lower() for e in rules["allowed_extensions"]]:
        return result | {"accepted": False, "outcome": "IGNORED", "reason": f"File type .{extension} is not accepted."}
    if size > rules["max_attachment_mb"] * 1024 * 1024:
        return result | {"accepted": False, "outcome": "REJECTED", "reason": f"File is larger than {rules['max_attachment_mb']} MB."}
    inspection = inspect_pdf(path)
    if not inspection["valid"]:
        return result | {"accepted": False, "outcome": "REJECTED", "reason": inspection["reason"]}
    sha256 = file_sha256(path)["sha256"]
    result |= {"pages": inspection["pages"], "sha256": sha256}
    if order_no and repos().documents.is_duplicate(sha256, order_no):
        return result | {"accepted": False, "outcome": "DUPLICATE", "reason": "This exact file was already received for this order."}
    return result | {"accepted": True, "outcome": "ACCEPTED", "reason": f"Valid PDF, {inspection['pages']} page(s)."}


@server.tool()
def parse_folder_file_name(file_name: str) -> dict:
    """Check a folder file follows OrderNo_DocumentName_UserId.pdf and return its parts.
    matches=false means the file must be rejected."""
    match = re.match(repos().settings.get("intake_rules")["folder_name_regex"], Path(file_name).stem)
    if not match:
        return {"matches": False, "reason": "File name must be OrderNo_DocumentName_UserId."}
    return {"matches": True, "order_no": match["order"], "document_name": match["name"].replace("_", " "), "user_code": match["user"],
            "reason": "File name follows OrderNo_DocumentName_UserId."}


# Not an MCP tool any more: check_attachment fingerprints files. Manual upload calls it directly.
def file_sha256(path: str) -> dict:
    """Return a file's SHA-256 digest."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return {"sha256": digest.hexdigest()}


@server.tool()
def promote_to_store(path: str, original_name: str, order_no: str | None = None) -> dict:
    """Move a validated file from quarantine into documents/Year/Month/Day/OrderNo."""
    directory = storage_dir("documents", *order_folder(order_no, datetime.now()).split("/"))
    safe_name = "".join(c if c.isalnum() or c in "._-" else "_" for c in Path(original_name).name)
    return {"path": str(place_file(Path(path), directory, safe_name))}


@server.tool()
def file_under_order(path: str, order_no: str, received_at: str) -> dict:
    """Move a stored document into its order's folder once the order number is known."""
    return {"path": move_to_order_folder(path, order_no, datetime.fromisoformat(received_at))}


@server.tool()
def discard_file(path: str) -> dict:
    """Delete a rejected file from quarantine."""
    Path(path).unlink(missing_ok=True)
    return {"ok": True}


if __name__ == "__main__":
    server.run()
