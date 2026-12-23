"""One program that starts YBM's services, starts one again when it falls, and ends them all: `ybm start`, `stop`, `status`, `logs`.

The same on Windows, Linux and macOS; `scripts/ybm.ps1` and `ybm.sh` call it. `ybm start` leaves one supervisor running in the background, and
`ybm start --foreground` is the supervisor itself, for a container or systemd.

What it writes under `.agent_control/`:
- `run/<service>.status.json`: how the service is, written again every few seconds. The console reads it (runtime_status.py), and so does `ybm status`.
- `run/supervisor.json`: the supervisor that is running. `run/supervisor.stop`: the wish that it ends.
- `logs/<service>.log`: what the service printed.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.request import urlopen

from agent_control import processes
from agent_control.config import backend_base_url, load_settings, local_backend_url
from agent_control.config_sync import read_env_file, read_env_value
from agent_control.file_permissions import restrict_to_owner


def _repo_root() -> Path:
    # backend/src/agent_control/supervisor.py -> repo root is 3 parents up.
    return Path(__file__).resolve().parents[3]


def _run_dir() -> Path:
    path = _repo_root() / ".agent_control" / "run"
    path.mkdir(parents=True, exist_ok=True)
    restrict_to_owner(path, is_dir=True)
    return path


def _log_dir() -> Path:
    path = _repo_root() / ".agent_control" / "logs"
    path.mkdir(parents=True, exist_ok=True)
    restrict_to_owner(path, is_dir=True)
    return path


@dataclass
class ServiceSpec:
    name: str
    args: list[str]
    cwd: Path | None = None
    ready_url: str | None = None
    ready_timeout_seconds: float = 30.0
    required: bool = True
    env: dict[str, str] | None = None
    #: The service that has to be ready first: the backend brings the database up to date before anything else opens it.
    after: str | None = None


def _backend_env() -> dict[str, str]:
    env = {**read_env_file(), **os.environ}
    env["PYTHONPATH"] = str(_repo_root() / "backend" / "src")
    if _BASE_PYTHON != sys.executable:
        env["__PYVENV_LAUNCHER__"] = sys.executable  # how Python itself starts the real interpreter for a virtual environment (multiprocessing does the same)
    return env


#: A virtual environment's python.exe on Windows only starts the real one and waits for it: a second process for every service, for nothing.
_BASE_PYTHON = getattr(sys, "_base_executable", sys.executable) if os.name == "nt" and sys.prefix != sys.base_prefix else sys.executable


def _localdeploy_spec() -> ServiceSpec | None:
    root = read_env_value("YBM_LOCALDEPLOY_ROOT")
    if not root:
        return None
    root_path = Path(root)
    if not root_path.exists():
        print(f"WARNING: YBM_LOCALDEPLOY_ROOT={root} does not exist - skipping localdeploy")
        return None
    python = root_path / ".venv" / ("Scripts" if os.name == "nt" else "bin") / (
        "python.exe" if os.name == "nt" else "python"
    )
    python_exe = str(python) if python.exists() else sys.executable
    return ServiceSpec(
        name="localdeploy",
        args=[python_exe, "api_server.py"],
        cwd=root_path,
        ready_url="http://127.0.0.1:8000/health",
        ready_timeout_seconds=30,
        required=False,
    )


def _telegram_configured() -> bool:
    """Whether starting the Telegram poller can possibly succeed.

    `poll-telegram` raises `Telegram token not found in TELEGRAM_BOT_TOKEN` and
    exits when no token is set, which is the normal state of a fresh install -
    the web chat needs no setup and Telegram is opt-in. Starting it anyway gave
    every first run a required service that dies immediately: on the host that
    is a crash-loop and an alarming [FAIL], and in the container it takes the
    whole stack down with it, because a foreground supervisor treats a dead
    required service as fatal.

    Same treatment WhatsApp already gets, and for the same reason. Fails closed
    on an unreadable config so a config problem surfaces in `ybm doctor`.
    """
    try:
        settings = load_settings()
        if not settings.channels.telegram.enabled:
            return False
        return bool(read_env_value(settings.channels.telegram.token_env))
    except Exception:
        return False


def _whatsapp_enabled() -> bool:
    # Fail closed on a broken/unreadable config - `ybm doctor` (which runs
    # before `ybm start` unless -SkipDoctor) is where a config problem
    # should surface, not a silently-skipped WhatsApp service.
    try:
        return load_settings().channels.whatsapp.enabled
    except Exception:
        return False


def _backend_ready_url() -> str:
    """The backend's /health on the port it is configured to listen on.

    Hard-coding 8765 made `ybm start` wait 45 seconds for a backend that was
    healthy on any other `server.port`, then report a required service as failed.
    A config that cannot be read falls back to the default, so a broken file
    surfaces in `ybm doctor` rather than here.
    """
    try:
        return f"{local_backend_url(load_settings())}/health"
    except Exception:
        return "http://127.0.0.1:8765/health"


def build_service_specs(
    *, no_telegram: bool = False, no_whatsapp: bool = False, no_worker: bool = False,
    no_scheduler: bool = False, no_localdeploy: bool = False,
) -> list[ServiceSpec]:
    env = _backend_env()
    specs: list[ServiceSpec] = []

    if not no_localdeploy:
        localdeploy = _localdeploy_spec()
        if localdeploy is not None:
            specs.append(localdeploy)

    specs.append(ServiceSpec(
        name="backend",
        args=[_BASE_PYTHON, "-m", "agent_control.serve_backend"],
        cwd=_repo_root(), env=env,
        ready_url=_backend_ready_url(), ready_timeout_seconds=45, required=True,
    ))
    if not no_telegram and _telegram_configured():
        specs.append(ServiceSpec(
            name="telegram_polling",
            args=[_BASE_PYTHON, "-m", "agent_control.cli", "poll-telegram"],
            cwd=_repo_root(), env=env, after="backend", required=True,
        ))
    if not no_whatsapp and _whatsapp_enabled():
        # required=False (unlike telegram_polling): even when enabled, a
        # WhatsApp hiccup (bridge crash, not yet linked) must not block the
        # rest of the stack the way a required service would.
        #
        # Gated on the config flag itself (telegram_polling also needs a token) - most
        # installs never touch WhatsApp, and poll-whatsapp refuses to start
        # at all when disabled (cli.py's poll_whatsapp), so attempting it
        # anyway would just crash-loop 4 times (~20s wasted) every single
        # `ybm start`/`ybm run`, for every user, forever, and leave a
        # permanently alarming "failed" status line for a feature nobody
        # asked to run.
        specs.append(ServiceSpec(
            name="whatsapp",
            args=[_BASE_PYTHON, "-m", "agent_control.cli", "poll-whatsapp"],
            cwd=_repo_root(), env=env, after="backend", required=False,
        ))
    if not no_worker:
        specs.append(ServiceSpec(
            name="worker",
            args=[_BASE_PYTHON, "-m", "agent_control.cli", "run-worker"],
            cwd=_repo_root(), env=env, after="backend", required=True,
        ))
        specs.append(ServiceSpec(
            name="coding_session_watcher",
            args=[_BASE_PYTHON, "-m", "agent_control.cli", "run-coding-session-watcher"],
            cwd=_repo_root(), env=env, after="backend", required=True,
        ))
    if not no_scheduler:
        specs.append(ServiceSpec(
            name="scheduler",
            args=[_BASE_PYTHON, "-m", "agent_control.cli", "run-scheduler"],
            cwd=_repo_root(), env=env, after="backend", required=True,
        ))
    return specs


RESTART_DELAY = 5.0  # seconds before a service that ended is started again
HEALTHY = 20.0  # a service that ran this long had started properly
CRASHES, CRASH_WINDOW = 3, 60.0  # more falls than this right after the start, within this many seconds: it is not going to work
HEARTBEAT = 10.0  # the console calls a service stale when its status is older than runtime_status.SERVICE_STALE_SECONDS (30)
STOP_GRACE = 10.0
LOG_BYTES = 5_000_000


def _status_path(name: str) -> Path:
    return _run_dir() / f"{name}.status.json"


def _log_path(name: str) -> Path:
    return _log_dir() / f"{name}.log"


def _supervisor_path() -> Path:
    return _run_dir() / "supervisor.json"


def _stop_path() -> Path:
    return _run_dir() / "supervisor.stop"


def _read(path: Path) -> dict[str, Any]:
    try:
        found = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def _write(path: Path, content: dict[str, Any]) -> None:
    """Whole or not at all: the console reads these files while they are written."""
    fresh = path.with_name(path.name + ".new")
    for wait in (0.02, 0.05, 0.1, 0.2, None):
        try:
            fresh.write_text(json.dumps(content), encoding="utf-8")
            os.replace(fresh, path)
            return
        except OSError:  # Windows does not replace a file while somebody reads it
            if wait is not None:
                time.sleep(wait)
    logging.getLogger(__name__).warning("could not write %s; the next heartbeat tries again", path)


def _answers(url: str) -> bool:
    try:
        with urlopen(url, timeout=1.0) as reply:  # noqa: S310 - local health check only
            return 200 <= reply.status < 400
    except (URLError, OSError, ValueError):
        return False


def _open_log(name: str) -> Any:
    path = _log_path(name)
    if path.is_file() and path.stat().st_size > LOG_BYTES:
        os.replace(path, path.with_suffix(".log.1"))
    log = open(path, "ab")  # noqa: SIM115 - handed to the service, closed here by the caller
    restrict_to_owner(path)
    return log


def _spawn(name: str, args: list[str], cwd: Path | None, env: dict[str, str] | None) -> subprocess.Popen:
    with _open_log(name) as log:
        how: dict[str, Any] = (
            # No window, and a hidden console of its own: a program that a service starts takes that one instead of opening a new window.
            {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
        )
        return subprocess.Popen(  # noqa: S603 - fixed, internally-built argv, not user input
            args, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, cwd=str(cwd) if cwd else None, env=env, **how
        )


@dataclass
class Service:
    """One service and its program."""

    spec: ServiceSpec
    state: str = "waiting"  # waiting | running | exited (it will be started again) | failed (it will not) | stopped
    message: str = ""
    ready: bool = False
    program: subprocess.Popen | None = None
    began: float = 0.0
    started: str | None = None
    restarts: int = 0
    exit_code: int | None = None
    falls: list[float] = field(default_factory=list)
    _written: float = 0.0

    def tell(self, state: str, message: str) -> None:
        self.state, self.message = state, message
        self.write()

    def write(self) -> None:
        self._written = time.monotonic()
        _write(_status_path(self.spec.name), {
            "name": self.spec.name, "status": self.state, "ready": self.ready, "required": self.spec.required, "message": self.message,
            "supervisor_pid": os.getpid(), "child_pid": self.program.pid if self.program else None, "child_started": self.started,
            "restart_count": self.restarts, "last_exit_code": self.exit_code, "updated_at": datetime.now(timezone.utc).isoformat(),
        })

    def start(self) -> None:
        self.began, self.ready, self.program, self.started = time.monotonic(), False, None, None
        if self.spec.ready_url and _answers(self.spec.ready_url):
            self.ready = True
            return self.tell("running", f"already answering at {self.spec.ready_url}, not started here")
        try:
            self.program = _spawn(self.spec.name, self.spec.args, self.spec.cwd, self.spec.env)
        except OSError as exc:
            return self._fell(f"could not be started: {exc}")
        self.started = processes.started(self.program.pid)
        self.tell("running", "starting" if self.spec.ready_url else "running")

    def look(self) -> None:
        """What changed since the last look."""
        now = time.monotonic()
        if self.state == "exited" and now - self.began >= RESTART_DELAY:
            self.restarts += 1
            self.start()
        elif self.state == "running":
            if self.program is None:  # somebody else's: only whether it still answers
                if now - self._written >= HEARTBEAT:
                    self.write() if _answers(str(self.spec.ready_url)) else self.start()
                return
            code = self.program.poll()
            if code is not None:
                self.exit_code = code
                self._fell(f"ended after {now - self.began:.0f} s with exit code {self.exit_code}")
            elif not self.ready and (_answers(self.spec.ready_url) if self.spec.ready_url else now - self.began >= 1.0):
                self.ready = True
                self.tell("running", f"answering at {self.spec.ready_url}" if self.spec.ready_url else "running")
        if self.state in {"running", "failed"} and now - self._written >= HEARTBEAT:
            self.write()

    def _fell(self, how: str) -> None:
        now = time.monotonic()
        self.falls = [at for at in self.falls if now - at < CRASH_WINDOW] + [now] if now - self.began < HEALTHY else []
        self.ready, self.began = False, now
        if len(self.falls) > CRASHES:
            self.tell("failed", f"{how}, {len(self.falls)} times in a row; not started again. Log: {_log_path(self.spec.name)}")
        else:
            self.tell("exited", f"{how}; starting it again")

    def overdue(self) -> bool:
        return self.state == "failed" or self.state == "running" and time.monotonic() - self.began > self.spec.ready_timeout_seconds


def supervise(*, foreground: bool = False, **flags: Any) -> int:
    """Run the services until somebody asks for the end. In the foreground a required service that cannot be kept up ends the rest with exit code 1,
    so that a container's restart policy can act; in the background the others go on, and the console says which one failed."""
    me = {"pid": os.getpid(), "started": processes.started(os.getpid())}
    if (other := _running_supervisor()) and other["pid"] != me["pid"]:
        print(f"YBM is already running here (supervisor {other['pid']}).")
        return 1
    _write(_supervisor_path(), me)
    _stop_path().unlink(missing_ok=True)
    asked: list[int] = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, lambda number, _frame: asked.append(number))
        except (ValueError, OSError):
            pass  # not the main thread: the stop file still works
    services = {spec.name: Service(spec) for spec in build_service_specs(**flags)}
    for service in services.values():
        service.tell("waiting", f"waiting for {service.spec.after}" if service.spec.after else "")
    code = 0
    try:
        while not asked and not _stop_path().exists():
            for service in services.values():
                if service.state == "waiting":
                    first = services.get(service.spec.after or "")
                    if first is None or first.ready or first.overdue():
                        service.start()
                else:
                    service.look()
            lost = next((name for name, service in services.items() if service.state == "failed" and service.spec.required), None)
            if foreground and lost:
                print(f"[FAIL] {lost} {services[lost].message} Stopping the rest.")
                code = 1
                break
            time.sleep(0.5)
    finally:
        _end([service.program for service in services.values() if service.program is not None and service.program.poll() is None])
        for service in services.values():
            service.program, service.ready = None, False
            if service.state != "failed":
                service.tell("stopped", "stopped")
        _supervisor_path().unlink(missing_ok=True)
        _stop_path().unlink(missing_ok=True)
    return code


def _end(programs: list[subprocess.Popen]) -> None:
    """All of them at once: asked first where that is possible, made to a little later."""
    for program in programs:
        processes.end_tree(program.pid, gently=True)
    until = time.monotonic() + STOP_GRACE
    for program in programs:
        try:
            program.wait(timeout=max(until - time.monotonic(), 0.1))
        except subprocess.TimeoutExpired:
            processes.end_tree(program.pid)


def _running_supervisor() -> dict[str, Any] | None:
    found = _read(_supervisor_path())
    return found if processes.same(int(found.get("pid") or 0), found.get("started")) else None


def _end_leftovers() -> list[str]:
    """Services whose supervisor is gone (it was killed, or the computer slept through its end). Only a program that is still the one that was started."""
    ended = []
    for path in _run_dir().glob("*.status.json"):
        status = _read(path)
        pid = int(status.get("child_pid") or 0)
        if processes.same(pid, status.get("child_started")):
            processes.end_tree(pid)
            ended.append(path.name.removesuffix(".status.json"))
    return ended + _end_older_supervisors()


def _end_older_supervisors() -> list[str]:
    """What YBM 0.2 and before left running, which kept only a number: a PowerShell supervisor for each service (`<name>.pid`), or the services themselves
    (`<name>.ybmpy.json`). Temporary: goes with 0.4 (docs/DESIGN.md, R1)."""
    ended = []
    for path in [*_run_dir().glob("*.pid"), *_run_dir().glob("*.ybmpy.json")]:
        name = path.name.removesuffix(".pid").removesuffix(".ybmpy.json")
        try:
            pid = int(_read(path).get("pid") or 0) if path.suffix == ".json" else int(path.read_text(encoding="utf-8-sig").strip() or 0)
        except (OSError, ValueError):
            pid = 0
        line = processes.command_line(pid) if processes.started(pid) else ""
        if "run_supervised.ps1" in line or "agent_control" in line or "api_server.py" in line:
            processes.end_tree(pid)
            ended.append(name)
        path.unlink(missing_ok=True)
        (_run_dir() / f"{name}.stop").unlink(missing_ok=True)
    return ended


def stop_command() -> str:
    """The command that stops this install, usable from the shell it was started in.

    `ybm` is on PATH only while the virtualenv is active, so a bare "ybm stop" fails
    for anyone who started YBM through a launcher. Name the console script of the
    interpreter that is running this supervisor unless `ybm` already resolves to it.
    """
    script = Path(sys.executable).with_name("ybm.exe" if os.name == "nt" else "ybm")
    on_path = shutil.which("ybm")
    if on_path and script.exists() and Path(on_path).resolve() == script.resolve():
        return "ybm stop"
    if script.exists():
        return f'"{script}" stop' if " " in str(script) else f"{script} stop"
    return "ybm stop"


def start_all(*, open_browser: bool = False, **flags: Any) -> int:
    # Before anything is started and fills it: the database, the secrets, workspaces, screenshots and logs all live under here, and a folder made later
    # inherits what its parent allows.
    root = _repo_root() / ".agent_control"
    root.mkdir(parents=True, exist_ok=True)
    restrict_to_owner(root, is_dir=True)
    specs = build_service_specs(**flags)
    if _running_supervisor():
        print("YBM is already running.")
    else:
        for name in _end_leftovers():
            print(f"ended {name}, which an earlier start left running")
        for path in _run_dir().glob("*.status.json"):
            path.unlink(missing_ok=True)
        _stop_path().unlink(missing_ok=True)
        print(f"Starting {len(specs)} service(s)...")
        options = [f"--{name.replace('_', '-')}" for name, on in flags.items() if on]
        _spawn("supervisor", [_BASE_PYTHON, "-m", "agent_control.supervisor", *options], _repo_root(), _backend_env())
    hard_failure = _tell_how_they_start(specs)
    print()
    if hard_failure:
        print("One or more required services failed to start. Check the logs above, then `ybm status` / `ybm logs <name>`.")
        return 1
    from agent_control.bootstrap import admin_console_url

    settings = load_settings()
    admin_url = admin_console_url(settings, with_token=False)
    print(f"Admin UI:   {admin_url}")
    print(f"Backend:    {backend_base_url(settings).rstrip('/')}/health")
    print(f"Stop with:  {stop_command()}")
    if open_browser:
        # Carries AGENT_ADMIN_TOKEN (if set) as a one-time ?token= URL param
        # so the browser's very first request is already authenticated -
        # without this, a fresh install (which always generates a real
        # token, see bootstrap.run_setup) would 401 on every page with no
        # way to recover, since nothing else in the UI ever collects one.
        # lib/api.ts strips it from the URL/history on load. Only requested
        # explicitly (`ybm start --open`, used by the installers) - a bare
        # `ybm start` during normal development never pops a browser tab.
        import webbrowser

        target = admin_console_url(settings)
        try:
            if not webbrowser.open(target):
                raise webbrowser.Error("no browser handler available")
        except webbrowser.Error:
            # Headless/SSH-only environment - real and expected there, not a
            # failure of `start` itself (every service above already started).
            print(f"Could not open a browser automatically. Open {target} manually.")
    return 0


def _tell_how_they_start(specs: list[ServiceSpec]) -> bool:
    """One line for each service as soon as it is known how it went. True when a required one is not up."""
    open_ones, missing = {spec.name: spec for spec in specs}, False
    until = time.monotonic() + 20.0 + max(spec.ready_timeout_seconds for spec in specs)
    while open_ones:
        late = time.monotonic() > until
        for name, spec in list(open_ones.items()):
            status = _read(_status_path(name))
            if status.get("ready") or status.get("status") == "failed" or late:
                up = bool(status.get("ready"))
                mark = "[OK]  " if up else "[FAIL]" if spec.required else "[WARN]"
                message = status.get("message") or "did not start"
                print(f"{mark} {name:<24} {message}" + (f" (pid {status['child_pid']})" if status.get("child_pid") else ""))
                missing = missing or spec.required and not up
                del open_ones[name]
        time.sleep(0.2)
    return missing


def run_foreground(*, open_browser: bool = False, **flags: Any) -> int:
    """The supervisor itself, for whatever watches this process: a container whose first process ends is a container that stopped, and systemd takes the same
    exit as the end of the service. `open_browser` belongs to `ybm start` and says nothing here."""
    for name in _end_leftovers():
        print(f"ended {name}, which an earlier start left running")
    print(f"Watching over {len(build_service_specs(**flags))} services. Ctrl+C or SIGTERM ends them all. Logs: {_log_dir()}", flush=True)
    return supervise(foreground=True, **flags)


def stop_all() -> int:
    supervisor = _running_supervisor()
    if supervisor:
        _stop_path().touch()
        until = time.monotonic() + STOP_GRACE + 5
        while time.monotonic() < until and processes.same(supervisor["pid"], supervisor["started"]):
            time.sleep(0.2)
        if processes.same(supervisor["pid"], supervisor["started"]):
            processes.end_tree(supervisor["pid"])
    left = _end_leftovers()
    _supervisor_path().unlink(missing_ok=True)
    _stop_path().unlink(missing_ok=True)
    print("stopped." if supervisor or left else "nothing running.")
    return 0


def status_all() -> int:
    running = _running_supervisor()
    if running is None:
        print("nothing running. Start with `ybm start`.")
        return 1
    marks = {"running": "[OK]  ", "waiting": "[WAIT]", "exited": "[WAIT]", "failed": "[FAIL]"}
    for path in sorted(_run_dir().glob("*.status.json")):
        status, name = _read(path), path.name.removesuffix(".status.json")
        if status.get("supervisor_pid") == running["pid"]:
            restarts = f", started again {status['restart_count']} times" if status.get("restart_count") else ""
            print(f"{marks.get(status['status'], '[?]   ')} {name:<24} {status['message']} (pid {status.get('child_pid')}{restarts})")
    return 0


def read_log_tail(name: str, lines: int = 200) -> tuple[str, list[str]] | None:
    """The admin Diagnostics page's "view log" action (docs/archive/UI_UX_AUDIT.md
    Phase 9) - the same file `ybm logs <service>` tails, returned as text
    instead of printed. Returns None if the log doesn't exist yet.
    """
    log_path = _log_path(name)
    return (str(log_path), _last_lines(log_path, lines)) if log_path.exists() else None


def tail_log(name: str, *, follow: bool = False, lines: int = 60) -> int:
    log_path = _log_path(name)
    if not log_path.exists():
        print(f"no log file for '{name}' yet: {log_path}")
        return 1
    for line in _last_lines(log_path, lines) or [f"{name} has written nothing yet: {log_path}"]:
        print(line)
    if not follow:
        return 0
    print(f"-- following {log_path} (Ctrl+C to stop) --")
    try:
        with open(log_path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            while True:
                chunk = fh.readline()
                if chunk:
                    sys.stdout.write(chunk.decode("utf-8", errors="replace"))
                else:
                    time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    return 0


def _last_lines(path: Path, lines: int) -> list[str]:
    with open(path, "rb") as log:
        log.seek(max(log.seek(0, os.SEEK_END) - 400 * lines - 4096, 0))
        return log.read().decode("utf-8", errors="replace").splitlines()[-lines:]


if __name__ == "__main__":
    raise SystemExit(supervise(**{option.removeprefix("--").replace("-", "_"): True for option in sys.argv[1:]}))
