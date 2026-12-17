"""Documents must land in Year/Month/Day/OrderNo, here and at the client."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.core import paths
from app.core.paths import order_folder
from app.mcp_servers import storage_server
from app.mcp_servers.file_sources import LocalFileSource


def test_folder_is_zero_padded_year_month_day_order():
    assert order_folder("5003659058", datetime(2026, 3, 7, 23, 59)) == "2026/03/07/5003659058"


def test_folder_uses_local_date_for_utc_timestamps():
    moment = datetime(2026, 3, 7, 12, 0, tzinfo=timezone(timedelta(hours=-5)))
    assert order_folder("1", moment) == f"{moment.astimezone():%Y/%m/%d}/1"


def test_order_number_cannot_escape_its_folder():
    assert order_folder("../../evil", datetime(2026, 1, 1)) == "2026/01/01/______evil"


def _store(monkeypatch, root):
    def fake_dir(*parts):
        path = root.joinpath(*parts)
        path.mkdir(parents=True, exist_ok=True)
        return path
    monkeypatch.setattr(storage_server, "storage_dir", fake_dir)


def test_store_uses_the_layout_and_keeps_the_file_name(tmp_path, monkeypatch):
    _store(monkeypatch, tmp_path)
    source = tmp_path / "q.pdf"
    source.write_bytes(b"one")
    stored = storage_server.promote_to_store(str(source), "5003659058_Gas_ADMIN.pdf", "5003659058")["path"]
    today = f"{datetime.now():%Y/%m/%d}"
    assert stored.replace("\\", "/").endswith(f"documents/{today}/5003659058/5003659058_Gas_ADMIN.pdf")
    assert not source.exists()


def test_same_name_never_overwrites_an_earlier_file(tmp_path, monkeypatch):
    _store(monkeypatch, tmp_path)
    paths = []
    for content in (b"first", b"second"):
        source = tmp_path / "q.pdf"
        source.write_bytes(content)
        paths.append(storage_server.promote_to_store(str(source), "Gas.pdf", "123456")["path"])
    assert paths[1].endswith("Gas_2.pdf")
    assert [open(p, "rb").read() for p in paths] == [b"first", b"second"]


def test_document_without_an_order_is_held_then_refiled(tmp_path, monkeypatch):
    _store(monkeypatch, tmp_path)
    monkeypatch.setattr(paths, "get_settings", lambda: SimpleNamespace(storage_root=str(tmp_path)))
    source = tmp_path / "q.pdf"
    source.write_bytes(b"mail")
    held = storage_server.promote_to_store(str(source), "Gas.pdf")["path"]
    today = datetime.now()
    assert held.replace("\\", "/").endswith(f"documents/{today:%Y/%m/%d}/NoOrder/Gas.pdf")

    moved = paths.move_to_order_folder(held, "5003659058", today)
    assert moved.replace("\\", "/").endswith(f"documents/{today:%Y/%m/%d}/5003659058/Gas.pdf")
    assert open(moved, "rb").read() == b"mail"
    assert not (tmp_path / "documents" / f"{today:%Y/%m/%d}" / "NoOrder").exists()


def test_refiling_into_the_same_folder_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "get_settings", lambda: SimpleNamespace(storage_root=str(tmp_path)))
    moment = datetime(2026, 1, 2)
    folder = tmp_path / "documents" / "2026" / "01" / "02" / "123456"
    folder.mkdir(parents=True)
    existing = folder / "a.pdf"
    existing.write_bytes(b"x")
    assert paths.move_to_order_folder(str(existing), "123456", moment) == str(existing)
    assert existing.read_bytes() == b"x"


def test_path_upload_delivers_into_the_order_layout(tmp_path, monkeypatch):
    """prepare_upload (the Publisher's MCP tool) copies PDFs to YYYY/MM/DD/OrderNo and points the JSON at them."""
    import json
    from types import SimpleNamespace

    from app.mcp_servers import client_api_server

    source = tmp_path / "in.pdf"
    source.write_bytes(b"x")
    document = {"temp_path": str(source), "order_no": "5003659058", "doc_type": "GAS", "id": "abcdef12-0000", "document_name": "Gas", "original_name": "in.pdf",
                "received_at": datetime(2026, 11, 9, 10, 0, tzinfo=timezone.utc), "sha256": "s", "page_count": 1, "asset_owner": "Cadent",
                "date_requested": None, "scheme_ref": "5003659058", "htp_required": False}
    store = SimpleNamespace(documents=SimpleNamespace(get=lambda _id: document), orders=SimpleNamespace(get=lambda _o: {}, lsbud_owners=lambda _o: []),
                            questions=SimpleNamespace(for_document=lambda _id: []))
    monkeypatch.setattr(client_api_server, "repos", lambda: store)
    monkeypatch.setattr(client_api_server, "_integration", lambda: {"upload_format": "PATH", "endpoint_url": "http://client"})
    monkeypatch.setattr(client_api_server, "_receiver", lambda _config: LocalFileSource(str(tmp_path / "client")))
    monkeypatch.setattr(client_api_server, "storage_dir", lambda *parts: tmp_path)

    prepared = client_api_server.prepare_upload("5003659058", ["abcdef12-0000"])
    delivered = tmp_path / "client" / "2026" / "11" / "09" / "5003659058" / "5003659058_GAS_abcdef12.pdf"
    assert delivered.is_file()
    payload = json.loads(open(prepared["payload_path"], encoding="utf-8").read())
    assert payload["documents"][0]["filePath"].endswith("5003659058_GAS_abcdef12.pdf") and "fileBase64" not in payload["documents"][0]
    assert prepared["model_view"]["documents"][0]["type"] == "GAS"  # the LLM sees a summary, never the file


def test_receiver_path_uses_the_layout(tmp_path):
    source = tmp_path / "in.pdf"
    source.write_bytes(b"x")
    receiver = tmp_path / "client"
    delivered = LocalFileSource(str(receiver)).upload(source, "a.pdf", subdir="2026/11/09/5003659058")
    assert (receiver / "2026" / "11" / "09" / "5003659058" / "a.pdf").is_file()
    assert delivered.endswith("a.pdf")
