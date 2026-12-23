"""The supervisor with real, small programs in the place of the services."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from agent_control import cli, processes, supervisor
from agent_control.supervisor import ServiceSpec

LASTS = [sys.executable, "-c", "import time; print('up', flush=True); time.sleep(60)"]
# Not `http.server`'s own server: it looks up the name of the address before it listens, which can take longer on macOS than a test waits.
ANSWERS = "import sys, socketserver, http.server as h; socketserver.TCPServer(('127.0.0.1', int(sys.argv[1])), h.SimpleHTTPRequestHandler).serve_forever()"


@pytest.fixture
def stack(tmp_path, monkeypatch):
    """A supervisor in a thread over the given services, and the end of everything it started."""
    monkeypatch.setattr(supervisor, "_repo_root", lambda: tmp_path)
    monkeypatch.setattr(supervisor, "RESTART_DELAY", 0.2)
    threads: list[threading.Thread] = []
    codes: list[int] = []

    def run(*specs: ServiceSpec, foreground: bool = False) -> list[int]:
        monkeypatch.setattr(supervisor, "build_service_specs", lambda **flags: list(specs))
        threads.append(threading.Thread(target=lambda: codes.append(supervisor.supervise(foreground=foreground)), daemon=True))
        threads[-1].start()
        return codes

    yield run
    supervisor._stop_path().touch()
    for thread in threads:
        thread.join(20)
        assert not thread.is_alive()


def _status(name: str) -> dict:
    return supervisor._read(supervisor._status_path(name))


def _until(what, seconds: float = 20.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if found := what():
            return found
        time.sleep(0.05)
    raise AssertionError("it did not happen in time")


def test_a_service_that_ends_is_started_again_and_the_console_can_read_how_it_is(stack):
    stack(ServiceSpec("worker", LASTS))
    first = _until(lambda: _status("worker").get("ready") and _status("worker"))
    assert first["status"] == "running" and first["restart_count"] == 0 and first["supervisor_pid"] == os.getpid()
    assert processes.same(first["child_pid"], first["child_started"])

    log = str(supervisor._log_path("worker"))
    _until(lambda: supervisor.read_log_tail("worker") == (log, ["up"]))  # running is not yet printing: a busy computer needs a while between the two
    processes.end_tree(first["child_pid"])

    second = _until(lambda: _status("worker").get("restart_count") == 1 and _status("worker").get("ready") and _status("worker"))
    assert second["child_pid"] != first["child_pid"] and second["last_exit_code"] is not None
    _until(lambda: supervisor.read_log_tail("worker") == (log, ["up", "up"]))


def test_a_service_that_never_works_is_given_up_and_the_others_go_on(stack):
    stack(ServiceSpec("scheduler", [sys.executable, "-c", "raise SystemExit(3)"]), ServiceSpec("worker", LASTS))
    failed = _until(lambda: _status("scheduler").get("status") == "failed" and _status("scheduler"))
    assert "exit code 3" in failed["message"] and "4 times in a row" in failed["message"] and "scheduler.log" in failed["message"]
    assert _status("worker")["status"] == "running"


def test_in_a_container_a_required_service_that_cannot_be_kept_up_ends_the_rest(stack):
    codes = stack(ServiceSpec("whatsapp", [sys.executable, "-c", "raise SystemExit(3)"], required=False), ServiceSpec("worker", LASTS), foreground=True)
    _until(lambda: _status("whatsapp").get("status") == "failed")
    time.sleep(0.7)
    assert not codes and _status("worker")["status"] == "running"  # an optional one is worth saying and nothing more
    child = _status("worker")
    supervisor._stop_path().touch()
    _until(lambda: codes == [0])
    assert not processes.same(child["child_pid"], child["child_started"])

    codes = stack(ServiceSpec("backend", [sys.executable, "-c", "raise SystemExit(3)"]), ServiceSpec("worker", LASTS), foreground=True)
    _until(lambda: codes == [0, 1])
    assert _status("worker")["status"] == "stopped" and _status("backend")["status"] == "failed"


def test_a_service_waits_for_the_one_it_needs(stack, tmp_path):
    gate = tmp_path / "gate"
    answers = f"import time, pathlib\nwhile not pathlib.Path({str(gate)!r}).exists(): time.sleep(0.05)\n{ANSWERS}"
    port = _free_port()
    stack(ServiceSpec("backend", [sys.executable, "-c", answers, str(port)], ready_url=f"http://127.0.0.1:{port}/", cwd=tmp_path),
          ServiceSpec("worker", LASTS, after="backend"))
    _until(lambda: _status("backend").get("status") == "running")
    time.sleep(0.7)
    assert _status("worker")["status"] == "waiting" and _status("worker")["child_pid"] is None
    gate.touch()
    _until(lambda: _status("worker").get("ready"))
    assert _status("backend")["ready"]


def test_what_already_answers_is_used_and_never_ended(stack, tmp_path):
    port = _free_port()
    other = subprocess.Popen([sys.executable, "-c", ANSWERS, str(port)], cwd=tmp_path, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        _until(lambda: supervisor._answers(f"http://127.0.0.1:{port}/"))
        codes = stack(ServiceSpec("localdeploy", LASTS, ready_url=f"http://127.0.0.1:{port}/", required=False))
        status = _until(lambda: _status("localdeploy").get("ready") and _status("localdeploy"))
        assert status["child_pid"] is None and "not started here" in status["message"]
        supervisor._stop_path().touch()
        _until(lambda: codes == [0])
        assert other.poll() is None
    finally:
        other.kill()
        other.wait(10)


def test_leftovers_are_ended_and_a_number_given_to_another_program_is_not_touched(tmp_path, monkeypatch):
    monkeypatch.setattr(supervisor, "_repo_root", lambda: tmp_path)
    session = {"start_new_session": True} if os.name != "nt" else {}
    ours, another = (subprocess.Popen(LASTS, stdout=subprocess.DEVNULL, **session) for _ in range(2))
    try:
        for name, program, when in (("worker", ours, processes.started(ours.pid)), ("scheduler", another, "an earlier program")):
            supervisor._status_path(name).write_text(json.dumps({"child_pid": program.pid, "child_started": when}), encoding="utf-8")
        assert supervisor._end_leftovers() == ["worker"]
        ours.wait(10)
        assert another.poll() is None
    finally:
        for program in (ours, another):
            program.kill()
            program.wait(10)


def test_the_older_supervisors_are_ended_once_and_only_when_the_number_is_still_theirs(tmp_path, monkeypatch):
    monkeypatch.setattr(supervisor, "_repo_root", lambda: tmp_path)
    lines = {11: "powershell.exe -File C:\\x\\scripts\\run_supervised.ps1 -Name worker", 12: "notepad.exe", 13: "python -m agent_control.cli run-scheduler"}
    ended: list[int] = []
    monkeypatch.setattr(supervisor.processes, "started", lambda pid: "then" if pid in lines else None)
    monkeypatch.setattr(supervisor.processes, "command_line", lines.get)
    monkeypatch.setattr(supervisor.processes, "end_tree", lambda pid, **how: ended.append(pid))
    run = supervisor._run_dir()
    (run / "worker.pid").write_text("\ufeff11\n", encoding="utf-8")
    (run / "backend.pid").write_text("12", encoding="utf-8")
    (run / "whatsapp.pid").write_text("not a number", encoding="utf-8")
    (run / "scheduler.ybmpy.json").write_text('{"pid": 13}', encoding="utf-8")
    assert sorted(supervisor._end_leftovers()) == ["scheduler", "worker"] and sorted(ended) == [11, 13]
    assert not list(run.glob("*.pid")) and not list(run.glob("*.ybmpy.json"))


def test_a_second_start_does_not_start_a_second_supervisor(stack, capsys):
    stack(ServiceSpec("worker", LASTS))
    _until(lambda: _status("worker").get("ready"))
    child = _status("worker")["child_pid"]
    supervisor._write(supervisor._supervisor_path(), {"pid": os.getppid(), "started": processes.started(os.getppid())})  # as another program sees it
    assert supervisor.supervise() == 1 and "already running" in capsys.readouterr().out
    assert _status("worker")["child_pid"] == child


def test_a_log_does_not_grow_for_ever(tmp_path, monkeypatch):
    monkeypatch.setattr(supervisor, "_repo_root", lambda: tmp_path)
    monkeypatch.setattr(supervisor, "LOG_BYTES", 10)
    supervisor._log_path("worker").write_text("0123456789 and more\n", encoding="utf-8")
    supervisor._open_log("worker").close()
    assert supervisor._log_path("worker").read_text(encoding="utf-8") == ""
    assert Path(str(supervisor._log_path("worker")) + ".1").read_text(encoding="utf-8").startswith("0123456789")


def _free_port() -> int:
    import socket

    with socket.socket() as found:
        found.bind(("127.0.0.1", 0))
        return found.getsockname()[1]


def test_the_schedules_and_the_watcher_run_in_the_worker(monkeypatch):
    monkeypatch.setattr(supervisor, "_telegram_configured", lambda: False)
    monkeypatch.setattr(supervisor, "_whatsapp_enabled", lambda: False)
    assert [spec.name for spec in supervisor.build_service_specs(no_localdeploy=True)] == ["backend", "worker"]


@pytest.mark.asyncio
async def test_a_small_service_in_the_worker_that_falls_is_started_again_and_the_worker_goes_on():
    starts = 0

    async def falls_twice():
        nonlocal starts
        starts += 1
        if starts < 3:
            raise RuntimeError("the table is locked")
        await asyncio.sleep(60)

    service = asyncio.create_task(cli._kept_running("scheduler", falls_twice, wait_seconds=0))
    for _ in range(200):
        await asyncio.sleep(0)
        if starts == 3:
            break
    assert starts == 3 and not service.done()
    service.cancel()


def test_numpy_loads_without_its_buffers_and_the_programs_started_later_do_not_get_the_setting(tmp_path, monkeypatch):
    (tmp_path / "numpy.py").write_text("import os\nthreads = os.environ.get('OPENBLAS_NUM_THREADS')\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, "numpy", raising=False)
    monkeypatch.delenv("OPENBLAS_NUM_THREADS", raising=False)
    try:
        processes.import_numpy()
        assert sys.modules["numpy"].threads == "1" and "OPENBLAS_NUM_THREADS" not in os.environ
    finally:
        sys.modules.pop("numpy", None)
