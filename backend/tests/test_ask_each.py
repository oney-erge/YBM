"""One question to every file of a folder, and one table (tools/ask_each.py). The model here is a stand-in that reads the file it is shown and nothing else."""

from __future__ import annotations

import csv
import json
import re
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from agent_control.config import AppSettings, CapabilityPolicy
from agent_control.orchestration import ladder
from agent_control.orchestration.repeats import succeeded_side_effect
from agent_control.orchestration.task_record import result_fields
from agent_control.schemas import Capability, ToolCallRequest
from agent_control.tools import ask_each
from agent_control.tools.contracts import DocumentManageInput
from agent_control.tools.document_manage import DocumentManageAdapter, _verify_document_manage
from tests.helpers import make_repos

RECEIPTS = {
    "c.txt": "Green Grocer\n3 March 2026\nTOTAL 12.50",
    "a.txt": "Thank you for shopping at Nolan Hardware on 2026-02-11.\nYou paid 240.00",
    "sub/b.txt": "City Books\n01.02.2026\nTotal: 7.25",
    "note.txt": "Buy milk",
}
ANSWERS = {
    "Green Grocer": ("2026-03-03", "Green Grocer", "12.50"), "Nolan Hardware": ("2026-02-11", "Nolan Hardware", "240.00"), "City Books": ("2026-02-01", "City Books", "7.25"),
}


class Reader:
    """Answers from the document in front of it. `wrong` answers come first, for the file they name."""

    def __init__(self, wrong: dict[str, list[object]] | None = None) -> None:
        self.asked: list[str] = []
        self.schemas: list[dict] = []
        self.wrong = wrong or {}

    async def generate_structured(self, system, user, output_model, *, temperature=None, response_schema=None, grammar=True):
        self.asked.append(user)
        self.schemas.append(response_schema)
        text = user.split("<<<", 1)[1]
        for shop, (day, name, total) in ANSWERS.items():
            if shop in text:
                queue = self.wrong.get(shop) or []
                answer = queue.pop(0) if queue else {"rows": [{"words_in_the_file": shop, "how_it_follows": "", "date": day, "shop": name, "total": total}]}
                if isinstance(answer, Exception):
                    raise answer
                return output_model.model_validate(answer)
        return output_model(rows=[])


async def _run(tmp_path: Path, reader: Reader, *, files: dict[str, str] | None = None, repos=None, task=None, page_reader=None, **payload):
    folder = tmp_path / "receipts"
    for name, text in (RECEIPTS if files is None else files).items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text, encoding="utf-8")
    if repos is None:
        repos, _audit = make_repos(tmp_path)
        task = repos.tasks.create("the receipts")
    adapter = DocumentManageAdapter(repos.artifacts, provider=reader, allowed_roots=[str(tmp_path)], page_reader=page_reader)  # type: ignore[arg-type]
    asked = {"operation": "ask_each", "source_paths": [str(folder)], "question": "What was paid, when and where?", "columns": ["date", "shop", "total"], **payload}
    DocumentManageInput.model_validate(asked)
    request = ToolCallRequest(task_id=task.id, tool_name="document.manage", capability=Capability.FILESYSTEM_WRITE, input=asked)
    return await adapter.execute(request), request, repos, task


def _table(path: Path) -> list[list[str]]:
    with path.open(encoding="utf-8", newline="") as file:
        return list(csv.reader(file))


@pytest.mark.asyncio
async def test_every_file_is_asked_once_and_the_table_is_sorted_summed_and_saved_where_it_was_asked(tmp_path) -> None:
    reader = Reader()
    result, request, repos, task = await _run(tmp_path, reader, sort_by="date", output_name=str(tmp_path / "out" / "summary.csv"))
    assert result.status.value == "succeeded", result.error_message
    assert _table(tmp_path / "out" / "summary.csv") == [
        ["date", "shop", "total"], ["2026-02-01", "City Books", "7.25"], ["2026-02-11", "Nolan Hardware", "240.00"], ["2026-03-03", "Green Grocer", "12.50"],
    ]
    assert len(reader.asked) == 4 and all(asked.count("<<<") == 1 for asked in reader.asked)  # one file in front of it at a time, the subfolder too
    said = result.output["summary"]
    assert "The column total adds up to 259.75." in said and "Nothing asked for in: note.txt." in said and str(tmp_path / "out" / "summary.csv") in said
    with_files = next(Path(match) for match in re.findall(r"file each is from: (.+?\.csv)", said))
    assert _table(with_files)[1][0] == str(tmp_path / "receipts" / "sub" / "b.txt")  # what a program needs to move the files by what they say
    assert _verify_document_manage(request, result).verified == 1
    assert repos.artifacts.list_for_task(task.id)[0].uri == str(tmp_path / "out" / "summary.csv")


@pytest.mark.asyncio
async def test_the_answer_is_held_to_the_columns_and_to_the_words_of_the_file(tmp_path) -> None:
    made_up = {"rows": [{"words_in_the_file": "Harbor Cafe, 88.00 euros", "how_it_follows": "", "date": "2026-01-01", "shop": "Harbor Cafe", "total": "88.00"}]}
    reader = Reader({"Green Grocer": [made_up], "City Books": [made_up, made_up]})
    result, *_ = await _run(tmp_path, reader)
    row = reader.schemas[0]["properties"]["rows"]["items"]
    assert list(row["properties"]) == ["words_in_the_file", "how_it_follows", "date", "shop", "total"] and row["additionalProperties"] is False
    rows = {row[0] for row in _table(Path(result.output["path"]))}
    assert any(name.endswith("c.txt") for name in rows)
    assert "Green Grocer" in result.output["summary"]  # asked again, and right the second time
    assert "Look at these yourself before you use them: b.txt" in result.output["summary"]  # wrong twice: kept, and said


@pytest.mark.asyncio
async def test_a_call_that_was_stopped_goes_on_where_it_ended(tmp_path) -> None:
    away = ValueError("LLM provider returned no result")
    away.__cause__ = httpx.ConnectError("refused")
    reader = Reader({"Green Grocer": [away]})
    result, _request, repos, task = await _run(tmp_path, reader)
    assert result.status.value == "failed" and "no result" in str(result.error_message)
    before = len(reader.asked)
    result, *_ = await _run(tmp_path, reader, repos=repos, task=task, sort_by="total")  # another order is not another question
    assert result.status.value == "succeeded" and len(reader.asked) - before == 3  # a.txt was answered before the stop and is not asked again
    assert result.output["row_count"] == 3


@pytest.mark.asyncio
async def test_out_of_time_says_how_to_go_on(tmp_path, monkeypatch) -> None:
    reader = Reader()
    monkeypatch.setattr(ask_each, "time", SimpleNamespace(monotonic=lambda: 1000.0 * len(reader.asked)))
    result, request, repos, task = await _run(tmp_path, reader)
    # Work that went on is not a failed step: two of those in a row are taken for a way that does not work.
    assert result.status.value == "succeeded" and "1 of 4 are read" in result.output["summary"] and "exactly the same call" in result.output["summary"]
    assert _verify_document_manage(request, result) is None and "path" not in result.output
    entry = {"tool_name": "document.manage", "input": request.input, **result_fields(result)}
    assert entry["goes_on"] is True and succeeded_side_effect([entry], "document.manage", request.input) is None  # so the same call is run and not answered from the record
    assert succeeded_side_effect([{**entry, "goes_on": False}], "document.manage", request.input) is not None
    monkeypatch.undo()
    result, *_ = await _run(tmp_path, reader, repos=repos, task=task)
    assert result.status.value == "succeeded" and len(reader.asked) == 4


@pytest.mark.asyncio
async def test_a_file_that_cannot_be_read_is_said_and_the_others_are_done(tmp_path) -> None:
    folder = tmp_path / "receipts"
    folder.mkdir()
    (folder / "photo.jpg").write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF")
    (folder / "broken.pdf").write_bytes(b"%PDF-1.4 not really")
    (folder / ".hidden").write_text("Green Grocer", encoding="utf-8")
    reader = Reader({"Nolan Hardware": [ValueError("not JSON")]})
    result, *_ = await _run(tmp_path, reader)
    said = result.output["summary"]
    assert result.output["row_count"] == 2 and "NOT read: " in said
    assert "photo.jpg (no text can be read out of it)" in said and "broken.pdf (no text can be read out of it)" in said and "a.txt (the model gave no usable answer about it)" in said


@pytest.mark.asyncio
async def test_a_long_file_is_read_in_parts_and_a_row_found_twice_is_one_row(tmp_path) -> None:
    long = "Green Grocer\n" + "filler line\n" * 1500 + "Green Grocer again\n"
    reader = Reader()
    result, *_ = await _run(tmp_path, reader, files={"long.txt": long})
    assert len(reader.asked) == 3 and max(len(asked) for asked in reader.asked) < ask_each.PART_CHARS + 500
    assert result.output["row_count"] == 1


@pytest.mark.asyncio
async def test_made_again_it_replaces_its_own_table_and_never_a_file_of_the_person(tmp_path) -> None:
    theirs = tmp_path / "summary.csv"
    theirs.write_text("mine", encoding="utf-8")
    reader = Reader()
    result, _request, repos, task = await _run(tmp_path, reader, output_name=str(theirs))
    assert theirs.read_text(encoding="utf-8") == "mine" and result.output["path"] == str(tmp_path / "summary_2.csv")
    out = tmp_path / "again.csv"
    for sort_by in ("date", "shop"):
        result, *_ = await _run(tmp_path, reader, repos=repos, task=task, output_name=str(out), sort_by=sort_by)
        assert result.output["path"] == str(out)
    assert [row[1] for row in _table(out)[1:]] == ["City Books", "Green Grocer", "Nolan Hardware"]


@pytest.mark.asyncio
async def test_a_workbook_when_one_is_asked_for_and_nothing_outside_the_allowed_folders(tmp_path) -> None:
    result, request, *_ = await _run(tmp_path, Reader(), output_name=str(tmp_path / "summary.xlsx"))
    assert result.output["path"].endswith("summary.xlsx") and _verify_document_manage(request, result).verified == 1
    outside, *_ = await _run(tmp_path, Reader(), source_paths=[str(tmp_path.parent)])
    assert outside.status.value == "failed" and "outside configured document roots" in str(outside.error_message)
    gone, *_ = await _run(tmp_path, Reader(), source_paths=[str(tmp_path / "nowhere")])
    assert gone.status.value == "failed" and "not there" in str(gone.error_message)
    order, *_ = await _run(tmp_path, Reader(), sort_by="price")
    assert order.status.value == "failed" and "sort_by has to be one of the columns: date, shop, total" in str(order.error_message)


@pytest.mark.parametrize("missing", ["question", "columns", "source_paths"])
def test_the_call_says_what_it_needs(missing: str) -> None:
    asked = {"operation": "ask_each", "source_paths": ["C:/x"], "question": "what", "columns": ["a"]}
    with pytest.raises(ValueError, match=missing):
        DocumentManageInput.model_validate({key: value for key, value in asked.items() if key != missing})


def test_numbers_are_sorted_as_numbers_and_empty_cells_come_last() -> None:
    here = Path("x")
    rows = [(here, ["9.50"]), (here, [""]), (here, ["100"]), (here, ["12"])]
    assert [row[1][0] for row in ask_each.ordered(rows, 0)] == ["9.50", "12", "100", ""]
    assert [row[1][0] for row in ask_each.ordered(rows, 0, descending=True)] == ["100", "12", "9.50", ""]
    assert ask_each.sums(rows, ["amount"]) == {"amount": 121.5} and ask_each.sums([(here, ["x"])], ["name"]) == {}


# --- the hint: three files of one folder opened one after another ----------------------------------------------------------------------------

def _read(path: str, status: str = "succeeded") -> dict:
    return {"tool_name": "filesystem.manage", "input": {"operation": "read_file", "path": path}, "status": status, "output_summary": "text"}


def _hint(steps: list[dict], *, request: str = "who is coming, from the letters", given: set[str] | None = None, each_enabled: bool = True):
    return ladder.next_hint(request, steps, given or set(), code_enabled=True, each_enabled=each_enabled)


def test_the_third_file_of_one_folder_brings_the_one_call_that_reads_them_all() -> None:
    three = [_read("C:/letters/a.txt"), _read("C:\\letters\\b.txt"), _read("c:/Letters/c.txt")]
    assert _hint(three[:2]) is None
    hint = _hint(three)
    assert hint is not None and hint.id == "each" and "document.manage ask_each" in hint.text
    assert _hint(three, given={"each"}) is None and _hint(three, each_enabled=False) is None
    assert _hint([*three[:2], _read("C:/letters/c.txt", "failed")]) is None
    assert _hint([*three[:2], _read("C:/letters/b.txt")]) is None and _hint([*three[:2], _read("C:/other/c.txt")]) is None
    used = {"tool_name": "document.manage", "input": {"operation": "ask_each"}, "status": "succeeded", "output_summary": "Read 3 files"}
    assert _hint([used, *three]) is None


def test_adding_up_is_pointed_at_both_ways() -> None:
    two = [_read("C:/receipts/a.txt"), _read("C:/receipts/b.txt")]
    hint = _hint(two, request="add up the receipts")
    assert hint is not None and hint.id == "tally" and "code.interpreter" in hint.text and "ask_each" in hint.text
    alone = _hint(two, request="add up the receipts", each_enabled=False)
    assert alone is not None and "ask_each" not in alone.text


def test_what_is_kept_can_be_read_back(tmp_path) -> None:
    kept = tmp_path / "kept.json"
    kept.write_text(json.dumps({}), encoding="utf-8")
    assert ask_each.files_of([tmp_path]) == [ask_each.Source("kept.json", str(kept), date.today())]


# --- pages of a website ---------------------------------------------------------------------------------------------------------------------------

SITE = {
    "/": "<title>Shops</title><nav><a href='/about'>About</a></nav><ul><li><a href='/shop/1'>Green Grocer</a></li><li><a href='shop/2#top'>Nolan Hardware</a></li>"
         "<li><a href='/shop/1'>again</a></li><li><a href='https://elsewhere.example/x'>a partner</a></li></ul>",
    "/shop/1": "<h1>Green Grocer</h1><script>var total = 9999</script><p>TOTAL 12.50 on 3 March 2026</p>",
    "/shop/2": "<h1>Nolan Hardware</h1><p>You paid 240.00</p>",
    "/about": "<h1>City Books</h1>",
}


def _web(calls: list[str]):
    """The real web tool over a made-up site, so its own host checks are what stands between the call and the network."""
    from agent_control.config import HttpRequestAdapterConfig, SecretVaultConfig
    from agent_control.tools.http_request import HttpRequestAdapter

    def answer(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        page = SITE.get(request.url.path)
        return httpx.Response(200 if page else 404, text=page or "", headers={"content-type": "text/html"})

    adapter = HttpRequestAdapter(HttpRequestAdapterConfig(enabled=True, allowed_hosts=["shops.test"]), SecretVaultConfig(), transport=httpx.MockTransport(answer))
    return lambda: adapter


@pytest.mark.asyncio
async def test_every_page_that_the_list_links_to_is_read_and_nothing_else(tmp_path) -> None:
    calls: list[str] = []
    reader = Reader()
    result, *_ = await _run(tmp_path, reader, page_reader=_web(calls), source_paths=["http://shops.test/"], linked_pages=True, sort_by="total", descending=True)
    assert result.status.value == "succeeded", result.error_message
    assert calls == ["http://shops.test/", "http://shops.test/shop/1", "http://shops.test/shop/2"]  # not the menu, not the partner, not twice
    assert [row[2] for row in _table(Path(result.output["path"]))[1:]] == ["Nolan Hardware", "Green Grocer"]
    assert _table(Path(result.output["path"]))[0][0] == "page" and "Read 2 pages one by one" in result.output["summary"]
    assert all("9999" not in asked and "<p>" not in asked for asked in reader.asked)
    assert result.output["visited_urls"] == calls  # what the activity log says was contacted


@pytest.mark.asyncio
async def test_a_page_is_read_only_where_the_web_tool_may_read_it(tmp_path) -> None:
    calls: list[str] = []
    refused, *_ = await _run(tmp_path, Reader(), page_reader=_web(calls), source_paths=["http://127.0.0.1:8000/admin"], linked_pages=True)
    assert refused.status.value == "failed" and calls == []
    off, *_ = await _run(tmp_path, Reader(), source_paths=["http://shops.test/"])
    assert off.status.value == "failed" and "http.request is off" in str(off.error_message)
    both, *_ = await _run(tmp_path, Reader(), page_reader=_web(calls), source_paths=["http://shops.test/", str(tmp_path)])
    assert both.status.value == "failed" and "one call for the files" in str(both.error_message)
    none, *_ = await _run(tmp_path, Reader(), page_reader=_web(calls), source_paths=["http://shops.test/"], linked_pages=True, link_contains="/people/")
    assert none.status.value == "failed" and "'/people/'" in str(none.error_message)


@pytest.mark.asyncio
@pytest.mark.parametrize(("rule", "read", "why"), [
    ({}, True, ""),
    ({"deny_patterns": ["shops.test/lamp"]}, False, "pattern_denied"),
    ({"scopes": ["http://other.test"]}, False, "scope_not_allowed"),
    ({"scopes": ["http://shops.test"]}, True, ""),
    ({"requires_approval": True}, False, "needs a yes first"),
    ({"enabled": False}, False, "http.request is off"),
])
async def test_a_page_is_held_to_the_rules_of_the_web_tool_itself(tmp_path, rule, read, why) -> None:
    from agent_control.tools import document_manage, http_request
    from agent_control.tools.spec import RegistryDeps

    settings = AppSettings(
        _env_file=None, capabilities={Capability.NETWORK_HTTP: CapabilityPolicy(**{"enabled": True, "requires_approval": False, **rule})},
        adapters={"http_request": {"enabled": True, "allowed_hosts": ["shops.test"]}},
    )
    repos, _audit = make_repos(tmp_path)
    calls: list[str] = []
    definitions, adapters = [], {}
    deps = RegistryDeps(settings=settings, artifact_repository=repos.artifacts, provider=Reader(), backend_base_url="http://127.0.0.1:1")
    for tool in (http_request, document_manage):
        tool.register(deps, definitions, adapters)

    def page(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, text="<html><body>Green Grocer TOTAL 12.50</body></html>", headers={"content-type": "text/html"})

    if "http.request" in adapters:
        adapters["http.request"]._transport = httpx.MockTransport(page)
    lent = adapters["document.manage"].page_reader
    result, *_ = await _run(tmp_path, Reader(), page_reader=lent, source_paths=["http://shops.test/lamp"])
    assert (result.status.value == "succeeded") is read and calls == (["http://shops.test/lamp"] if read else [])
    assert why in str(result.error_message or "")


@pytest.mark.asyncio
async def test_a_file_the_person_has_is_not_written_over_because_it_was_sent_before(tmp_path) -> None:
    from agent_control.schemas import Artifact, ArtifactType

    repos, _audit = make_repos(tmp_path)
    task = repos.tasks.create("send me budget.csv, then make a table of the receipts")
    mine = tmp_path / "budget.csv"
    mine.write_text("a year of my own work\n", encoding="utf-8")
    repos.artifacts.create(Artifact(task_id=task.id, type=ArtifactType.DOCUMENT, uri=str(mine), metadata={"source": "artifact.deliver"}))
    first, *_ = await _run(tmp_path, Reader(), repos=repos, task=task, output_name=str(mine))
    assert mine.read_text(encoding="utf-8") == "a year of my own work\n" and first.output["path"] == str(tmp_path / "budget_2.csv")
    again, *_ = await _run(tmp_path, Reader(), repos=repos, task=task, output_name=str(tmp_path / "budget_2.csv"))
    assert again.output["path"] == str(tmp_path / "budget_2.csv")  # its own first try is written again, not laid beside


@pytest.mark.asyncio
async def test_a_huge_file_costs_what_is_read_of_it_and_says_so(tmp_path) -> None:
    line = "2026-12-22 INFO something happened here\n"
    reader = Reader()
    result, *_ = await _run(tmp_path, reader, files={"server.log": line * (20 * 1024 * 1024 // len(line))})
    limit = ask_each.MAX_PARTS * ask_each.PART_CHARS
    assert result.status.value == "succeeded" and sum(len(asked) for asked in reader.asked) < limit * 1.2
    assert f"only its first {limit} characters were read" in result.output["summary"]


def test_a_folder_with_too_many_files_is_not_listed_to_its_end(tmp_path, monkeypatch) -> None:
    for name in (".hidden/secret.txt", *(f"f{n}.txt" for n in range(9))):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text("x", encoding="utf-8")
    assert [source.name for source in ask_each.files_of([tmp_path])] == [f"f{n}.txt" for n in range(9)]
    monkeypatch.setattr(ask_each, "MAX_FILES", 3)
    assert len(ask_each.files_of([tmp_path])) == 4  # enough to say that there are too many


@pytest.mark.asyncio
async def test_a_long_file_goes_on_at_the_part_where_it_was_stopped_and_the_person_sees_how_far_it_is(tmp_path) -> None:
    text = {"long.txt": "".join(f"{shop}\n{'x' * 8970}\n" for shop in ("Green Grocer TOTAL 12.50", "City Books 7.25", "Nolan Hardware 240.00"))}
    reader, told = Reader(), []
    source = tmp_path / "long.txt"
    source.write_text(text["long.txt"], encoding="utf-8")

    async def read(place: str) -> str:
        return Path(place).read_text(encoding="utf-8")

    async def collect(go_on) -> ask_each.Collected:
        return await ask_each.collect(
            reader, ask_each.files_of([source]), "What was paid?", ["date", "shop", "total"], read=read, kept=tmp_path / "kept.json", told=told.append, go_on=go_on,
        )

    stopped = await collect(lambda: len(reader.asked) < 2)  # the person paused the task while the second part was read
    assert stopped.left == 1 and stopped.rows == [] and len(reader.asked) == 2
    done = await collect(lambda: True)
    parts = len(ask_each._parts(text["long.txt"]))
    assert parts == 3 and len(reader.asked) == parts and done.left == 0  # no part was asked about twice
    assert {row[1] for _source, row in done.rows} == {"Green Grocer", "City Books", "Nolan Hardware"} and told[0] == "0 of 1 read"


def test_what_a_long_step_has_got_to_is_in_the_line_the_person_sees() -> None:
    from agent_control.channels.task_notify import progress_text
    from agent_control.schemas import TaskRecord, TaskStatus

    step = {"tool_name": "document.manage", "input": {"operation": "ask_each"}, "status": "succeeded"}
    task = TaskRecord(objective="x", status=TaskStatus.RUNNING, metadata={"operator_history": [step], "progress_waiting_seconds": 90, "progress_under_way": "120 of 300 read, about 4 min left"})
    assert progress_text(task).endswith("(120 of 300 read, about 4 min left)")


def test_the_third_page_of_one_site_brings_it_too() -> None:
    pages = [{"tool_name": "http.request", "input": {"method": "GET", "url": f"http://club.test/members/{n}"}, "status": "succeeded", "output_summary": "text"} for n in (1, 2, 3)]
    assert _hint(pages[:2]) is None
    hint = _hint(pages)
    assert hint is not None and hint.id == "each" and "linked_pages true" in hint.text


def test_one_thing_written_down_in_halves_is_one_row_and_two_things_stay_two() -> None:
    assert ask_each._whole([["Tom Becker", ""], ["", "5"]]) == [["Tom Becker", "5"]]
    assert ask_each._whole([["Tom Becker", ""], ["Ann Lee", "2"]]) == [["Tom Becker", ""], ["Ann Lee", "2"]]
    assert ask_each._whole([["Tom Becker", "5"], ["Ann Lee", "2"]]) == [["Tom Becker", "5"], ["Ann Lee", "2"]]


def test_a_row_found_in_two_places_is_one_row_and_two_equal_lines_are_two() -> None:
    text = "Kettle, now 50.21\nShipping free over 50\nMilk 1.20\nMilk 1.20\n"
    assert ask_each._once([("Kettle, now 50.21", ["kettle", "50.21"]), ("Shipping free over 50", ["kettle", "50.21"])], text) == [["kettle", "50.21"]]
    assert ask_each._once([("Milk 1.20", ["milk", "1.20"])] * 3, text) == [["milk", "1.20"]] * 2


@pytest.mark.parametrize(
    ("cell", "text", "near", "expected"),
    [
        ("2026-01-13", "I will do it by January 13.", date(2026, 12, 22), "2027-01-13"),  # still to come, seen from December
        ("2026-12-02", "Paid on December 2.", date(2026, 1, 9), "2025-12-02"),  # behind, seen from January
        ("2026-01-13", "Meeting of 3 January 2026: by January 13.", date(2026, 12, 22), "2026-01-13"),  # the document has its year
        ("2025-03-04", "Bought 3/4/25", date(2026, 12, 22), "2025-03-04"),
        ("2027-02-29", "On February 29.", date(2027, 12, 22), "2028-02-29"),
        ("Nolan Hardware", "Nolan Hardware", date(2026, 12, 22), "Nolan Hardware"),
    ],
)
def test_a_date_without_a_year_is_the_nearest_one_to_the_day_the_document_is_from(cell: str, text: str, near: date, expected: str) -> None:
    assert ask_each._with_year(cell, text, near) == expected


def test_a_cell_may_be_a_bare_number() -> None:
    """Held to text, the 9B that wants to write 5 closes the object inside the quotation mark it is given (live 12/22: a column of brackets)."""
    schema = ask_each.answer_schema(["name", "people"])["properties"]["rows"]["items"]["properties"]
    assert {"type": "number"} in schema["people"]["anyOf"]
    assert ask_each.EachAnswer.model_validate({"rows": [{"people": 5, "total": 12.5, "none": None}]}).rows == [{"people": "5", "total": "12.5", "none": ""}]


def _listing(*names: str) -> dict:
    shown = "\n".join([f"Found {len(names)} item(s) under C:\\letters.", "", "Entries:", *[f"- [file] {name} (125 bytes, modified 2026-12-22 22:16 UTC)" for name in names]])
    return {"tool_name": "filesystem.manage", "input": {"operation": "inspect_folder", "root": "C:\\letters"}, "status": "succeeded", "output_summary": shown}


def _page(html: str) -> dict:
    return {"tool_name": "http.request", "input": {"url": "http://127.0.0.1/"}, "status": "succeeded", "output_summary": f"HTTP GET returned 200.\n\n--- page source ---\n{html}"}


def test_a_folder_of_texts_brings_the_call_as_soon_as_it_is_listed() -> None:
    """Live 12/22: the 9B listed 12 receipts and asked six times for a plan by type; four notes were read in one go, before the word after the third could be said."""
    hint = _hint([_listing("a (1).txt", "b.txt", "c.eml", "table.csv")])
    assert hint is not None and hint.id == "listed" and "these 3 files" in hint.text and "document.manage ask_each" in hint.text
    assert _hint([_listing("a.txt", "b.txt", "c.csv", "d.xlsx", "e.png")]) is None  # tables and pictures are not read by asking
    assert _hint([_listing("a.txt", "b.txt", "c.txt")], given={"listed"}) is None
    assert _hint([_listing("a.txt", "b.txt", "c.txt")], each_enabled=False) is None


def test_a_page_that_links_to_pages_of_one_kind_brings_it_too() -> None:
    shops = "".join(f"<li><a href='/shop/{n}'>Shop {n}</a></li>" for n in range(5))
    hint = _hint([_page(f"<nav><a href='/about'>About</a></nav><ul>{shops}</ul>")])
    assert hint is not None and hint.id == "listed" and "links to 5 pages" in hint.text and "linked_pages true" in hint.text
    assert _hint([_page("<a href='/about'>About</a><a href='/news'>News</a><a href='/contact'>Contact</a>")]) is None  # the menu of a site
    assert _hint([_page("<a href='/shop/1'>one</a><a href='/shop/1'>again</a><a href='/shop/2'>two</a>")]) is None
