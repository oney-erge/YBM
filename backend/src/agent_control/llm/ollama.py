"""Ollama on this computer: where it answers, which models it has, and how a new one gets there.

The first-run wizard used to offer five local models and say that picking one "installs LocalDeploy if it is missing, downloads the model, and
runs it". Picking one wrote a profile and nothing else, so on a computer without a model server the person was told "selected" and then had an
assistant that could not answer. Here the choice does what it says: the model is downloaded through Ollama, with its progress shown, and becomes
the default only when Ollama has it.

A download belongs to the console's own process, which is one process, so one lock is enough. It is not kept across a restart: Ollama keeps the
part it has, and asking for the same model again continues from there.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

import httpx

from agent_control.llm.hardware import Hardware, in_container

HERE = "http://127.0.0.1:11434"
#: From inside a container, the computer's own Ollama, then the service docker-compose.yml offers.
FROM_A_CONTAINER = ("http://host.docker.internal:11434", "http://ollama:11434")
#: How long a download may be silent before it is given up. Ollama checks a whole file without a word, which takes minutes on a slow disk.
SILENCE_SECONDS = 600.0
#: How long `ollama serve` may take to answer after it is started.
START_WAIT_SECONDS = 25.0


@dataclass(frozen=True)
class LocalModel:
    tag: str
    label: str
    download_gb: float
    #: Graphics memory for the weights and 16,000 tokens of context, on the generous side.
    needs_gb: float
    about: str


#: What a computer with no model is offered, best first. Sizes are the ones on ollama.com/library/qwen3.5/tags.
OFFERED: tuple[LocalModel, ...] = (
    LocalModel("qwen3.5:9b", "Qwen3.5 9B", 6.6, 7.0, "The model YBM is measured with."),
    LocalModel("qwen3.5:4b", "Qwen3.5 4B", 3.4, 4.0, "For a smaller graphics card. YBM has not been measured with it."),
)

# Preferred when several are installed, best first, matched as a prefix ("qwen3-vl:8b-instruct" matches "qwen3-vl"), so a specific quantisation
# still counts. Models that see come first, because the desktop tools pass screenshots.
PREFERRED = ("qwen3.5:9b", "qwen3.5", "qwen3-vl", "qwen3vl", "qwen3", "qwen2.5", "gemma3", "llama3.1", "mistral")


@dataclass(frozen=True)
class Found:
    """What a look at Ollama saw. `address` is None when nothing answered, which is not the same as a server with no models."""

    address: str | None = None
    models: tuple[str, ...] = ()


def look(timeout: float = 2.0) -> Found:
    for address in FROM_A_CONTAINER if in_container() else (HERE,):
        try:
            reply = httpx.get(f"{address}/api/tags", timeout=timeout)
            if reply.status_code != 200:
                continue
            listed = reply.json().get("models") or []
        except (httpx.HTTPError, ValueError, AttributeError):
            continue
        return Found(address, tuple(str(model["name"]) for model in listed if isinstance(model, dict) and model.get("name")))
    return Found()


async def start() -> bool:
    """Start `ollama serve` detached, when it is installed and not running, and wait until it answers. True if it came up."""
    executable = shutil.which("ollama") or str(Path.home() / "AppData" / "Local" / "Programs" / "Ollama" / "ollama.exe")
    if not Path(executable).exists():
        return False
    flags = (subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS) if sys.platform == "win32" else 0  # type: ignore[attr-defined]
    try:
        subprocess.Popen([executable, "serve"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)  # noqa: S603
    except OSError:
        return False
    deadline = time.monotonic() + START_WAIT_SECONDS
    while time.monotonic() < deadline:
        if (await asyncio.to_thread(look)).address:
            return True
        await asyncio.sleep(1)
    return False


def recommended(models: list[str] | tuple[str, ...]) -> str | None:
    """The installed model to preselect, or None when it should not guess. A single one is the answer whatever it is."""
    if len(models) == 1:
        return models[0]
    return next((model for wanted in PREFERRED for model in models if model.casefold().startswith(wanted)), None)


def profile(model: str, address: str = HERE) -> dict[str, Any]:
    """The `llm.profiles` entry that uses this model."""
    return {
        "provider": "openai_compatible", "model": model, "base_url": f"{address}/v1", "api_key_env": None,
        "timeout_seconds": 300, "max_tokens": 4096, "temperature": 0.2,
    }


def offers(hardware: Hardware, installed: tuple[str, ...]) -> list[dict[str, Any]]:
    """The models to offer, each with whether it fits. One is recommended: the best that fits, else the smallest, else (nothing known) the best."""
    fits = [_fit(model, hardware) for model in OFFERED]
    if any(fit["status"] == "fits" for fit in fits):
        pick = next(index for index, fit in enumerate(fits) if fit["status"] == "fits")
    else:
        pick = len(OFFERED) - 1 if hardware.detected else 0
    return [
        {**asdict(model), "installed": model.tag in installed, "recommended": index == pick, "fit": fits[index]} for index, model in enumerate(OFFERED)
    ]


def _fit(model: LocalModel, hardware: Hardware) -> dict[str, Any]:
    """Whether the graphics card holds the model, and the sentence that says so. Ollama runs the rest on the processor, so "slow", never "cannot"."""
    if not hardware.detected:
        return {"status": "unknown", "reason": None}
    if hardware.vram_gb is None:
        return {"status": "slow", "reason": "No graphics card found that can run it, so the processor does the work, and that is slow."}
    if hardware.vram_gb + 0.001 >= model.needs_gb:
        return {"status": "fits", "reason": f"Needs about {model.needs_gb:g} GB of graphics memory; you have {hardware.vram_gb:g} GB."}
    return {
        "status": "slow",
        "reason": f"Needs about {model.needs_gb:g} GB of graphics memory; you have {hardware.vram_gb:g} GB, so part of it runs on the processor, "
        "and that is slow.",
    }


# --- a download --------------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Download:
    id: str
    model: str
    #: running, stopping, stopped, failed or done. Only the thread that downloads writes stopped, failed and done.
    state: str = "running"
    completed: int = 0
    total: int = 0
    #: What Ollama says it is doing ("pulling manifest", "verifying sha256 digest").
    step: str = ""
    error: str | None = None
    #: What became of the choice once the model was there; filled in with `done`.
    note: str | None = None

    @property
    def active(self) -> bool:
        return self.state in ("running", "stopping")


class Busy(RuntimeError):
    """Another model is being downloaded."""


def pull(address: str, model: str) -> Iterator[dict[str, Any]]:
    """Ollama's own account of a download, line by line. Closing the iterator ends the request, and with it the download."""
    timeout = httpx.Timeout(10.0, read=SILENCE_SECONDS)
    with httpx.stream("POST", f"{address}/api/pull", json={"model": model}, timeout=timeout) as reply:
        if reply.status_code != 200:
            reply.read()
            raise RuntimeError(f"Ollama answered HTTP {reply.status_code}: {reply.text.strip()[:200]}")
        for line in reply.iter_lines():
            if line.strip():
                yield json.loads(line)


class Downloads:
    """The one download the console can run, and the only writer of its state."""

    def __init__(self, source: Callable[[str, str], Iterator[dict[str, Any]]] = pull) -> None:
        self._source = source
        self._lock = threading.Lock()
        self._current: Download | None = None

    def current(self) -> Download | None:
        with self._lock:
            return self._current

    def start(self, address: str, model: str, finished: Callable[[str], str]) -> Download:
        """Begin, or return the download of the same model that is already going. `finished` is called with the model once Ollama has it, and says
        what was done with it."""
        with self._lock:
            if self._current is not None and self._current.active:
                if self._current.model == model and self._current.state == "running":
                    return self._current
                raise Busy(self._current.model)
            mine = self._current = Download(id=uuid.uuid4().hex, model=model)
        threading.Thread(target=self._run, args=(mine.id, address, model, finished), name="ollama-download", daemon=True).start()
        return mine

    def stop(self) -> Download | None:
        """Ask for the end. The state is `stopping` until the download has really ended."""
        with self._lock:
            if self._current is not None and self._current.state == "running":
                self._current = replace(self._current, state="stopping")
            return self._current

    def _update(self, mine: str, **changes: Any) -> Download | None:
        with self._lock:
            if self._current is None or self._current.id != mine:
                return None
            self._current = replace(self._current, **changes)
            return self._current

    def _run(self, mine: str, address: str, model: str, finished: Callable[[str], str]) -> None:
        sizes: dict[str, tuple[int, int]] = {}
        succeeded = False
        lines = self._source(address, model)
        try:
            for line in lines:
                if line.get("error"):
                    raise RuntimeError(str(line["error"]))
                if line.get("digest"):
                    sizes[line["digest"]] = (int(line.get("completed") or 0), int(line.get("total") or 0))
                succeeded = line.get("status") == "success"
                now = self._update(
                    mine, step=str(line.get("status") or ""), completed=sum(done for done, _ in sizes.values()), total=sum(size for _, size in sizes.values())
                )
                if now is None or (now.state == "stopping" and not succeeded):
                    break
            if succeeded:
                self._update(mine, state="done", note=finished(model))
                return
            now = self._update(mine)
            if now is not None and now.state == "stopping":
                self._update(mine, state="stopped")
            else:
                self._update(mine, state="failed", error="Ollama ended the download before it was complete. Try again; it continues where it stopped.")
        except Exception as exc:  # noqa: BLE001 - whatever went wrong is the person's to read
            self._update(mine, state="failed", error=str(exc)[:300] or type(exc).__name__)
        finally:
            getattr(lines, "close", lambda: None)()
