from __future__ import annotations

import asyncio
from collections.abc import Callable
import hashlib
import logging
from pathlib import Path
import re
from typing import Any, BinaryIO
from xml.sax.saxutils import escape as xml_escape
from xml.etree import ElementTree
from zipfile import ZIP_DEFLATED, ZipFile

from agent_control.config import AppSettings
from agent_control.llm.providers import LLMProvider
from agent_control.policy import PolicyEngine
from agent_control.schemas import (
    Artifact,
    ArtifactType,
    Capability,
    RiskLevel,
    ToolCallRequest,
    ToolCallResult,
    ToolResultStatus,
    ToolVerification,
)
from agent_control.storage.repositories import ArtifactRepository
from agent_control.tools import ask_each, http_request
from agent_control.tools.contracts import DocumentManageInput, DocumentManageOutput
from agent_control.tools.office_text import office_text
from agent_control.tools.path_utils import names_in, workspace_dir_for_task
from agent_control.tools.spec import (
    UNDER_WAY,
    UNTRUSTED_EXTERNAL,
    Adapters,
    Definitions,
    RegistryDeps,
    ToolDefinition,
    capability_enabled,
    failed_result,
    same_output_schema,
)


logger = logging.getLogger(__name__)


class DocumentManageAdapter:
    def __init__(
        self,
        artifacts: ArtifactRepository,
        *,
        provider: LLMProvider | None = None,
        allowed_roots: list[str] | None = None,
        page_reader: Callable[[], Any] | None = None,
        should_continue: Callable[[str], bool] | None = None,
    ) -> None:
        self.artifacts = artifacts
        self.provider = provider
        self.page_reader = page_reader
        self.should_continue = should_continue or (lambda task_id: True)
        self.allowed_roots = [Path(root).expanduser().resolve() for root in (allowed_roots or [])]

    async def execute(self, request: ToolCallRequest) -> ToolCallResult:
        operation = str(request.input.get("operation") or "inspect_document")
        try:
            if operation == "inspect_document":
                output = self._inspect_document(request)
            elif operation == "extract_text":
                output = self._extract_text_output(request)
            elif operation == "summarize_pdf":
                output = self._summarize_pdf(request)
            elif operation == "compare_documents":
                output = self._compare_documents(request)
            elif operation == "ask_each":
                output = await self._ask_each(request)
            elif operation == "create_presentation":
                output = self._create_presentation(request)
            elif operation == "create_document":
                output = self._create_document(request)
            elif operation == "create_spreadsheet":
                output = self._create_spreadsheet(request)
            elif operation == "update_presentation":
                output = self._update_presentation(request)
            else:
                return failed_result(request, f"unsupported document operation: {operation}")
        except Exception as exc:
            return failed_result(request, f"document operation failed: {exc}")

        output["operation"] = operation
        output["terminal_output"] = [_terminal_output(operation, output)]
        return ToolCallResult(request_id=request.id, status=ToolResultStatus.SUCCEEDED, output=output)

    def _inspect_document(self, request: ToolCallRequest) -> dict[str, Any]:
        path = self._resolve_input_path(request)
        stat = path.stat()
        return {
            "path": str(path),
            "metadata": {
                "name": path.name,
                "suffix": path.suffix.lower(),
                "size_bytes": stat.st_size,
            },
            "summary": f"{path.name} is a {path.suffix.lower() or 'file'} document with {stat.st_size} byte(s).",
        }

    def _extract_text_output(self, request: ToolCallRequest) -> dict[str, Any]:
        path = self._resolve_input_path(request)
        text = _extract_text(path)
        return {
            "path": str(path),
            "text": text,
            "summary": _extraction_summary(path.name, text),
        }

    def _summarize_pdf(self, request: ToolCallRequest) -> dict[str, Any]:
        path = self._resolve_input_path(request)
        if path.suffix.lower() != ".pdf":
            raise ValueError(f"summarize_pdf requires a PDF file: {path}")
        text = _extract_text(path)
        summary = _simple_summary(text, fallback=f"{path.name} appears to be a PDF, but no extractable text was found.")
        artifact = self.artifacts.create(
            Artifact(
                task_id=request.task_id,
                type=ArtifactType.TEXT_LOG,
                uri=None,
                content_preview=summary,
                metadata={"source": "document.manage", "document_path": str(path), "operation": "summarize_pdf"},
            )
        )
        return {
            "path": str(path),
            "artifact_id": artifact.id,
            "artifact_ids": [artifact.id],
            "text": text[:4000],
            "summary": summary,
            "metadata": {"source_path": str(path), "text_chars": len(text)},
        }

    def _create_presentation(self, request: ToolCallRequest) -> dict[str, Any]:
        title = str(request.input.get("title") or request.input.get("objective") or "Presentation").strip()
        content = str(request.input.get("content") or request.input.get("instructions") or request.input.get("objective") or "").strip()
        output_path = self._output_path(request, request.input.get("output_name"), default_stem=_safe_stem(title), suffix=".pptx")
        slides = _slides_from_content(title, content)
        _write_minimal_pptx(output_path, slides)
        artifact = self.artifacts.create(
            Artifact(
                task_id=request.task_id,
                type=ArtifactType.DOCUMENT,
                uri=str(output_path),
                content_preview=f"PowerPoint presentation: {title}",
                metadata={"source": "document.manage", "operation": "create_presentation", "slide_count": len(slides)},
            )
        )
        return {
            "path": str(output_path),
            "artifact_id": artifact.id,
            "artifact_ids": [artifact.id],
            "slide_count": len(slides),
            "summary": f"Created PowerPoint presentation with {len(slides)} slide(s): {output_path}",
        }

    def _create_document(self, request: ToolCallRequest) -> dict[str, Any]:
        """A Word document from a title and lines of text, with no package to install: a .docx is a zip of a few XML files."""
        title = str(request.input.get("title") or request.input.get("objective") or "Document").strip()
        ending = Path(str(request.input.get("output_name") or title)).suffix.casefold()
        if ending in _OTHER_KINDS:  # "guests.csv" was made as guests.csv.docx, ten times in one task (live 12/22)
            raise ValueError(f"create_document makes a Word file (.docx), not a {ending} file. {_OTHER_KINDS[ending]}")
        lines = [str(line) for line in (request.input.get("lines") or [])]
        content = str(request.input.get("content") or request.input.get("instructions") or "\n".join(lines)).strip()
        if not content:
            # Found live on 11/15: the model passed the text as "lines", which was dropped, and a Word file with only its title was made and sent.
            raise ValueError("create_document needs the text of the document: 'content' (lines separated by newlines) or 'lines'. A document with only a title was not made.")
        output_path = self._output_path(request, request.input.get("output_name"), default_stem=_safe_stem(title), suffix=".docx")
        paragraphs = _document_paragraphs(title, content)
        _write_minimal_docx(output_path, paragraphs)
        artifact = self.artifacts.create(
            Artifact(
                task_id=request.task_id,
                type=ArtifactType.DOCUMENT,
                uri=str(output_path),
                content_preview=f"Word document: {title}",
                metadata={"source": "document.manage", "operation": "create_document", "paragraph_count": len(paragraphs)},
            )
        )
        return {
            "path": str(output_path),
            "artifact_id": artifact.id,
            "artifact_ids": [artifact.id],
            "paragraph_count": len(paragraphs),
            "summary": f"Created the Word document {output_path.name} ({len(paragraphs)} lines): {output_path}. Send it to the person with artifact.deliver if they asked for the file.{_placement_note(request)}",
        }

    def _create_spreadsheet(self, request: ToolCallRequest) -> dict[str, Any]:
        """A spreadsheet from rows, with a real SUM row when asked: the sums are worked out here, not by the model that wrote the rows."""
        title = str(request.input.get("title") or request.input.get("objective") or "Spreadsheet").strip()
        rows = [list(row) for row in (request.input.get("rows") or []) if row]
        if not rows:
            raise ValueError("create_spreadsheet requires rows")
        total_row = bool(request.input.get("total_row"))
        output_path = self._output_path(request, request.input.get("output_name"), default_stem=_safe_stem(title), suffix=".xlsx")
        totals = _write_xlsx_table(output_path, title[:31] or "Sheet1", rows, total_row=total_row)
        artifact = self.artifacts.create(
            Artifact(
                task_id=request.task_id,
                type=ArtifactType.DOCUMENT,
                uri=str(output_path),
                content_preview=f"Spreadsheet: {title} ({len(rows)} rows)",
                metadata={"source": "document.manage", "operation": "create_spreadsheet", "row_count": len(rows), "totals": totals},
            )
        )
        said = f" The total row says {', '.join(f'{name} {value:g}' for name, value in totals.items())}." if totals else ""
        return {
            "path": str(output_path),
            "artifact_id": artifact.id,
            "artifact_ids": [artifact.id],
            "row_count": len(rows),
            "totals": totals,
            "summary": f"Created the spreadsheet {output_path.name} with {len(rows)} rows.{said} Send it to the person with artifact.deliver if they asked for the file.{_placement_note(request)}",
        }

    def _compare_documents(self, request: ToolCallRequest) -> dict[str, Any]:
        inputs = DocumentManageInput.model_validate(request.input)
        criteria = [item.strip() for item in inputs.criteria]
        sources = [self._safe_path(value) for value in inputs.source_paths]
        if len(set(sources)) != len(sources):
            raise ValueError("Provide distinct source documents.")
        evidence = [_comparison_source(path) for path in sources]
        labels = [f"[{index}] {path.name}" for index, path in enumerate(sources, 1)]
        rows = [["Criterion", *labels]]
        report_lines = [
            "# Evidence comparison", "",
            "Literal keyword matches, not semantic analysis or a recommendation. Missing matches do not prove absence.", "",
            "## Sources", "",
        ]
        for label, path, source in zip(labels, sources, evidence, strict=True):
            report_lines.extend([f"- {label}: {path}", f"  SHA-256: {source['sha256']}"])
            if source["truncated"]:
                report_lines.append("  Partial extraction: limited to 40,000 characters or 100 PDF pages.")
        for criterion in criteria:
            excerpts = [_criterion_excerpt(source["text"], criterion) or "No matching passage found." for source in evidence]
            rows.append([criterion, *excerpts])
            report_lines.extend(["", f"## {criterion}", ""])
            for label, excerpt in zip(labels, excerpts, strict=True):
                report_lines.extend([f"### {label}", excerpt, ""])
        base = self._output_path(request, request.input.get("output_name"), default_stem="comparison", suffix=".xlsx")
        # Reserve both names exclusively. Dedupe both siblings, including a
        # report that exists without its workbook, and never follow a symlink.
        index = 0
        while True:
            workbook_path = base if index == 0 else base.with_name(f"{base.stem}_{index}.xlsx")
            report_path = workbook_path.with_suffix(".md")
            try:
                workbook_file = workbook_path.open("xb")
            except FileExistsError:
                index += 1
                continue
            try:
                report_file = report_path.open("x", encoding="utf-8")
            except FileExistsError:
                workbook_file.close()
                workbook_path.unlink()
                index += 1
                continue
            except Exception:
                workbook_file.close()
                workbook_path.unlink()
                raise
            break
        try:
            with workbook_file, report_file:
                _write_minimal_xlsx(workbook_file, "Comparison", rows)
                report_file.write("\n".join(report_lines))
        except Exception:
            workbook_path.unlink(missing_ok=True)
            report_path.unlink(missing_ok=True)
            raise
        workbook = self.artifacts.create(
            Artifact(
                task_id=request.task_id, type=ArtifactType.DOCUMENT, uri=str(workbook_path),
                content_preview=f"Comparison spreadsheet for {len(sources)} documents",
                metadata={"source": "document.manage", "operation": "compare_documents", "source_paths": [str(p) for p in sources]},
            )
        )
        report = self.artifacts.create(
            Artifact(
                task_id=request.task_id, type=ArtifactType.DOCUMENT, uri=str(report_path),
                content_preview=f"Evidence comparison report for {len(sources)} documents",
                metadata={"source": "document.manage", "operation": "compare_documents", "source_paths": [str(p) for p in sources]},
            )
        )
        return {
            "path": str(workbook_path), "workbook_path": str(workbook_path), "report_path": str(report_path),
            "artifact_id": workbook.id, "artifact_ids": [workbook.id, report.id],
            "source_count": len(sources), "criterion_count": len(criteria),
            "metadata": {
                "method": "literal_keyword_match",
                "sources": [{"path": str(path), "sha256": source["sha256"], "truncated": source["truncated"]} for path, source in zip(sources, evidence, strict=True)],
                "output_sha256": {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in (workbook_path, report_path)},
            },
            "summary": f"Created a keyword evidence spreadsheet and report for {len(sources)} documents and {len(criteria)} criteria. No ranking inferred.",
        }

    def _update_presentation(self, request: ToolCallRequest) -> dict[str, Any]:
        source = self._resolve_input_path(request)
        instructions = str(request.input.get("instructions") or request.input.get("content") or "Updated presentation").strip()
        title = str(request.input.get("title") or f"Updated {source.stem}").strip()
        output_path = self._output_path(request, request.input.get("output_name"), default_stem=f"{source.stem}_revision", suffix=".pptx")
        slides = _slides_from_content(title, instructions)
        _write_minimal_pptx(output_path, slides)
        artifact = self.artifacts.create(
            Artifact(
                task_id=request.task_id,
                type=ArtifactType.DOCUMENT,
                uri=str(output_path),
                content_preview=f"Revised PowerPoint presentation: {title}",
                metadata={
                    "source": "document.manage",
                    "operation": "update_presentation",
                    "source_path": str(source),
                    "slide_count": len(slides),
                },
            )
        )
        return {
            "path": str(output_path),
            "artifact_id": artifact.id,
            "artifact_ids": [artifact.id],
            "slide_count": len(slides),
            "summary": f"Created revised PowerPoint with {len(slides)} slide(s): {output_path}",
            "metadata": {"source_path": str(source)},
        }

    async def _ask_each(self, request: ToolCallRequest) -> dict[str, Any]:
        """The same question to every file of a folder, answered one file at a time, and the table code makes of the answers (tools/ask_each.py)."""
        if self.provider is None:
            raise ValueError("ask_each needs the language model, which is not set up")
        given = [str(item).strip() for item in (request.input.get("source_paths") or [request.input.get("path")]) if item]
        addresses = [item for item in given if _is_address(item)]
        if addresses and len(addresses) < len(given):
            raise ValueError("source_paths names files and web pages together: make one call for the files and one for the pages")
        visited: list[str] = []
        if addresses:
            sources = await self._pages(request, addresses, visited)
        else:
            places = [self._safe_path(item) for item in given]
            gone = [str(place) for place in places if not place.exists()]
            if gone:
                raise ValueError(f"not there: {', '.join(gone)}")
            sources = await asyncio.to_thread(ask_each.files_of, places)
            if not sources:
                raise ValueError(f"there are no files in {', '.join(given)}")
            if len(sources) > ask_each.MAX_FILES:
                raise ValueError(f"there are more than {ask_each.MAX_FILES} files, the most one call reads: do it one subfolder at a time")
        columns = list(dict.fromkeys(str(column).strip() for column in request.input["columns"] if str(column).strip()))
        question = str(request.input["question"]).strip()
        sort_by = str(request.input.get("sort_by") or "").strip()
        if sort_by and sort_by not in columns:
            raise ValueError(f"sort_by has to be one of the columns: {', '.join(columns)}")
        # The answers are kept by the question and the columns, not by the call: asked again after a stop, or with another place to save it, nothing is read twice.
        own = self._task_folder(request)
        mark = hashlib.sha256("\n".join([question, *columns]).encode("utf-8")).hexdigest()[:12]

        async def read(place: str) -> str:
            return http_request.html_text(await self._page(request, place, visited)) if addresses else await asyncio.to_thread(_extract_text, Path(place))

        def told(text: str) -> None:
            UNDER_WAY[request.task_id] = text

        try:
            result = await ask_each.collect(
                self.provider, sources, question, columns, read=read, kept=own / f"ask_each_{mark}.json", told=told, go_on=lambda: self.should_continue(request.task_id),
            )
        finally:
            UNDER_WAY.pop(request.task_id, None)
        if result.left:
            return {
                "goes_on": True, "source_count": len(sources), "visited_urls": list(dict.fromkeys(visited)),
                "summary": f"NOT FINISHED, and nothing is wrong: {len(sources) - result.left} of {len(sources)} are read and kept. "
                           "Make exactly the same call again now: it goes on with the rest and then gives the whole table.",
            }
        if len(result.unread) == len(sources):
            raise ValueError(f"nothing could be read: {'; '.join(f'{source.name} ({why})' for source, why in result.unread[:3])}")
        if sort_by:
            result.rows = ask_each.ordered(result.rows, columns.index(sort_by), descending=bool(request.input.get("descending")))
        with_files = own / f"rows_{mark}.csv"
        with_files.write_text(ask_each.as_csv(["page" if addresses else "file", *columns], [[source.place, *row] for source, row in result.rows]), encoding="utf-8")
        rows = [row for _source, row in result.rows]
        saved: Path | None = None
        wanted = request.input.get("output_name") or request.input.get("output_path")
        if wanted:
            as_workbook = Path(str(wanted)).suffix.lower() == ".xlsx"
            saved = self._output_path(request, wanted, default_stem="table", suffix=".xlsx" if as_workbook else ".csv")
            if as_workbook:
                _write_xlsx_table(saved, "Table", [columns, *rows], total_row=False)
            else:
                saved.write_text(ask_each.as_csv(columns, rows), encoding="utf-8")
        path = saved or with_files
        artifact = self.artifacts.create(
            Artifact(
                task_id=request.task_id,
                type=ArtifactType.DOCUMENT,
                uri=str(path),
                content_preview=f"Table: {', '.join(columns)} ({len(rows)} rows from {len(sources)} {'pages' if addresses else 'files'})",
                metadata={"source": "document.manage", "operation": "ask_each", "row_count": len(rows), "source_count": len(sources)},
            )
        )
        return {
            "path": str(path),
            "artifact_id": artifact.id,
            "artifact_ids": [artifact.id],
            "row_count": len(rows),
            "source_count": len(sources),
            "visited_urls": list(dict.fromkeys(visited)),
            "tables": [str(place) for place in (with_files, saved) if place is not None],
            "summary": ask_each.told(result, columns, sources=len(sources), saved=saved, with_files=with_files, sorted_by=sort_by, pages=bool(addresses)),
        }

    async def _pages(self, request: ToolCallRequest, addresses: list[str], visited: list[str]) -> list[ask_each.Source]:
        """The pages named, or with `linked_pages` every page of the site that they link to."""
        if not request.input.get("linked_pages"):
            return [ask_each.Source(address, address) for address in addresses]
        like = str(request.input.get("link_contains") or "")
        links = {link: None for address in addresses for link in http_request.html_links(await self._page(request, address, visited), address) if like in link}
        if not links:
            raise ValueError(f"{', '.join(addresses)} links to no page of its own site" + (f" with {like!r} in its address" if like else ""))
        if len(links) > ask_each.MAX_PAGES:
            shown = ", ".join(list(links)[:8])
            raise ValueError(f"{len(links)} linked pages are more than one call reads ({ask_each.MAX_PAGES}). Say with link_contains what the addresses of the right ones have in common: {shown} ...")
        return [ask_each.Source(link, link) for link in links]

    async def _page(self, request: ToolCallRequest, address: str, visited: list[str]) -> str:
        """The markup of one page, read with the web tool's own adapter, so with its host checks, its redirect checks and its size limit."""
        reader = self.page_reader() if self.page_reader is not None else None
        if reader is None:
            raise ValueError("web pages cannot be read here: http.request is off")
        result = await reader.execute(
            ToolCallRequest(task_id=request.task_id, tool_name="http.request", capability=Capability.NETWORK_HTTP, input={"method": "GET", "url": address, "parse_json": False})
        )
        if result.status != ToolResultStatus.SUCCEEDED or not result.output.get("ok"):
            raise ValueError(result.error_message or f"{address} answered {result.output.get('status_code')}")
        visited.append(str(result.output.get("url") or address))
        return str(result.output.get("text") or "")

    def _resolve_input_path(self, request: ToolCallRequest) -> Path:
        artifact_id, named = request.input.get("artifact_id"), str(request.input.get("path") or "")
        if _is_address(named):
            raise ValueError(f"this operation reads a file on this computer, not a web page. Read {named} with http.request, or give it to ask_each in source_paths")
        if artifact_id and not (named and self._safe_path(named).is_file()):  # the file that is there wins over an id that was made up beside it
            artifact = self.artifacts.get(str(artifact_id))
            if artifact is None or not artifact.uri:
                raise ValueError(f"artifact not found or has no file: {artifact_id}")
            return self._safe_path(artifact.uri)
        path = request.input.get("path")
        if not path:
            raise ValueError("path or artifact_id is required")
        resolved = self._safe_path(str(path))
        if resolved.is_dir():
            raise ValueError(f"{resolved} is a folder. ask_each reads every file in it (source_paths is the folder), filesystem.manage inspect_folder lists them")
        if not resolved.is_file():
            inside = any(root == resolved.parent or root in resolved.parent.parents for root in self.allowed_roots)
            raise ValueError(f"document file does not exist: {resolved}" + (names_in(resolved.parent, resolved.name) if inside else ""))
        return resolved

    def _output_path(self, request: ToolCallRequest, requested: Any, *, default_stem: str, suffix: str) -> Path:
        # A model writes the place it was asked for as "output_path" as often as "output_name"; the unknown field was dropped without a word, the file
        # went to the task's folder, and the answer said it was saved where the person asked (live 11/15: "saved it to word", a folder that stayed empty).
        requested = requested or request.input.get("output_path")
        if requested:
            path = self._safe_path(str(requested))
            if path.suffix.lower() != suffix:
                path = path.with_suffix(suffix)
            path.parent.mkdir(parents=True, exist_ok=True)
            if any(item.uri == str(path) and item.metadata.get("source") in _WRITERS for item in self.artifacts.list_for_task(request.task_id)):
                return path  # this task made it: made again, it replaces the first try instead of lying beside it as "_2"
            return _dedupe(path)
        return _dedupe(self._task_folder(request) / f"{default_stem}{suffix}")

    def _task_folder(self, request: ToolCallRequest) -> Path:
        folder = workspace_dir_for_task(self.allowed_roots[0], request.task_id)
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def _safe_path(self, value: str) -> Path:
        path = Path(value).expanduser().resolve()
        if self.allowed_roots and not any(root == path or root in path.parents for root in self.allowed_roots):
            raise ValueError(f"path is outside configured document roots: {path}")
        return path


#: Tools whose files are the task's own to write again. A file that was only sent (artifact.deliver) or received is the person's.
_WRITERS = frozenset({"document.manage", "code.interpreter"})
_TABLE = "Write a table with create_spreadsheet (rows, the first with the names of the columns), or let ask_each read the files and write it."
_TEXT = "Write a text file with filesystem.manage write_text_file."
_OTHER_KINDS = {**dict.fromkeys((".csv", ".xlsx", ".tsv"), _TABLE), **dict.fromkeys((".txt", ".md", ".json", ".html", ".py"), _TEXT)}


def _is_address(item: str) -> bool:
    return item.lower().startswith(("http://", "https://"))


def _placement_note(request: ToolCallRequest) -> str:
    """Said to the model when it did not choose where the file goes: the file is in the task's own folder, and moving it later is the slow way.

    Live 11/15, "save it in <folder>": the file was made in the task folder, then the model needed four failed copies and three code runs (2.5 minutes)
    to get it where it was asked to be. One more call with output_name does it at once.
    """
    if request.input.get("output_name") or request.input.get("output_path"):
        return ""
    return " It is in the task's own folder. If the person named a folder for it, make it again with output_name set to the full path of the file in that folder; do not copy it."


def _extract_text(path: Path) -> str:
    office = office_text(path)
    if office is not None:
        return office
    if path.suffix.lower() == ".pdf":
        try:
            from pypdf import PdfReader

            reader = PdfReader(str(path))
            return "\n\n".join((page.extract_text() or "").strip() for page in reader.pages).strip()
        except Exception:
            # The fallback decodes a binary PDF as if it were text, which
            # produces near-garbage for a real PDF - this is a real quality
            # degradation on the "summarize this PDF" path, not routine noise.
            logger.warning("pypdf extraction failed for %s; falling back to raw bytes decode", path, exc_info=True)
            return path.read_bytes().decode("utf-8", errors="ignore")
    return path.read_text(encoding="utf-8", errors="ignore")


PREVIEW_CHARS = 3000


def _extraction_summary(name: str, text: str) -> str:
    """What the model and the Auditor are shown of an extraction: the text itself, not only how long it is.

    "Extracted 623 characters" alone left the model asking again and the Auditor unable to check any answer.
    """
    head = f"Extracted {len(text)} character(s) from {name}."
    if not text.strip():
        return head
    preview = text[:PREVIEW_CHARS]
    more = len(text) - len(preview)
    tail = f"\n[... {more} more character(s); the full text is in this result's text field]" if more > 0 else ""
    return f"{head} Text:\n{preview}{tail}"


def _simple_summary(text: str, *, fallback: str) -> str:
    cleaned = re.sub(r"\s+", " ", text).strip()
    if not cleaned:
        return fallback
    sentences = re.split(r"(?<=[.!?])\s+", cleaned)
    selected = " ".join(sentences[:4]).strip()
    return selected[:1200] if selected else cleaned[:1200]


def _criterion_excerpt(text: str, criterion: str) -> str:
    """Return a bounded literal passage rather than an invented comparison score."""
    words = set(re.findall(r"\w+", criterion.casefold())) - {"the", "and", "for", "with", "of", "a", "an", "to", "in"}
    for line_number, line in enumerate(text.splitlines(), 1):
        for sentence in re.split(r"(?<=[.!?])\s+", line):
            if words.intersection(re.findall(r"\w+", sentence.casefold())):
                return f"Line {line_number}: {sentence.strip()[:700]}"
    return ""


def _comparison_source(path: Path) -> dict[str, Any]:
    if path.suffix.lower() not in {".pdf", ".txt", ".md", ".csv", ".tsv", ".json"}:
        raise ValueError(f"Unsupported comparison source: {path.name}. Use PDF, text, Markdown, CSV, TSV, or JSON.")
    if path.stat().st_size > 10 * 1024 * 1024:
        raise ValueError(f"Comparison source exceeds 10 MB: {path.name}")
    data = path.read_bytes()
    truncated = False
    if path.suffix.lower() == ".pdf":
        from io import BytesIO
        from pypdf import PdfReader

        reader = PdfReader(BytesIO(data))  # Fail visibly on corrupt/encrypted input.
        pages: list[str] = []
        for index, page in enumerate(reader.pages):
            if index >= 100 or sum(map(len, pages)) >= 40_000:
                truncated = True
                break
            pages.append(f"[Page {index + 1}]\n{page.extract_text() or ''}")
        text = "\n".join(pages)
        if not re.sub(r"\[Page \d+\]", "", text).strip():
            raise ValueError(f"No extractable text in {path.name}; OCR is required for scanned PDFs.")
    else:
        text = data.decode("utf-8-sig")
        if not text.strip():
            raise ValueError(f"Empty comparison source: {path.name}")
    return {"text": text[:40_000], "sha256": hashlib.sha256(data).hexdigest(), "truncated": truncated or len(text) > 40_000}


def _write_minimal_xlsx(path: Path | BinaryIO, sheet_name: str, rows: list[list[str]]) -> None:
    """Write a dependency-free, openable workbook with inline string cells."""
    sheet_rows: list[str] = []
    for row_index, row in enumerate(rows, 1):
        cells = []
        for column_index, value in enumerate(row, 1):
            column = _xlsx_column_name(column_index)
            clean = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", "", str(value))
            cells.append(f'<c r="{column}{row_index}" t="inlineStr"><is><t xml:space="preserve">{xml_escape(clean)}</t></is></c>')
        sheet_rows.append(f'<row r="{row_index}">{"".join(cells)}</row>')
    with ZipFile(path, "w", ZIP_DEFLATED) as xlsx:
        xlsx.writestr("[Content_Types].xml", """<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>""")
        xlsx.writestr("_rels/.rels", """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>""")
        xlsx.writestr("xl/workbook.xml", f"""<?xml version="1.0" encoding="UTF-8"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="{xml_escape(sheet_name)}" sheetId="1" r:id="rId1"/></sheets></workbook>""")
        xlsx.writestr("xl/_rels/workbook.xml.rels", """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>""")
        xlsx.writestr("xl/worksheets/sheet1.xml", f"""<?xml version="1.0" encoding="UTF-8"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews><cols><col min="1" max="1" width="28" customWidth="1"/><col min="2" max="{len(rows[0])}" width="65" customWidth="1"/></cols><sheetData>{"".join(sheet_rows)}</sheetData><autoFilter ref="A1:{_xlsx_column_name(len(rows[0]))}{len(rows)}"/></worksheet>""")


def _xlsx_column_name(index: int) -> str:
    name = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        name = chr(65 + remainder) + name
    return name


_BULLET = re.compile(r"^\s*(?:[-*\u2022]|\[[ xX]?\]|\u2610)\s+")
_NUMBER = re.compile(r"^-?\d+(?:[.,]\d+)?$")
#: Characters Excel does not allow in a sheet name.
_SHEET_NAME_BAD = re.compile(r"[\[\]:*?/\\]")


def _document_paragraphs(title: str, content: str) -> list[tuple[str, str]]:
    """(style, text) for a Word document: the title, then each line, a "# " line as a heading and a "- " or "[ ] " line as a bullet."""
    paragraphs = [("title", title)]
    for line in content.splitlines():
        text = line.strip()
        if not text:
            continue
        if text.startswith("#"):
            paragraphs.append(("heading", text.lstrip("# ").strip()))
        elif _BULLET.match(text):
            paragraphs.append(("bullet", "\u2022 " + _BULLET.sub("", text, count=1).strip()))
        else:
            paragraphs.append(("body", text))
    return paragraphs


def _write_minimal_docx(path: Path, paragraphs: list[tuple[str, str]]) -> None:
    """A dependency-free, openable Word file: a title, headings (bold) and lines."""
    runs = {"title": ('<w:b/><w:sz w:val="40"/>'), "heading": ('<w:b/><w:sz w:val="28"/>'), "bullet": "", "body": ""}
    body = []
    for style, text in paragraphs:
        clean = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", "", text)
        indent = '<w:pPr><w:ind w:left="360"/></w:pPr>' if style == "bullet" else ""
        body.append(f'<w:p>{indent}<w:r><w:rPr>{runs[style]}</w:rPr><w:t xml:space="preserve">{xml_escape(clean)}</w:t></w:r></w:p>')
    with ZipFile(path, "w", ZIP_DEFLATED) as docx:
        docx.writestr("[Content_Types].xml", """<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>""")
        docx.writestr("_rels/.rels", """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>""")
        docx.writestr("word/document.xml", f"""<?xml version="1.0" encoding="UTF-8"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>{"".join(body)}<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1134" w:right="1134" w:bottom="1134" w:left="1134" w:header="708" w:footer="708" w:gutter="0"/></w:sectPr></w:body></w:document>""")


def _as_number(value: Any) -> float | None:
    """A cell that is a number: 566, 12.5, "120.50", "1,5" (a decimal comma only when there is no other comma), not "2026-03-15" or "EUR 12"."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if _NUMBER.match(text):
        return float(text.replace(",", "."))
    return None


def _write_xlsx_table(path: Path, sheet_name: str, rows: list[list[Any]], *, total_row: bool) -> dict[str, float]:
    """A dependency-free workbook with number cells as numbers and, when asked, a "Total" row of real SUM formulas (with their values stored so any viewer shows them).

    Returns the totals by column header. The first row is the header; a column is summed when every cell under the header is a number or empty and at least one is a number.
    """
    width = max(len(row) for row in rows)
    rows = [[*row, *([None] * (width - len(row)))] for row in rows]
    header, data = rows[0], rows[1:]
    totals: dict[str, float] = {}
    sums: dict[int, float] = {}
    if total_row and data:
        for column in range(width):
            cells = [_as_number(row[column]) if row[column] not in (None, "") else 0.0 for row in data]
            if all(cell is not None for cell in cells) and any(row[column] not in (None, "") for row in data):
                sums[column] = float(sum(cell for cell in cells if cell is not None))
                totals[str(header[column] or _xlsx_column_name(column + 1))] = sums[column]
    sheet_rows = []
    for row_index, row in enumerate(rows, 1):
        cells = []
        for column_index, value in enumerate(row, 1):
            name = f"{_xlsx_column_name(column_index)}{row_index}"
            number = _as_number(value) if row_index > 1 else None
            if value is None or value == "":
                continue
            if number is not None:
                cells.append(f'<c r="{name}"><v>{number:g}</v></c>' if abs(number) < 1e15 else f'<c r="{name}"><v>{number!r}</v></c>')
            else:
                clean = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]", "", str(value))
                cells.append(f'<c r="{name}" t="inlineStr"><is><t xml:space="preserve">{xml_escape(clean)}</t></is></c>')
        sheet_rows.append(f'<row r="{row_index}">{"".join(cells)}</row>')
    if sums:
        last = len(rows)
        cells = [f'<c r="A{last + 1}" t="inlineStr"><is><t>Total</t></is></c>']
        for column, value in sums.items():
            letter = _xlsx_column_name(column + 1)
            if column == 0:
                continue
            cells.append(f'<c r="{letter}{last + 1}"><f>SUM({letter}2:{letter}{last})</f><v>{value:g}</v></c>')
        sheet_rows.append(f'<row r="{last + 1}">{"".join(cells)}</row>')
    with ZipFile(path, "w", ZIP_DEFLATED) as xlsx:
        xlsx.writestr("[Content_Types].xml", """<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>""")
        xlsx.writestr("_rels/.rels", """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>""")
        xlsx.writestr("xl/workbook.xml", f"""<?xml version="1.0" encoding="UTF-8"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="{xml_escape(_SHEET_NAME_BAD.sub("-", sheet_name))}" sheetId="1" r:id="rId1"/></sheets></workbook>""")
        xlsx.writestr("xl/_rels/workbook.xml.rels", """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>""")
        xlsx.writestr("xl/worksheets/sheet1.xml", f"""<?xml version="1.0" encoding="UTF-8"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews><cols><col min="1" max="{width}" width="22" customWidth="1"/></cols><sheetData>{"".join(sheet_rows)}</sheetData></worksheet>""")
    return totals


def _slides_from_content(title: str, content: str) -> list[tuple[str, list[str]]]:
    bullets = [line.strip(" -*\t") for line in content.splitlines() if line.strip()]
    if not bullets and content:
        bullets = [item.strip() for item in re.split(r"(?<=[.!?])\s+", content) if item.strip()]
    bullets = bullets[:12] or ["Draft content"]
    slides = [(title, bullets[:4])]
    for index in range(4, len(bullets), 5):
        slides.append((f"{title} - Part {len(slides) + 1}", bullets[index : index + 5]))
    return slides


def _write_minimal_pptx(path: Path, slides: list[tuple[str, list[str]]]) -> None:
    rels = "\n".join(
        f'<Relationship Id="rId{index + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide{index + 1}.xml"/>'
        for index in range(len(slides))
    )
    overrides = "\n".join(
        f'<Override PartName="/ppt/slides/slide{index + 1}.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.slide+xml"/>'
        for index in range(len(slides))
    )
    with ZipFile(path, "w", ZIP_DEFLATED) as pptx:
        pptx.writestr("[Content_Types].xml", _content_types_xml(overrides))
        pptx.writestr("_rels/.rels", _root_rels_xml())
        pptx.writestr("ppt/presentation.xml", _presentation_xml(len(slides)))
        pptx.writestr("ppt/_rels/presentation.xml.rels", _presentation_rels_xml(rels))
        for index, (title, bullets) in enumerate(slides, 1):
            pptx.writestr(f"ppt/slides/slide{index}.xml", _slide_xml(title, bullets))


def _content_types_xml(overrides: str) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/>
{overrides}
</Types>"""


def _root_rels_xml() -> str:
    return """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="ppt/presentation.xml"/>
</Relationships>"""


def _presentation_xml(count: int) -> str:
    slide_ids = "\n".join(f'<p:sldId id="{255 + index}" r:id="rId{index}"/>' for index in range(1, count + 1))
    return f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
<p:sldIdLst>{slide_ids}</p:sldIdLst>
</p:presentation>"""


def _presentation_rels_xml(rels: str) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
{rels}
</Relationships>"""


def _slide_xml(title: str, bullets: list[str]) -> str:
    body = "".join(f"<a:p><a:r><a:t>{_xml_escape(item)}</a:t></a:r></a:p>" for item in bullets)
    return f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">
<p:cSld><p:spTree>
<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr/>
<p:sp><p:nvSpPr><p:cNvPr id="2" name="Title"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr><p:txBody><a:bodyPr/><a:lstStyle/><a:p><a:r><a:t>{_xml_escape(title)}</a:t></a:r></a:p></p:txBody></p:sp>
<p:sp><p:nvSpPr><p:cNvPr id="3" name="Content"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr><p:txBody><a:bodyPr/><a:lstStyle/>{body}</p:txBody></p:sp>
</p:spTree></p:cSld>
</p:sld>"""


def _xml_escape(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _safe_stem(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", value).strip("._")[:80] or "presentation"


def _dedupe(path: Path) -> Path:
    candidate = path
    index = 2
    while candidate.exists():
        candidate = path.with_name(f"{path.stem}_{index}{path.suffix}")
        index += 1
    return candidate


def _terminal_output(operation: str, output: dict[str, Any]) -> dict[str, Any]:
    return {
        "content": output.get("summary") or f"document.manage {operation} completed.",
        "is_final": True,
        "exit_code": 0,
    }




def _verify_document_manage(request: ToolCallRequest, result: ToolCallResult) -> ToolVerification | None:
    """Re-reads a SUCCEEDED create_presentation/update_presentation's own
    output .pptx to confirm it exists and its slide count actually matches
    the adapter's claim (docs/ROADMAP.md "Finish the Proof") - a .pptx is a
    zip, and _write_minimal_pptx writes exactly one ppt/slides/slideN.xml
    per slide, so counting those entries re-derives the claim from the
    file's own bytes rather than trusting `slide_count` back.

    None for the read-only operations (inspect_document/extract_text/
    summarize_pdf): `path` there names the *source* the call read, not
    something it created - nothing to re-check.
    """
    operation = str(result.output.get("operation") or "")
    if operation == "compare_documents":
        paths = [result.output.get("workbook_path"), result.output.get("report_path")]
        missing: list[str] = []
        hashes = result.output.get("metadata", {}).get("output_sha256", {})
        for index, path in enumerate(paths):
            if not isinstance(path, str) or not Path(path).is_file():
                missing.append(f"comparison output not found: {path}")
                continue
            try:
                if hashes.get(path) != hashlib.sha256(Path(path).read_bytes()).hexdigest():
                    missing.append(f"comparison output changed: {path}")
                    continue
                if index == 0:
                    with ZipFile(path) as workbook:
                        sheet = ElementTree.fromstring(workbook.read("xl/worksheets/sheet1.xml"))
                    ns = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
                    rows = sheet.findall("x:sheetData/x:row", ns)
                    if len(rows) != len(request.input.get("criteria", [])) + 1 or any(
                        len(row.findall("x:c", ns)) != len(request.input.get("source_paths", [])) + 1 for row in rows
                    ):
                        missing.append("comparison workbook dimensions do not match the request")
            except Exception:
                missing.append(f"could not verify comparison output: {path}")
        return ToolVerification(checked=2, verified=2 - len(missing), missing=missing)
    if operation == "ask_each" and result.output.get("goes_on"):
        return None  # no table yet: the same call again makes it
    if operation == "ask_each":
        path = str(result.output.get("path") or "")
        if not Path(path).is_file():
            return ToolVerification(checked=1, verified=0, missing=[f"table not found: {path}"])
        # Each row is a line of its own in the file; a workbook is read back the way extract_text reads it.
        lines = [line for line in _extract_text(Path(path)).splitlines() if line.strip()]
        if len(lines) < int(result.output.get("row_count") or 0) + 1:
            return ToolVerification(checked=1, verified=0, missing=[f"the table has fewer rows than were found: {path}"])
        return ToolVerification(checked=1, verified=1, missing=[])
    if operation in {"create_document", "create_spreadsheet"}:
        path = result.output.get("path")
        if not isinstance(path, str) or not Path(path).is_file():
            return ToolVerification(checked=1, verified=0, missing=[f"{operation.removeprefix('create_')} not found: {path}"])
        try:
            text = office_text(Path(path)) or ""
        except Exception:
            return ToolVerification(checked=1, verified=0, missing=[f"could not read as a valid Office file: {path}"])
        if operation == "create_document":
            title = str(request.input.get("title") or "").strip()
            if title and title not in text:
                return ToolVerification(checked=1, verified=0, missing=[f"the document does not contain its title: {path}"])
        elif len([line for line in text.splitlines() if line.strip()]) < int(result.output.get("row_count") or 1):
            return ToolVerification(checked=1, verified=0, missing=[f"the spreadsheet has fewer rows than were asked for: {path}"])
        return ToolVerification(checked=1, verified=1, missing=[])
    if operation not in {"create_presentation", "update_presentation"}:
        return None
    path = result.output.get("path")
    if not isinstance(path, str) or not path:
        return None
    file_path = Path(path)
    if not file_path.exists():
        return ToolVerification(checked=1, verified=0, missing=[f"presentation not found: {path}"])
    try:
        with ZipFile(file_path) as pptx:
            actual_slides = sum(
                1 for name in pptx.namelist() if name.startswith("ppt/slides/slide") and name.endswith(".xml")
            )
    except Exception:
        return ToolVerification(checked=1, verified=0, missing=[f"could not read as a valid .pptx: {path}"])
    claimed_slides = result.output.get("slide_count")
    if isinstance(claimed_slides, int) and actual_slides != claimed_slides:
        return ToolVerification(
            checked=1, verified=0,
            missing=[f"slide count mismatch in {path}: claimed {claimed_slides}, found {actual_slides}"],
        )
    return ToolVerification(checked=1, verified=1, missing=[])


def register(deps: RegistryDeps, definitions: Definitions, adapters: Adapters) -> None:
    settings = deps.settings
    enabled = (
        capability_enabled(settings, Capability.FILESYSTEM_READ)
        or capability_enabled(settings, Capability.FILESYSTEM_WRITE)
    )
    definitions.append(
        ToolDefinition(
            name="document.manage",
            group="documents",
            provides=('table', 'pdf', 'word', 'docx', 'powerpoint', 'pptx', 'slide', 'deck', 'spreadsheet', 'excel', 'xlsx', 'summarize', 'document', 'report', 'presentation',),
            capability=Capability.FILESYSTEM_WRITE,
            # Reading a document is looking, not changing: available in the
            # Read-only access mode. Creating or revising a presentation is not.
            operation_capabilities={
                "inspect_document": Capability.FILESYSTEM_READ,
                "extract_text": Capability.FILESYSTEM_READ,
                "summarize_pdf": Capability.FILESYSTEM_READ,
            },
            enabled=enabled,
            description=(
                "ask_each: when something is needed from every one of many files (receipts, letters, notes) or web pages (each member, shop or product has a page), put one question to "
                "each and get one table (source_paths: the folder, or the web page with the list and linked_pages true; question: what goes into each column for one of them, what to "
                "write when the answer is no, and every rule the person gave; columns; sort_by; output_name: the full path of the .csv or .xlsx). It reads all of them by itself, so do not read them one after another first. "
                "Also: inspect documents, compare evidence in documents, summarize PDFs, create a Word document (create_document: title and lines of text) or a "
                "spreadsheet (create_spreadsheet: rows, the first the header, total_row for a Total row that is summed for you), and create or revise PowerPoint files, as task artifacts"
            ),
            operations=("inspect_document", "extract_text", "summarize_pdf", "compare_documents", "create_presentation", "update_presentation", "create_document", "create_spreadsheet", "ask_each"),
            input_schema=DocumentManageInput,
            output_schema=DocumentManageOutput,
            operation_output_schemas=same_output_schema(
                ("inspect_document", "extract_text", "summarize_pdf", "compare_documents", "create_presentation", "update_presentation", "create_document", "create_spreadsheet", "ask_each"),
                DocumentManageOutput,
            ),
            default_operation="inspect_document",
            # A document's content is not authored by this machine or
            # necessarily by the user who pointed at it - e.g. a downloaded
            # PDF (docs/THREAT_MODEL.md). create_presentation/
            # update_presentation are writes, not inbound content.
            operation_content_trust={
                "inspect_document": UNTRUSTED_EXTERNAL,
                "extract_text": UNTRUSTED_EXTERNAL,
                "summarize_pdf": UNTRUSTED_EXTERNAL,
                "compare_documents": UNTRUSTED_EXTERNAL,
                "ask_each": UNTRUSTED_EXTERNAL,
            },
            operation_egress=("ask_each",),
            operation_risks={
                "inspect_document": RiskLevel.LOW,
                "extract_text": RiskLevel.LOW,
                "summarize_pdf": RiskLevel.LOW,
                "compare_documents": RiskLevel.HIGH,
                "create_presentation": RiskLevel.HIGH,
                "update_presentation": RiskLevel.HIGH,
                "create_document": RiskLevel.HIGH,
                "create_spreadsheet": RiskLevel.HIGH,
                "ask_each": RiskLevel.HIGH,
            },
            verify=_verify_document_manage,
            examples=(
                {"operation": "ask_each", "source_paths": ["{{folder}}"], "question": "What was paid, on which day, for what? The amount is the total with tax.",
                 "columns": ["date", "what", "amount"], "sort_by": "date", "output_name": "{{folder}}/paid.csv"},
                {"operation": "ask_each", "source_paths": ["https://example.org/courses"], "linked_pages": True, "question": "Name of the course, day it starts, price of one place (0 if it is free).",
                 "columns": ["course", "start", "price"], "sort_by": "price"},
                {"operation": "summarize_pdf", "path": "{{last_entry_path}}"},
                {"operation": "compare_documents", "source_paths": ["{{first_path}}", "{{second_path}}"], "criteria": ["cost", "timeline"]},
                {"operation": "create_presentation",
                 "title": "Weekly Update",
                 "content": "Status: green. Blockers: none."},
                {"operation": "create_document", "title": "Packing list", "content": "# Clothes\n- Rain jacket\n- Two pairs of socks"},
                {"operation": "create_spreadsheet", "title": "Invoices", "rows": [["Vendor", "Amount"], ["Plumbing", 120.5], ["Office supplies", 89.9]], "total_row": True},
            ),
        )
    )
    if deps.artifact_repository is not None:
        adapters["document.manage"] = DocumentManageAdapter(
            deps.artifact_repository,  # type: ignore[arg-type]
            provider=deps.provider,
            allowed_roots=_document_roots(settings),
            page_reader=lambda: _page_reader(settings, definitions, adapters),
            should_continue=deps.should_continue,
        )


class _PageReader:
    """The web tool's adapter behind the web tool's rules: ask_each reads a page exactly where http.request could read it without asking. This call is not that question."""

    def __init__(self, settings: AppSettings, definition: ToolDefinition, adapter: Any) -> None:
        self.policy, self.definition, self.adapter = PolicyEngine(settings), definition, adapter

    async def execute(self, request: ToolCallRequest) -> ToolCallResult:
        given = self.definition.validate_input(request.input)
        decision = self.policy.evaluate(request.model_copy(update={
            "input": given, "scope_target": given.get("scope_target") or given["url"], "capability": self.definition.capability_for(given),
            "risk_level": self.definition.required_risk(given), "requires_approval": self.definition.requires_approval(given),
        }))
        if decision.needs_approval:
            return failed_result(request, f"reading {given['url']} needs a yes first: read it with http.request, which asks for it")
        if not decision.allowed:
            return failed_result(request, f"your settings do not allow reading {given['url']} ({decision.reason})")
        return await self.adapter.execute(request)


def _page_reader(settings: AppSettings, definitions: Definitions, adapters: Adapters) -> _PageReader | None:
    adapter, definition = adapters.get("http.request"), next((item for item in definitions if item.name == "http.request" and item.enabled), None)
    return _PageReader(settings, definition, adapter) if adapter is not None and definition is not None else None


def _document_roots(settings: AppSettings) -> list[str]:
    return [
        settings.adapters.workspace.root_dir,  # first: a document that goes nowhere else is written in the task's folder there
        settings.storage.artifact_dir,
        *settings.adapters.computer_use.allowed_roots,
        settings.channels.telegram.inbox_dir,  # photos and files the user sent to the bot
    ]
