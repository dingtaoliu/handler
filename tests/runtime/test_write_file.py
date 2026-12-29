import csv
import io
import json

import pytest

from handler.runtime import documents, spreadsheets
from handler.runtime.artifacts import ArtifactStore, run_attachments
from handler.runtime.context import RunContext
from handler.runtime.files import LocalFileStore
from handler.runtime.harness.base import RunEvent, RunEventKind
from handler.runtime.run import transcript_message
from handler.runtime.tools.files import FileTools


COLUMNS = [{"key": "id", "heading": "编号", "type": "text"},
           {"key": "price", "heading": "Price", "type": "number"}]


def test_csv_roundtrip_unicode_quoting_and_types(tmp_path):
    columns = COLUMNS + [{"key": "active", "heading": "Active", "type": "boolean"},
                         {"key": "date", "heading": "Date", "type": "date"}]
    result = spreadsheets.write_csv(tmp_path, "exports/报价.csv", columns, [
        {"id": '01178, 上海\n"Tube"', "price": 0, "active": False, "date": "2026-11-08"},
        {"id": "x", "price": 1234.125}])
    data = (tmp_path / result["path"]).read_bytes()
    assert data.startswith(b"\xef\xbb\xbf")
    assert list(csv.reader(io.StringIO(data.decode("utf-8-sig")))) == [
        ["编号", "Price", "Active", "Date"],
        ['01178, 上海\n"Tube"', "0", "false", "2026-11-08"],
        ["x", "1234.125", "", ""]]
    assert result["rows"] == 2 and result["columns"] == 4
    assert result["size"] == len(data) and result["literalized_cells"] == 0


@pytest.mark.parametrize("value", ["=1+2", "+886-1234", "-text", "@SUM(A1)", "\t=1"])
def test_formula_looking_text_is_literalized(tmp_path, value):
    receipt = spreadsheets.write_csv(tmp_path, "out.csv", COLUMNS, [{"id": value, "price": -5}])
    rows = list(csv.reader(io.StringIO((tmp_path / "out.csv").read_text(encoding="utf-8-sig"))))
    assert rows[1] == ["'" + value, "-5"]
    assert receipt["literalized_cells"] == 1


@pytest.mark.parametrize("row", [{"id": []}, {"price": True}, {"price": float("nan")},
                                  {"unknown": 1}, {"id": "\0"}])
def test_bad_data_leaves_existing_file_unchanged(tmp_path, row):
    target = tmp_path / "out.csv"
    target.write_bytes(b"original")
    with pytest.raises(ValueError):
        spreadsheets.write_csv(tmp_path, "out.csv", COLUMNS, [row], overwrite=True)
    assert target.read_bytes() == b"original"


def test_paths_overwrite_and_output_limits(tmp_path, monkeypatch):
    outside = tmp_path.parent / "outside-csv"
    outside.mkdir(exist_ok=True)
    (tmp_path / "link").symlink_to(outside, target_is_directory=True)
    for path in ["../escape.csv", "link/escape.csv", "file.xlsx"]:
        with pytest.raises(ValueError):
            spreadsheets.write_csv(tmp_path, path, COLUMNS, [])
    spreadsheets.write_csv(tmp_path, "out.csv", COLUMNS, [])
    with pytest.raises(FileExistsError):
        spreadsheets.write_csv(tmp_path, "out.csv", COLUMNS, [])
    monkeypatch.setattr(spreadsheets, "MAX_BYTES", 30)
    with pytest.raises(ValueError, match="exceeds"):
        spreadsheets.write_csv(tmp_path, "large.csv", COLUMNS, [{"id": "a" * 50}])
    assert not (tmp_path / "large.csv").exists()


async def test_shared_tool_persists_download_and_transcript_attachment(tmp_path):
    files = LocalFileStore(tmp_path / "durable")
    artifacts = ArtifactStore(files)
    tools = FileTools(lambda _: tmp_path / "workspace", artifacts)
    result = await tools.tools()[0].handler(RunContext("r", "chat:alice:c", "alice", "alice"),
        {"path": "table.csv", "visibility": "shared",
         "sheets": [{"name": "t", "columns": COLUMNS, "rows": [{"id": "01178", "price": 0}]}]})
    assert not result.is_error
    receipt = result.content
    assert receipt["status"] == "shared"
    assert "rows" in receipt and "01178" not in json.dumps(receipt)
    file_id = receipt["artifact"]["id"]
    # Reload metadata and bytes without the workspace or an UploadStore cache.
    restored = ArtifactStore(LocalFileStore(tmp_path / "durable"))
    assert (await restored.get(file_id)).user_id == "alice"
    assert b"01178,0" in await restored.data(file_id)
    for output in [receipt, json.dumps(receipt), [{"type": "text", "text": json.dumps(receipt)}],
                   {"content": [{"type": "text", "text": json.dumps(receipt)}]}]:
        event = RunEvent(RunEventKind.TOOL_FINISHED, {"id": "call", "tool": "handler__write_file",
            "output": output, "status": "completed"})
        message = transcript_message("chat:alice:c", "r", event)
        assert message.blocks[-1] == {"type": "file", "file_id": file_id,
                                      "filename": "table.csv", "content_type": "text/csv",
                                      "size": receipt["size"]}
    assert run_attachments([message]) == [{"file_id": file_id, "filename": "table.csv",
                                           "content_type": "text/csv", "size": receipt["size"]}]
    assert await restored.get("../escape") is None
    assert await restored.data("../escape") is None


async def test_write_file_xlsx_and_pdf_with_chinese_read_back(tmp_path):
    """The focused check: a 2-sheet xlsx and a Markdown-table PDF, re-read with read_file."""
    workspace = tmp_path / "workspace"
    tools = {t.name: t for t in FileTools(lambda _: workspace,
                                          ArtifactStore(LocalFileStore(tmp_path / "d"))).tools()}
    ctx = RunContext("r", "chat:alice:c", "alice", "alice")
    xlsx = await tools["write_file"].handler(ctx, {"path": "报表.xlsx", "sheets": [
        {"name": "报价", "columns": COLUMNS + [
            {"key": "total", "heading": "合计", "type": "number", "number_format": "#,##0.00"},
            {"key": "day", "heading": "日期", "type": "date"}],
         "rows": [{"id": "不锈钢管", "price": 12.5, "total": 1250, "day": "2026-12-29"},
                  {"id": "=HYPERLINK(1)", "price": 3}]},
        {"name": "汇总", "columns": [{"key": "k", "heading": "项目", "type": "text"}],
         "rows": [{"k": "总计"}]}]})
    assert not xlsx.is_error, xlsx.content
    assert xlsx.content["status"] == "written" and "artifact" not in xlsx.content
    assert [s["name"] for s in xlsx.content["sheets"]] == ["报价", "汇总"]
    assert xlsx.content["literalized_cells"] == 1
    from openpyxl import load_workbook
    book = load_workbook(workspace / "报表.xlsx")
    assert book["报价"]["B2"].value == 12.5 and book["报价"]["C2"].number_format == "#,##0.00"
    assert book["报价"]["A3"].data_type == "s"  # formula-looking text stays text
    reading = documents.read(workspace / "报表.xlsx", display="报表.xlsx")
    assert "不锈钢管" in reading.text and "汇总" in reading.text and "总计" in reading.text

    markdown = ("# 报价单\n\n客户：**上海不锈钢**\n\n| 编号 | 名称 | 价格 |\n|---|---|---|\n"
                + "".join(f"| {i} | 不锈钢管 {i} | {i * 1.5} |\n" for i in range(80)))
    pdf = await tools["write_file"].handler(ctx, {"path": "out/报价单.pdf", "content": markdown,
                                                  "visibility": "shared"})
    assert not pdf.is_error, pdf.content
    receipt = pdf.content
    assert receipt["format"] == "pdf" and receipt["pages"] >= 2
    assert receipt["artifact"]["content_type"] == "application/pdf"
    assert receipt["size"] < 200_000  # fonts are subset
    reading = documents.read(workspace / "out/报价单.pdf", display="报价单.pdf")
    assert "报价单" in reading.text and "不锈钢管 79" in reading.text and "1 / " in reading.text


async def test_write_file_formats_and_share_file(tmp_path):
    workspace = tmp_path / "workspace"
    tools = {t.name: t for t in FileTools(lambda _: workspace,
                                          ArtifactStore(LocalFileStore(tmp_path / "d"))).tools()}
    ctx = RunContext("r", "chat:alice:c", "alice", "alice")
    write = tools["write_file"].handler
    assert (await write(ctx, {"path": "a.md", "content": "# hi"})).content["content_type"] \
        == "text/markdown"
    assert (await write(ctx, {"path": "a.md", "content": "x"})).is_error  # no overwrite
    assert not (await write(ctx, {"path": "a.md", "content": "x", "overwrite": True})).is_error
    assert (await write(ctx, {"path": "a.json", "content": "{bad"})).is_error
    assert (await write(ctx, {"path": "a.txt", "format": "pdf", "content": "x"})).is_error
    assert (await write(ctx, {"path": "noext", "content": "x"})).is_error
    assert (await write(ctx, {"path": "../x.txt", "content": "x"})).is_error
    assert (await write(ctx, {"path": "two.csv", "sheets": [
        {"name": "a", "columns": COLUMNS, "rows": []},
        {"name": "b", "columns": COLUMNS, "rows": []}]})).is_error
    (workspace / "downloads").mkdir()
    (workspace / "downloads" / "PO-1.pdf").write_bytes(b"%PDF-1.4 fake")
    shared = await tools["share_file"].handler(ctx, {"path": "downloads/PO-1.pdf"})
    assert shared.content["status"] == "shared"
    assert shared.content["artifact"]["content_type"] == "application/pdf"
    page = await tools["share_file"].handler(ctx, {"path": "a.html"})
    assert page.is_error  # not a file
    await write(ctx, {"path": "page.html", "content": "<script></script>"})
    assert (await tools["share_file"].handler(ctx, {"path": "page.html"})).content[
        "artifact"]["content_type"] == "text/html"
    assert (await tools["share_file"].handler(ctx, {"path": "../../etc/passwd"})).is_error
    unowned = await tools["share_file"].handler(RunContext("r", "email:x", None, None),
                                                {"path": "a.md"})
    assert unowned.content["status"] == "generated" and "artifact" not in unowned.content
