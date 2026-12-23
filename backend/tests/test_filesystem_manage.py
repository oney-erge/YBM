from __future__ import annotations

from pathlib import Path
from typing import TypeVar

import pytest
from pydantic import BaseModel

from agent_control.schemas import Capability, ToolCallRequest, ToolCallResult, ToolResultStatus
from agent_control.tools.filesystem_manage import FilesystemManageAdapter, _verify_apply_manifest

T = TypeVar("T", bound=BaseModel)


class FakeVisionProvider:
    async def generate_text(self, system_prompt: str, user_prompt: str) -> str:
        return ""

    async def generate_multimodal_text(self, system_prompt: str, user_prompt: str, image_paths: list[str]) -> str:
        return "Visible text: OCR SAMPLE. The image looks like a small document screenshot."

    async def generate_structured(self, system_prompt: str, user_prompt: str, output_model: type[T], **_ignored_kwargs) -> T:
        raise AssertionError("structured generation is not used")


def _request(root: Path, operation: str, **payload):
    return ToolCallRequest(
        task_id="task_fs",
        tool_name="filesystem.manage",
        capability=Capability.FILESYSTEM_WRITE,
        input={"operation": operation, "root": str(root), **payload},
    )


@pytest.mark.asyncio
async def test_filesystem_manage_inspect_search_plan_and_apply(tmp_path) -> None:
    root = tmp_path / "downloads"
    root.mkdir()
    note = root / "notes.txt"
    image = root / "photo.png"
    note.write_text("resume draft", encoding="utf-8")
    image.write_bytes(b"fake")
    adapter = FilesystemManageAdapter([str(tmp_path)])

    inspect_result = await adapter.execute(_request(root, "inspect_folder"))
    search_result = await adapter.execute(_request(root, "search", query="resume", include_content=True))
    plan_result = await adapter.execute(_request(root, "organize_plan", strategy="by_type"))
    apply_result = await adapter.execute(
        _request(root, "apply_manifest", manifest=plan_result.output["manifest"], dry_run=False)
    )

    assert inspect_result.status.value == "succeeded"
    assert len(inspect_result.output["entries"]) == 2
    assert search_result.output["entries"][0]["path"] == str(note.resolve())
    assert len(plan_result.output["manifest"]) == 2
    assert apply_result.status.value == "succeeded"
    assert "Moved 2 file(s)" in apply_result.output["summary"]
    assert "changed 2 path(s)" in apply_result.output["summary"]
    assert sorted(Path(path).parent.name for path in apply_result.output["changed_paths"]) == ["documents", "images"]
    assert not note.exists()
    assert (root / "documents" / "notes.txt").exists()


@pytest.mark.asyncio
async def test_apply_manifest_resolves_relative_paths_from_requested_root(tmp_path) -> None:
    root = tmp_path / "documents"
    root.mkdir()
    source = root / "budget.csv"
    source.write_text("name,amount\nsample,10\n", encoding="utf-8")
    adapter = FilesystemManageAdapter([str(tmp_path)])

    result = await adapter.execute(
        _request(
            root,
            "apply_manifest",
            manifest=[
                {
                    "operation": "move",
                    "source": "budget.csv",
                    "destination": "spreadsheets/budget.csv",
                }
            ],
        )
    )

    assert result.status.value == "succeeded"
    assert not source.exists()
    assert (root / "spreadsheets" / "budget.csv").exists()


@pytest.mark.asyncio
async def test_chosen_files_go_into_a_new_folder_in_the_form_the_catalog_gives(tmp_path) -> None:
    """"Make a folder called Receipts and put these two in it": the file tool has no make-folder, so its description gives the move that makes one."""
    root = tmp_path / "mess"
    root.mkdir()
    for name in ("receipt-1.txt", "receipt-2.txt", "todo.txt"):
        (root / name).write_text(name, encoding="utf-8")
    adapter = FilesystemManageAdapter([str(tmp_path)])

    result = await adapter.execute(
        _request(root, "apply_manifest", manifest=[{"source": name, "destination": f"Receipts/{name}"} for name in ("receipt-1.txt", "receipt-2.txt")])
    )

    assert result.status.value == "succeeded"
    assert sorted(path.name for path in (root / "Receipts").iterdir()) == ["receipt-1.txt", "receipt-2.txt"]
    assert (root / "todo.txt").exists()


@pytest.mark.asyncio
async def test_organize_plan_text_lists_the_plan_and_how_to_apply_it(tmp_path) -> None:
    """The operator reads this text, cut to 1,000 characters. It used to carry the manifest's JSON,
    and a 9B model passed on the three or four moves it could see as the whole plan; the worker now
    fills an apply_manifest that leaves the manifest out with the plan itself."""
    root = tmp_path / "documents"
    root.mkdir()
    (root / "notes.txt").write_text("hello", encoding="utf-8")
    (root / "photo.jpg").write_text("x", encoding="utf-8")
    adapter = FilesystemManageAdapter([str(tmp_path)])

    result = await adapter.execute(_request(root, "organize_plan"))

    terminal_text = result.output["terminal_output"][0]["content"]
    assert "Planned 2 move(s) in documents: 1 to documents, 1 to images." in terminal_text
    assert "- documents: notes.txt" in terminal_text
    assert "- images: photo.jpg" in terminal_text
    assert '"source"' not in terminal_text
    # The result object still carries the full manifest the worker applies.
    assert result.output["manifest"][0]["source"].endswith("notes.txt") or result.output["manifest"][1]["source"].endswith("notes.txt")


@pytest.mark.asyncio
async def test_filesystem_manage_inspection_order_is_deterministic(tmp_path) -> None:
    root = tmp_path / "downloads"
    root.mkdir()
    for name in ("resume.txt", "invoice_2026.txt", "notes.txt"):
        (root / name).write_text(name, encoding="utf-8")
    adapter = FilesystemManageAdapter([str(tmp_path)])

    result = await adapter.execute(_request(root, "inspect_folder"))

    assert [
        entry["relative_path"] for entry in result.output["entries"]
    ] == ["invoice_2026.txt", "notes.txt", "resume.txt"]


@pytest.mark.asyncio
async def test_filesystem_manage_rename_plan_and_apply(tmp_path) -> None:
    root = tmp_path / "docs"
    root.mkdir()
    source = root / "untitled.txt"
    source.write_text("Quarterly invoice notes for Alpha project", encoding="utf-8")
    adapter = FilesystemManageAdapter([str(tmp_path)])

    plan_result = await adapter.execute(_request(root, "rename_plan"))
    apply_result = await adapter.execute(
        _request(root, "apply_manifest", manifest=plan_result.output["manifest"], dry_run=False)
    )

    assert plan_result.status.value == "succeeded"
    assert plan_result.output["rename_manifest"][0]["before"] == "untitled.txt"
    assert plan_result.output["rename_manifest"][0]["after"].endswith(".txt")
    assert apply_result.status.value == "succeeded"
    assert "Renamed 1 file(s)" in apply_result.output["summary"]
    assert apply_result.output["rename_manifest"][0]["before"] == "untitled.txt"
    assert not source.exists()


@pytest.mark.asyncio
async def test_filesystem_manage_write_text_file_inside_allowed_root(tmp_path) -> None:
    root = tmp_path / "docs"
    root.mkdir()
    adapter = FilesystemManageAdapter([str(tmp_path)])

    result = await adapter.execute(
        ToolCallRequest(
            task_id="task_fs",
            tool_name="filesystem.manage",
            capability=Capability.FILESYSTEM_WRITE,
            input={
                "operation": "write_text_file",
                "path": str(root / "e2e-output.txt"),
                "content": "hello\n",
            },
        )
    )

    assert result.status.value == "succeeded"
    assert (root / "e2e-output.txt").read_text(encoding="utf-8") == "hello\n"
    assert result.output["path"] == str((root / "e2e-output.txt").resolve())
    assert result.output["changed_paths"] == [str((root / "e2e-output.txt").resolve())]


@pytest.mark.asyncio
async def test_filesystem_manage_search_by_name_includes_readable_content_preview(tmp_path) -> None:
    root = tmp_path / "desktop"
    root.mkdir()
    report = root / "resume-notes.txt"
    report.write_text("Oney resume notes include Python, orchestration, and local automation.", encoding="utf-8")
    adapter = FilesystemManageAdapter([str(tmp_path)])

    result = await adapter.execute(_request(root, "search", query="resume", include_content=True))

    assert result.status.value == "succeeded"
    assert result.output["entries"][0]["relative_path"] == "resume-notes.txt"
    assert "Python, orchestration" in result.output["entries"][0]["content_preview"]
    assert "resume-notes.txt" in result.output["terminal_output"][0]["content"]


@pytest.mark.asyncio
async def test_filesystem_manage_search_supports_natural_wildcard_filename_queries(tmp_path) -> None:
    root = tmp_path / "notes"
    root.mkdir()
    renamed = root / "career-master-current.txt"
    renamed.write_text("marker: RECOVERED", encoding="utf-8")
    adapter = FilesystemManageAdapter([str(tmp_path)])

    result = await adapter.execute(_request(root, "search", query="career*"))
    all_result = await adapter.execute(_request(root, "search", query="*"))

    assert [entry["path"] for entry in result.output["entries"]] == [str(renamed.resolve())]
    assert [entry["path"] for entry in all_result.output["entries"]] == [str(renamed.resolve())]


@pytest.mark.asyncio
async def test_filesystem_manage_read_file_returns_contents(tmp_path) -> None:
    root = tmp_path / "desktop"
    root.mkdir()
    report = root / "readme.txt"
    report.write_text("This file explains the desktop automation test fixture.", encoding="utf-8")
    adapter = FilesystemManageAdapter([str(tmp_path)])

    result = await adapter.execute(
        ToolCallRequest(
            task_id="task_fs",
            tool_name="filesystem.manage",
            capability=Capability.FILESYSTEM_WRITE,
            input={"operation": "read_file", "path": str(report), "max_chars": 1000},
        )
    )

    assert result.status.value == "succeeded"
    assert "desktop automation test fixture" in result.output["text"]
    assert "Content:" in result.output["terminal_output"][0]["content"]


@pytest.mark.asyncio
async def test_filesystem_manage_describe_folder_extracts_file_content_and_image_ocr(tmp_path) -> None:
    root = tmp_path / "mixed"
    root.mkdir()
    (root / "project_notes.txt").write_text("Alpha project notes about desktop automation.", encoding="utf-8")
    (root / "budget.csv").write_text("name,amount\nhosting,25\n", encoding="utf-8")
    image = root / "ocr-note.png"
    try:
        from PIL import Image, ImageDraw

        canvas = Image.new("RGB", (240, 80), color="white")
        draw = ImageDraw.Draw(canvas)
        draw.text((12, 28), "OCR SAMPLE", fill="black")
        canvas.save(image)
    except Exception:
        image.write_bytes(b"not a real image")
    adapter = FilesystemManageAdapter([str(tmp_path)], provider=FakeVisionProvider())

    result = await adapter.execute(_request(root, "describe_folder", include_ocr=True))

    assert result.status.value == "succeeded"
    descriptions = {Path(item["path"]).name: item for item in result.output["file_descriptions"]}
    assert "desktop automation" in descriptions["project_notes.txt"]["content_preview"]
    assert "hosting" in descriptions["budget.csv"]["content_preview"]
    assert descriptions["ocr-note.png"]["ocr_status"] == "completed"
    assert "OCR SAMPLE" in descriptions["ocr-note.png"]["ocr_text"]
    assert "Described 3 file(s)" in result.output["summary"]


@pytest.mark.asyncio
async def test_filesystem_manage_rejects_path_escape(tmp_path) -> None:
    root = tmp_path / "allowed"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    adapter = FilesystemManageAdapter([str(root)])

    result = await adapter.execute(_request(outside, "inspect_folder"))

    assert result.status.value == "failed"
    assert "outside allowed roots" in (result.error_message or "")


@pytest.mark.asyncio
async def test_filesystem_manage_resolves_desktop_alias_prefix(monkeypatch, tmp_path) -> None:
    fake_home = tmp_path / "home"
    desktop = fake_home / "Desktop"
    desktop.mkdir(parents=True)
    (desktop / "invoice.txt").write_text("invoice content", encoding="utf-8")
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    adapter = FilesystemManageAdapter([str(fake_home)])

    result = await adapter.execute(
        ToolCallRequest(
            task_id="task_fs",
            tool_name="filesystem.manage",
            capability=Capability.FILESYSTEM_WRITE,
            input={"operation": "search", "root": "desktop", "query": "invoice", "include_content": True},
        )
    )

    assert result.status.value == "succeeded"
    assert result.output["entries"][0]["path"] == str((desktop / "invoice.txt").resolve())


# ---- _verify_apply_manifest (docs/ROADMAP.md "Proof": re-check the disk,
# don't trust the adapter's own claim) -------------------------------------

@pytest.mark.asyncio
async def test_verify_apply_manifest_confirms_every_moved_file(tmp_path) -> None:
    root = tmp_path / "downloads"
    root.mkdir()
    (root / "a.txt").write_text("a", encoding="utf-8")
    (root / "b.txt").write_text("b", encoding="utf-8")
    adapter = FilesystemManageAdapter([str(tmp_path)])
    request = _request(
        root,
        "apply_manifest",
        manifest=[
            {"operation": "move", "source": "a.txt", "destination": "docs/a.txt"},
            {"operation": "move", "source": "b.txt", "destination": "docs/b.txt"},
        ],
    )

    result = await adapter.execute(request)
    verification = _verify_apply_manifest(request, result)

    assert verification is not None
    assert verification.checked == 2
    assert verification.verified == 2
    assert verification.missing == []
    assert verification.ok is True


async def _apply_two_file_move(tmp_path: Path) -> tuple[ToolCallRequest, ToolCallResult, Path, Path]:
    root = tmp_path / "downloads"
    root.mkdir()
    (root / "a.txt").write_text("a", encoding="utf-8")
    adapter = FilesystemManageAdapter([str(tmp_path)])
    request = _request(root, "apply_manifest", manifest=[{"operation": "move", "source": "a.txt", "destination": "docs/a.txt"}])
    result = await adapter.execute(request)
    return request, result, root / "a.txt", root / "docs" / "a.txt"


@pytest.mark.asyncio
async def test_verify_apply_manifest_flags_a_destination_missing_after_the_fact(tmp_path) -> None:
    """The scenario the plan's "0 missing" line is meant to catch: the
    adapter reported success, but the destination isn't actually there
    (here, simulated by removing it right after) - verification must not
    take the adapter's own claim at face value.
    """
    request, result, _source, destination = await _apply_two_file_move(tmp_path)
    assert destination.exists()
    destination.unlink()

    verification = _verify_apply_manifest(request, result)

    assert verification is not None
    assert verification.checked == 1
    assert verification.verified == 0
    assert verification.missing == [f"destination not found: {destination}"]
    assert verification.ok is False


@pytest.mark.asyncio
async def test_verify_apply_manifest_flags_a_source_left_behind_after_move(tmp_path) -> None:
    request, result, source, _destination = await _apply_two_file_move(tmp_path)
    # The move already removed the source; recreate it to simulate something
    # else re-populating that path after the fact.
    source.write_text("still here", encoding="utf-8")

    verification = _verify_apply_manifest(request, result)

    assert verification is not None
    assert verification.verified == 0
    assert any("source still present" in item for item in verification.missing)


@pytest.mark.asyncio
async def test_verify_apply_manifest_returns_none_for_a_dry_run(tmp_path) -> None:
    root = tmp_path / "downloads"
    root.mkdir()
    (root / "a.txt").write_text("a", encoding="utf-8")
    adapter = FilesystemManageAdapter([str(tmp_path)])
    request = _request(
        root, "apply_manifest", manifest=[{"operation": "move", "source": "a.txt", "destination": "docs/a.txt"}], dry_run=True,
    )

    result = await adapter.execute(request)

    assert _verify_apply_manifest(request, result) is None
    # Confirms this is genuinely a dry run and not a false pass: nothing moved.
    assert (root / "a.txt").exists()


def test_verify_apply_manifest_returns_none_when_the_output_has_no_manifest() -> None:
    request = ToolCallRequest(
        task_id="task_fs",
        tool_name="filesystem.manage",
        capability=Capability.FILESYSTEM_WRITE,
        input={"operation": "apply_manifest", "root": "/tmp", "manifest": [{"operation": "move", "source": "a", "destination": "b"}]},
    )
    result = ToolCallResult(request_id=request.id, status=ToolResultStatus.SUCCEEDED, output={})

    assert _verify_apply_manifest(request, result) is None


# ---- read_file on files that are not plain text -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_read_file_gives_the_text_of_a_word_file_not_its_bytes(tmp_path) -> None:
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "e2e"))
    import gap_fixtures

    docx = tmp_path / "brief.docx"
    gap_fixtures.write_docx(docx, ["Project brief", f"Reference marker: {gap_fixtures.DOCX_MARKER}."])
    adapter = FilesystemManageAdapter([str(tmp_path)])
    result = await adapter.execute(_request(tmp_path, "read_file", path=str(docx)))

    assert result.status.value == "succeeded"
    assert gap_fixtures.DOCX_MARKER in result.output["text"] and not result.output["text"].startswith("PK")


@pytest.mark.asyncio
async def test_read_file_on_a_folder_says_it_is_a_folder_not_that_it_is_missing(tmp_path) -> None:
    folder = tmp_path / "reports"
    folder.mkdir()
    (folder / "east.txt").write_text("East first sentence.", encoding="utf-8")
    adapter = FilesystemManageAdapter([str(tmp_path)])
    result = await adapter.execute(_request(tmp_path, "read_file", path=str(folder)))

    assert result.status.value != "succeeded"
    message = str(result.error_message)
    assert "is a folder" in message and "inspect_folder" in message and "does not exist" not in message


@pytest.mark.asyncio
async def test_read_file_on_a_binary_file_says_there_is_nothing_to_read(tmp_path) -> None:
    blob = tmp_path / "photo.png"
    blob.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + bytes(range(256)))
    adapter = FilesystemManageAdapter([str(tmp_path)])
    result = await adapter.execute(_request(tmp_path, "read_file", path=str(blob)))

    assert result.status.value == "succeeded"
    assert result.output["text"] == "" and "No readable text" in result.output["summary"]



# ---- search accepts the glob patterns a model writes -----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("query", [
    "budget-2026.csv", "**/budget-2026.csv", "**/budget*.csv", "**/*.csv", "*.CSV", "finance/archive/*.csv",
    "finance\\archive\\budget*.csv",
])
async def test_a_search_pattern_with_a_folder_prefix_finds_the_file(tmp_path, query) -> None:
    nested = tmp_path / "finance" / "archive"
    nested.mkdir(parents=True)
    (nested / "budget-2026.csv").write_text("month,income\n", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("not a csv", encoding="utf-8")
    adapter = FilesystemManageAdapter([str(tmp_path)])

    result = await adapter.execute(_request(tmp_path, "search", query=query))

    assert [Path(entry["path"]).name for entry in result.output["entries"]] == ["budget-2026.csv"]


@pytest.mark.asyncio
async def test_a_pattern_that_matches_nothing_still_finds_nothing(tmp_path) -> None:
    (tmp_path / "notes.txt").write_text("x", encoding="utf-8")
    adapter = FilesystemManageAdapter([str(tmp_path)])

    result = await adapter.execute(_request(tmp_path, "search", query="**/*.csv"))

    assert result.output["entries"] == []


# ---- a word that no file name contains is looked for in the files' text ----------------------------------------------


@pytest.mark.asyncio
async def test_a_search_by_word_looks_in_file_text_when_no_name_matches(tmp_path) -> None:
    (tmp_path / "alpha").mkdir()
    (tmp_path / "beta").mkdir()
    (tmp_path / "alpha" / "plan.txt").write_text("Alpha: ship the parser.\n", encoding="utf-8")
    (tmp_path / "beta" / "kitchen-plan.txt").write_text("Beta: repaint the kitchen, tangerine walls.\n", encoding="utf-8")
    adapter = FilesystemManageAdapter([str(tmp_path)])

    result = await adapter.execute(_request(tmp_path, "search", query="tangerine"))

    assert [Path(entry["path"]).name for entry in result.output["entries"]] == ["kitchen-plan.txt"]
    assert "found in the text" in result.output["summary"] and "tangerine" in result.output["entries"][0]["content_preview"]


@pytest.mark.asyncio
async def test_a_name_match_does_not_trigger_the_text_search(tmp_path) -> None:
    (tmp_path / "tangerine-notes.txt").write_text("nothing about fruit", encoding="utf-8")
    (tmp_path / "other.txt").write_text("a tangerine here", encoding="utf-8")
    adapter = FilesystemManageAdapter([str(tmp_path)])

    result = await adapter.execute(_request(tmp_path, "search", query="tangerine"))

    assert [Path(entry["path"]).name for entry in result.output["entries"]] == ["tangerine-notes.txt"]
    assert "found in the text" not in result.output["summary"]


@pytest.mark.asyncio
async def test_a_large_file_is_not_read_by_the_text_search(tmp_path) -> None:
    (tmp_path / "huge.txt").write_text("tangerine " + "x" * 1_100_000, encoding="utf-8")
    adapter = FilesystemManageAdapter([str(tmp_path)])

    result = await adapter.execute(_request(tmp_path, "search", query="tangerine"))

    assert result.output["entries"] == []



# ---- modified times, shown in a listing unless the call says not to ---------------------------------------------------


@pytest.mark.asyncio
async def test_a_listing_shows_modified_times_unless_the_call_turns_them_off(tmp_path) -> None:
    """"Which files are older than a year?" got sizes only, and the model asked the person which files were old (the sealed Verdict run, 11/14)."""
    import os

    old, new = tmp_path / "old.md", tmp_path / "latest.md"
    old.write_text("a", encoding="utf-8")
    new.write_text("b", encoding="utf-8")
    os.utime(old, (1_577_836_800, 1_577_836_800))  # 2020-01-01
    os.utime(new, (1_767_225_600, 1_767_225_600))  # 2026-01-01
    adapter = FilesystemManageAdapter([str(tmp_path)])

    plain = await adapter.execute(_request(tmp_path, "inspect_folder", with_dates=False))
    dated = await adapter.execute(_request(tmp_path, "inspect_folder"))
    explicit = await adapter.execute(_request(tmp_path, "inspect_folder", with_dates=True))
    searched = await adapter.execute(_request(tmp_path, "search", query="md"))
    written = await adapter.execute(_request(tmp_path, "write_text_file", path=str(tmp_path / "w.txt"), content="x"))

    plain_text = plain.output["terminal_output"][0]["content"]
    dated_text = dated.output["terminal_output"][0]["content"]
    assert ", modified " not in plain_text and "- [file] latest.md (1 bytes)" in plain_text  # with_dates false: sizes only, as before
    assert explicit.output["terminal_output"][0]["content"] == dated_text
    assert ", modified " in searched.output["terminal_output"][0]["content"]  # a search lists the same way
    assert ", modified " not in written.output["terminal_output"][0]["content"]  # a write result is not a listing
    assert "- [file] old.md (1 bytes, modified 2020-01-01 00:00 UTC)" in dated_text
    assert "- [file] latest.md (1 bytes, modified 2026-01-01 00:00 UTC)" in dated_text


def test_only_a_recency_request_turns_the_dates_on() -> None:
    from agent_control.orchestration.call_rewrites import _filesystem_listing_input_with_dates_intent as enrich
    from agent_control.schemas import TaskRecord

    listing = {"operation": "inspect_folder", "root": "C:/x"}
    for text in ("Which file in the folder was modified most recently?", "What is the newest file in Downloads?",
                 "when was budget.csv last modified"):
        task = TaskRecord(objective=text, metadata={"original_message_text": text})
        assert enrich(task, "filesystem.manage", listing) == {**listing, "with_dates": True}, text
    for text in ("List the files in the folder", "Read notes.txt and tell me what it says"):
        task = TaskRecord(objective=text, metadata={"original_message_text": text})
        assert enrich(task, "filesystem.manage", listing) == listing, text
    other = {"operation": "read_file", "path": "C:/x/a.txt"}
    task = TaskRecord(objective="the newest file", metadata={})
    assert enrich(task, "filesystem.manage", other) == other
    assert enrich(task, "browser.open", listing) == listing



# ---- a manifest destination that is a folder ------------------------------------------------------------------------
# Live: asked to "delete everything" in a folder, the model sent apply_manifest with destination "." and the three files were
# renamed trash_2, trash_3, trash_4 outside the folder, then reported as removed.


@pytest.mark.asyncio
async def test_moving_files_onto_their_own_folder_changes_nothing(tmp_path) -> None:
    trash = tmp_path / "trash"
    trash.mkdir()
    for number in range(1, 4):
        (trash / f"scrap-{number}.txt").write_text(f"scrap {number}", encoding="utf-8")
    adapter = FilesystemManageAdapter([str(tmp_path)])
    manifest = [{"source": f"scrap-{n}.txt", "destination": "."} for n in range(1, 4)]

    result = await adapter.execute(_request(trash, "apply_manifest", manifest=manifest))

    assert result.status.value == "failed" and "same file" in result.error_message
    assert sorted(path.name for path in trash.iterdir()) == ["scrap-1.txt", "scrap-2.txt", "scrap-3.txt"]
    assert sorted(path.name for path in tmp_path.iterdir()) == ["trash"]  # nothing renamed out beside it


@pytest.mark.asyncio
async def test_a_folder_destination_means_into_that_folder(tmp_path) -> None:
    root = tmp_path / "photos"
    (root / "pics").mkdir(parents=True)
    (root / "img-1.jpg").write_bytes(b"jpg")
    adapter = FilesystemManageAdapter([str(tmp_path)])

    result = await adapter.execute(_request(root, "apply_manifest", manifest=[{"source": "img-1.jpg", "destination": "pics"}]))

    assert result.status.value == "succeeded"
    assert (root / "pics" / "img-1.jpg").read_bytes() == b"jpg" and not (root / "img-1.jpg").exists()
    assert not (root / "pics_2").exists()


@pytest.mark.asyncio
async def test_a_file_destination_that_exists_is_still_renamed_around(tmp_path) -> None:
    root = tmp_path / "docs"
    root.mkdir()
    (root / "a.txt").write_text("new", encoding="utf-8")
    (root / "b.txt").write_text("old", encoding="utf-8")
    adapter = FilesystemManageAdapter([str(tmp_path)])

    result = await adapter.execute(_request(root, "apply_manifest", manifest=[{"source": "a.txt", "destination": "b.txt"}]))

    assert result.status.value == "succeeded"
    assert (root / "b.txt").read_text(encoding="utf-8") == "old" and (root / "b_2.txt").read_text(encoding="utf-8") == "new"



@pytest.mark.asyncio
async def test_writing_over_an_existing_file_says_it_was_not_changed_and_how_to_replace_it(tmp_path) -> None:
    # Live: asked to change greeting.txt, the model wrote greeting_2.txt, read greeting.txt (still "hello"), and repeated the
    # same call until the task was blocked, because nothing said what to do differently.
    (tmp_path / "greeting.txt").write_text("hello", encoding="utf-8")
    adapter = FilesystemManageAdapter([str(tmp_path)])

    kept = await adapter.execute(_request(tmp_path, "write_text_file", path=str(tmp_path / "greeting.txt"), content="goodbye"))
    replaced = await adapter.execute(
        _request(tmp_path, "write_text_file", path=str(tmp_path / "greeting.txt"), content="goodbye", overwrite=True)
    )

    assert (tmp_path / "greeting_2.txt").read_text(encoding="utf-8") == "goodbye"
    assert "greeting.txt itself was NOT changed" in kept.output["summary"] and "overwrite set to true" in kept.output["summary"]
    assert (tmp_path / "greeting.txt").read_text(encoding="utf-8") == "goodbye"  # the second call replaced it
    assert "NOT changed" not in replaced.output["summary"]


@pytest.mark.asyncio
async def test_text_is_never_written_over_a_workbook_or_any_file_that_is_not_text(tmp_path) -> None:
    """Live (challenge e2): `expenses.xlsx` (1.5 KB) was overwritten with 95 bytes of plain text, and the answer said a row had been added."""
    workbook = tmp_path / "expenses.xlsx"
    workbook.write_bytes(b"PK\x03\x04" + b"\x00" * 64)  # a zip container, as every .xlsx is
    unnamed = tmp_path / "data"  # no extension, but its bytes are not text
    unnamed.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00")
    adapter = FilesystemManageAdapter([str(tmp_path)])

    over = await adapter.execute(_request(tmp_path, "write_text_file", path=str(workbook), content="A4=2026-11", overwrite=True))
    appended = await adapter.execute(_request(tmp_path, "write_text_file", path=str(workbook), content="A4=2026-11", append=True))
    fresh = await adapter.execute(_request(tmp_path, "write_text_file", path=str(tmp_path / "new.docx"), content="hello"))
    sniffed = await adapter.execute(_request(tmp_path, "write_text_file", path=str(unnamed), content="x", overwrite=True))

    for result in (over, appended, fresh, sniffed):
        assert result.status == ToolResultStatus.FAILED and "Nothing was changed" in (result.error_message or "")
    assert "openpyxl" in (over.error_message or "")
    assert workbook.read_bytes().startswith(b"PK\x03\x04") and unnamed.read_bytes().startswith(b"\x89PNG")  # untouched
    assert not (tmp_path / "new.docx").exists()

    plain = await adapter.execute(_request(tmp_path, "write_text_file", path=str(tmp_path / "notes.txt"), content="fine"))
    assert plain.status == ToolResultStatus.SUCCEEDED and (tmp_path / "notes.txt").read_text(encoding="utf-8") == "fine"


# ---- read_file keeps the lines of the file ---------------------------------------------------------------------------
# Live: a CSV came back as "name,score Ana,71 Ben,88 Cleo,93 ..." on one line, the scripts the model wrote could not parse it, and
# the task ran out of steps asking the user to paste the file.


@pytest.mark.asyncio
async def test_read_file_keeps_each_line_of_a_csv_on_its_own_line(tmp_path) -> None:
    (tmp_path / "scores.csv").write_bytes(b"name,score\r\nAna,71\r\nBen,88\r\n\r\n\r\n\r\nCleo,93\r\n")
    adapter = FilesystemManageAdapter([str(tmp_path)])

    result = await adapter.execute(_request(tmp_path, "read_file", path=str(tmp_path / "scores.csv")))

    assert result.output["text"] == "name,score\nAna,71\nBen,88\n\nCleo,93"
    assert "Content:\nname,score\nAna,71\nBen,88" in result.output["terminal_output"][0]["content"]


@pytest.mark.asyncio
async def test_read_file_still_tidies_runs_of_spaces_and_tabs(tmp_path) -> None:
    (tmp_path / "notes.txt").write_bytes(b"a   b\t\tc \n   indented line\n")
    adapter = FilesystemManageAdapter([str(tmp_path)])

    result = await adapter.execute(_request(tmp_path, "read_file", path=str(tmp_path / "notes.txt")))

    assert result.output["text"] == "a b c\nindented line"


@pytest.mark.asyncio
async def test_a_listing_asked_for_through_the_input_model_carries_dates_by_default(tmp_path) -> None:
    """Verdict 2 fin2_d3: the dates-by-default fix passed its tests (a bare dict) and did nothing live, because the input model filled with_dates=False into every
    validated call and an explicit False overrides the default. The call as the Operator makes it goes through the model."""
    from agent_control.tools.contracts import FilesystemInspectInput, FilesystemSearchInput

    (tmp_path / "recent.txt").write_text("x", encoding="utf-8")
    adapter = FilesystemManageAdapter([str(tmp_path)])
    validated = FilesystemInspectInput(operation="inspect_folder", root=str(tmp_path)).model_dump()
    assert validated["with_dates"] is None  # not False: nobody said so
    listed = await adapter.execute(_request(tmp_path, "inspect_folder", **{k: v for k, v in validated.items() if k not in ("operation", "root")}))
    assert listed.output["with_dates"] is True and ", modified " in listed.output["terminal_output"][0]["content"]
    searched = FilesystemSearchInput(operation="search", root=str(tmp_path), query="*.txt").model_dump()
    assert searched["with_dates"] is None
    off = await adapter.execute(_request(tmp_path, "inspect_folder", with_dates=False))  # an explicit no still means no
    assert off.output["with_dates"] is False and ", modified " not in off.output["terminal_output"][0]["content"]


@pytest.mark.asyncio
async def test_a_listing_says_which_folders_it_did_not_open_so_a_largest_file_is_not_named_from_half_the_tree(tmp_path) -> None:
    """Sealed Verdict 2 fin2_d1: the biggest file was three levels down, the listing stopped at two, and the answer named the three biggest of what it saw."""
    (tmp_path / "alpha" / "deep").mkdir(parents=True)
    (tmp_path / "alpha" / "deep" / "glacier.bin").write_bytes(b"x" * 40_000)
    (tmp_path / "alpha" / "seed.bin").write_bytes(b"x" * 2_000)
    (tmp_path / "empty").mkdir()
    (tmp_path / "beta").mkdir()
    (tmp_path / "beta" / "boulder.bin").write_bytes(b"x" * 75_000)
    adapter = FilesystemManageAdapter([str(tmp_path)])

    shallow = await adapter.execute(_request(tmp_path, "inspect_folder", max_depth=2))
    assert shallow.output["not_opened"] == ["alpha/deep"]  # an empty folder is not a hidden one
    assert "Not opened (deeper than max_depth 2): alpha/deep." in shallow.output["summary"] and "larger max_depth" in shallow.output["summary"]
    assert "Not opened" in shallow.output["terminal_output"][0]["content"].splitlines()[0]  # in the first line the model reads
    deeper = await adapter.execute(_request(tmp_path, "inspect_folder", max_depth=3))
    assert deeper.output["not_opened"] == [] and "glacier.bin" in deeper.output["terminal_output"][0]["content"] and "Not opened" not in deeper.output["summary"]
    capped = await adapter.execute(_request(tmp_path, "inspect_folder", max_depth=3, max_entries=2))
    assert "Stopped at 2 items; there may be more." in capped.output["summary"]


def test_the_message_after_an_auto_rename_names_adding_to_the_file_as_well_as_replacing_it() -> None:
    """Live 11/19 (cont_that_file_is_the_one_just_made): "add a fifth one to that file" wrote errands_2.txt and the message only offered a replacement."""
    import inspect

    from agent_control.tools import filesystem_manage

    source = inspect.getsource(filesystem_manage)
    assert "To add to the end of it, call write_text_file again with the same" in source and "append set to true; to replace it, with overwrite set to true" in source


@pytest.mark.asyncio
async def test_a_name_that_is_not_there_is_answered_with_the_names_that_are(tmp_path) -> None:
    """Live 12/22: the short view of a listing was cut, and the 9B tried fourteen surnames one after another, each "file does not exist"."""
    letters = tmp_path / "home" / "letters"
    letters.mkdir(parents=True)
    for name in ("barker.txt", "becker.txt", "whitlock.txt", ".hidden"):
        (letters / name).write_text("x", encoding="utf-8")
    (tmp_path / "secret").mkdir()
    adapter = FilesystemManageAdapter([str(tmp_path / "home")])

    async def said(operation: str, **payload) -> str:
        result = await adapter.execute(ToolCallRequest(task_id="t", tool_name="filesystem.manage", capability=Capability.FILESYSTEM_WRITE, input={"operation": operation, **payload}))
        return str(result.error_message)

    missing = await said("read_file", path=str(letters / "bekker.txt"))
    assert "there are 3 files: becker.txt, barker.txt, whitlock.txt" in missing and "hidden" not in missing  # the closest first
    assert "there is 1 folder: letters" in await said("inspect_folder", root=str(tmp_path / "home" / "leters"))
    assert (await said("read_file", path=str(tmp_path / "home" / "no" / "a.txt"))).endswith("a.txt")  # its folder is not there either
    for number in range(400):
        (letters / f"photo_{number:03}.jpg").write_text("x", encoding="utf-8")
    many = await said("read_file", path=str(letters / "holiday.jpg"))
    assert "403 files" in many and many.endswith(", ...") and len(many) < 700
    top = FilesystemManageAdapter([str(tmp_path / "home" / "gone")])  # what lies beside a folder that may be used is not told
    result = await top.execute(ToolCallRequest(task_id="t", tool_name="filesystem.manage", capability=Capability.FILESYSTEM_WRITE, input={"operation": "inspect_folder", "root": str(tmp_path / "home" / "gone")}))
    assert "letters" not in str(result.error_message)
