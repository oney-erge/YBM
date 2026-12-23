"""Getting a local model from the console: found, offered, downloaded with its progress, stopped, and used only once it is there.

A small HTTP server stands in for Ollama and speaks its protocol (GET /api/tags, POST /api/pull as one JSON object a line), so the real client
code runs. Nothing here touches the Ollama of the computer the tests run on.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

import agent_control.admin as admin_module
from agent_control.admin import create_admin_router
from agent_control.config import AppSettings
from agent_control.llm import ollama
from agent_control.llm.hardware import Hardware
from agent_control.storage import Database, Repositories
from agent_control.tools.vscode_bridge import VSCodeBridgeStore


class FakeOllama:
    def __init__(self) -> None:
        self.models: list[str] = []
        self.pulls: list[str] = []
        self.error: str | None = None
        #: The download waits here after its first progress line, until the test lets it go on.
        self.go_on = threading.Event()
        self.hung_up = threading.Event()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_GET(self) -> None:
                body = json.dumps({"models": [{"name": name} for name in fake.models]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                model = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["model"]
                fake.pulls.append(model)
                self.send_response(200)
                self.end_headers()
                try:
                    self.say(status="pulling manifest")
                    if fake.error:
                        self.say(error=fake.error)
                        return
                    self.say(status="pulling aa", digest="sha256:aa", total=100, completed=40)
                    self.say(status="pulling bb", digest="sha256:bb", total=10)
                    while not fake.go_on.wait(0.02):
                        self.say(status="pulling aa", digest="sha256:aa", total=100, completed=50)
                    fake.models.append(model)
                    self.say(status="success")
                except OSError:
                    fake.hung_up.set()

            def say(self, **line) -> None:
                self.wfile.write(json.dumps(line).encode() + b"\n")
                self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.address = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.delenv("YBM_HEADLESS", raising=False)
    server = FakeOllama()
    monkeypatch.setattr(ollama, "HERE", server.address)
    monkeypatch.setattr(ollama, "in_container", lambda: False)
    yield server
    server.go_on.set()
    server.server.shutdown()


@pytest.fixture
def console(monkeypatch, tmp_path, fake):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AGENT_ADMIN_TOKEN", raising=False)
    monkeypatch.setattr(admin_module, "_downloads", ollama.Downloads())
    monkeypatch.setattr(admin_module, "_hardware_probe", lambda: Hardware(detected=True, gpu_name="RTX 3080", vram_gb=8.0))
    database = Database(f"sqlite:///{tmp_path / 'admin.db'}")
    database.initialize()
    app = FastAPI()
    app.include_router(create_admin_router(lambda: AppSettings(_env_file=None), lambda: Repositories.for_database(database), VSCodeBridgeStore()))
    return TestClient(app, base_url="http://127.0.0.1:8765")


def _until(ready, seconds: float = 10.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = ready()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("it did not happen in time")


def _download(console) -> dict:
    return console.get("/admin/api/setup/local-model").json()["download"]


def _saved(tmp_path) -> dict:
    path = tmp_path / "config" / "config.yaml"
    return (yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("llm", {}) if path.exists() else {}


def test_an_empty_server_and_no_server_are_two_answers(fake, monkeypatch) -> None:
    assert ollama.look() == ollama.Found(fake.address, ())
    fake.models.append("qwen3.5:9b")
    assert ollama.look().models == ("qwen3.5:9b",)
    monkeypatch.setattr(ollama, "HERE", "http://127.0.0.1:9")
    assert ollama.look() == ollama.Found()


def test_a_container_looks_on_the_computer_and_then_at_the_service_beside_it(fake, monkeypatch) -> None:
    monkeypatch.setattr(ollama, "in_container", lambda: True)
    monkeypatch.setattr(ollama, "FROM_A_CONTAINER", ("http://127.0.0.1:9", fake.address))
    assert ollama.look().address == fake.address


def test_the_model_to_preselect() -> None:
    assert ollama.recommended(["something-obscure:latest"]) == "something-obscure:latest"
    assert ollama.recommended(["mistral:7b", "qwen3-vl:8b-instruct"]) == "qwen3-vl:8b-instruct"
    assert ollama.recommended([]) is None
    # Nothing recognised among several: it does not guess for the person.
    assert ollama.recommended(["obscure-a:latest", "obscure-b:latest"]) is None


@pytest.mark.parametrize(
    ("hardware", "pick", "statuses"),
    [
        (Hardware(detected=True, vram_gb=8.0), "qwen3.5:9b", ["fits", "fits"]),
        (Hardware(detected=True, vram_gb=5.6), "qwen3.5:4b", ["slow", "fits"]),
        (Hardware(detected=True, vram_gb=2.0), "qwen3.5:4b", ["slow", "slow"]),
        (Hardware(detected=True, ram_gb=16.0), "qwen3.5:4b", ["slow", "slow"]),
        (Hardware(detected=False, reason="in a container"), "qwen3.5:9b", ["unknown", "unknown"]),
    ],
)
def test_the_offer_follows_the_computer(hardware, pick, statuses) -> None:
    offers = ollama.offers(hardware, ("qwen3.5:4b",))
    assert [offer["tag"] for offer in offers if offer["recommended"]] == [pick]
    assert [offer["fit"]["status"] for offer in offers] == statuses
    assert [offer["installed"] for offer in offers] == [False, True]


def test_a_downloaded_model_is_used_only_once_it_is_there(console, fake, tmp_path) -> None:
    detect = console.get("/admin/api/setup/detect").json()
    assert detect["ollama"]["reachable"] is True and detect["ollama"]["available"] is False
    assert [model["tag"] for model in detect["local_models"]] == ["qwen3.5:9b", "qwen3.5:4b"]

    begun = console.post("/admin/api/setup/local-model", json={"model": "qwen3.5:9b"})
    assert begun.status_code == 200 and begun.json()["using"] is None
    now = _until(lambda: (d := _download(console))["completed"] >= 50 and d)
    assert (now["state"], now["completed"], now["total"]) == ("running", 50, 110)
    assert _saved(tmp_path) == {}

    fake.go_on.set()
    done = _until(lambda: (d := _download(console))["state"] == "done" and d)
    assert done["note"] == "qwen3.5:9b is ready and in use."
    saved = _saved(tmp_path)
    assert saved["profiles"][saved["default_profile"]]["model"] == "qwen3.5:9b"
    assert saved["profiles"][saved["default_profile"]]["base_url"] == f"{fake.address}/v1"


def test_asking_twice_downloads_once_and_a_second_model_waits(console, fake) -> None:
    first = console.post("/admin/api/setup/local-model", json={"model": "qwen3.5:9b"}).json()["download"]
    again = console.post("/admin/api/setup/local-model", json={"model": "qwen3.5:9b"}).json()["download"]
    assert again["id"] == first["id"]
    other = console.post("/admin/api/setup/local-model", json={"model": "qwen3.5:4b"})
    assert other.status_code == 409 and "qwen3.5:9b is being downloaded" in other.json()["detail"]
    _until(lambda: fake.pulls)
    assert fake.pulls == ["qwen3.5:9b"]


def test_stopping_ends_the_request_and_changes_nothing(console, fake, tmp_path) -> None:
    console.post("/admin/api/setup/local-model", json={"model": "qwen3.5:9b"})
    _until(lambda: _download(console)["completed"])
    assert console.delete("/admin/api/setup/local-model").json()["download"]["state"] in ("stopping", "stopped")
    _until(lambda: _download(console)["state"] == "stopped")
    assert fake.hung_up.wait(10), "the server still sends: the download was called stopped but was not"
    assert _saved(tmp_path) == {}
    # And it can be asked for again.
    fake.go_on.set()
    console.post("/admin/api/setup/local-model", json={"model": "qwen3.5:9b"})
    _until(lambda: _download(console)["state"] == "done")


def test_a_model_picked_in_the_meantime_stays(console, fake, tmp_path) -> None:
    fake.models.append("mistral:7b")
    console.post("/admin/api/setup/local-model", json={"model": "qwen3.5:9b"})
    _until(lambda: _download(console)["completed"])
    assert console.post("/admin/api/setup/local-model", json={"model": "mistral:7b"}).json()["using"] == "mistral:7b"
    fake.go_on.set()
    done = _until(lambda: (d := _download(console))["state"] == "done" and d)
    assert "that one stays in use" in done["note"]
    saved = _saved(tmp_path)
    assert saved["profiles"][saved["default_profile"]]["model"] == "mistral:7b"


def test_what_ollama_says_went_wrong_is_what_the_person_reads(console, fake, tmp_path) -> None:
    fake.error = "pull model manifest: file does not exist"
    console.post("/admin/api/setup/local-model", json={"model": "qwen3.5:9b"})
    failed = _until(lambda: (d := _download(console))["state"] == "failed" and d)
    assert failed["error"] == "pull model manifest: file does not exist"
    assert _saved(tmp_path) == {}


def test_a_name_that_is_not_offered_is_not_downloaded(console, fake) -> None:
    refused = console.post("/admin/api/setup/local-model", json={"model": "someone/else:latest"})
    assert refused.status_code == 400 and fake.pulls == []


def test_without_ollama_the_answer_says_what_to_do(console, monkeypatch) -> None:
    async def cannot() -> bool:
        return False

    monkeypatch.setattr(ollama, "HERE", "http://127.0.0.1:9")
    monkeypatch.setattr(ollama, "start", cannot)
    refused = console.post("/admin/api/setup/local-model", json={"model": "qwen3.5:9b"})
    assert refused.status_code == 409 and "Install it from ollama.com" in refused.json()["detail"]
