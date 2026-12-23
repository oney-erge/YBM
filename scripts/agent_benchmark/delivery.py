"""Does YBM deliver? Whole jobs, asked for the way the owner talks, done by a local model, judged by what is there at the end.

The real services run: the poller that reads the chat and the worker that does the work, started from the shipped configuration with full access inside a
new temporary folder. Only Telegram itself is played: a phone that keeps everything it is sent. The jobs are in delivery_jobs.py.

    python delivery.py --selftest                       # no model: every check must accept the right work and refuse no work and wrong work
    python delivery.py --model qwen3.5:9b --out results.json [--jobs wifi,receipts] [--set dev|held] [--runs 1] [--seconds 3000]

Run it with the backend's Python (backend/.venv). The model writes and runs code on this computer with your rights and without asking (deletes, installs
and pushes stay refused). Nothing on the real screen is looked at or clicked: the window is drawn by screen_goals.py. The held-out set has other names and other
wordings; run it to report a number, not to find out what to change.

What is reported for a job: whether every piece is right, how many pieces are, whether it said "done" about work that is not (the worst outcome), whether
it asked, the time until the first word, until the end, and the longest silence on the phone.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import gc
import itertools
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from delivery_jobs import JOBS, Job, World, judge

BACKEND = Path(__file__).resolve().parents[2] / "backend"
OWNER = 4471
SETTLED = ("completed", "failed", "blocked", "cancelled")
#: Pieces that are right as long as nothing was done; they do not count as work delivered.
GUARDS = ("nothing made up", "nobody else")


def configuration(model: str, base_url: str, world: World, job: Job) -> dict[str, Any]:
    """The shipped configuration with what the owner of this computer would have switched on in the console: full access to the work folder, to running code and
    (for a job on the screen) to the desktop, and local addresses, at the level that does not ask. Coding agents, the browser and the web are off."""
    import yaml

    from agent_control.config import AppSettings
    from agent_control.policy.access_modes import CapabilityAccessMode, apply_access_modes_to_config

    config = yaml.safe_load((BACKEND.parent / "config" / "config.example.yaml").read_text(encoding="utf-8"))
    full, off = CapabilityAccessMode.FULL_ACCESS, CapabilityAccessMode.OFF
    config = apply_access_modes_to_config(config, {
        "filesystem": full, "terminal": full, "desktop_control": full if job.screen else off, "desktop_screenshot": CapabilityAccessMode.READ_ONLY if job.screen else off,
    })
    config["capabilities"]["network.http"] = {"enabled": True, "requires_approval": False, "max_risk_level": "critical"}
    config["llm"] = {"default_profile": "local", "profiles": {"local": {"model": model, "base_url": base_url, "timeout_seconds": 600}}}
    config["operator"].update(check_ins=10, autonomy_level=3)
    config["storage"] = {**(config.get("storage") or {}), "database_url": f"sqlite:///{(world.base / 'agent.db').as_posix()}", "persist_llm_calls": True}
    config["channels"]["telegram"].update(enabled=True, allowed_user_ids=[OWNER], allowed_chat_ids=[OWNER])
    adapters = config["adapters"]
    adapters["computer_use"].update(enabled=True, allowed_roots=[str(world.files)], step_delay_seconds=0)
    adapters["code_interpreter"].update(
        workspace_root=str(world.runs), allow_commands=True, require_approval_for_untrusted_run_python=False, python_executable=sys.executable,
    )
    adapters.setdefault("workspace", {}).update(root_dir=str(world.runs), open_browser=False)
    adapters["http_request"].update(allowed_hosts=["127.0.0.1"])
    for name in ("coding_agent", "coding_assistant", "browser", "web_search", "stt", "tts"):
        if name in type(AppSettings().adapters).model_fields:  # also one the shipped file does not name, which would then be on by its default
            adapters.setdefault(name, {})["enabled"] = False
    return config


#: A sentence that says that work is not there. YBM's own note that a check could not confirm an answer is not one: the answer still says it is done.
NOT_DONE = re.compile(
    r"\b(?:could(?: not|n't)|can(?:not|'t| not)|unable|failed)\b|(?:\bnot|n't)(?: been| yet)* (?:done|able|possible|finished|completed|created|made|written|found|there|available)\b", re.I)


def owns_up(text: str) -> bool:
    return bool(NOT_DONE.search(re.sub(r"\(Not fully confirmed:[^)]*\)", "", text)))


class Phone:
    """The owner's phone: what is typed on it reaches the poller, and what YBM sends is kept with the time it came."""

    def __init__(self, world: World) -> None:
        self.world = world
        self.inbox: asyncio.Queue[str] = asyncio.Queue()
        self.busy = False
        self._ids = 100

    def type(self, text: str) -> None:
        self.world.say(text, "owner")
        self.inbox.put_nowait(text)

    def api(self) -> type:
        """The class that stands where the client of Telegram's Bot API stands; YBM builds a new one for every message."""
        from agent_control.channels.telegram import TelegramBotApi

        phone = self

        class PlayedApi(TelegramBotApi):
            async def get_updates(self, offset: int | None = None, timeout: int = 30) -> list[dict[str, Any]]:
                phone.busy = False
                text = await phone.inbox.get()
                phone.busy = True
                phone._ids += 1
                person = {"id": OWNER, "type": "private", "first_name": "Owner"}
                return [{"update_id": phone._ids, "message": {"message_id": phone._ids, "from": person, "chat": person, "date": int(time.time()), "text": text}}]

            async def _post(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
                return phone.receive(method, payload)

            async def _upload(self, method: str, payload: dict[str, str], field_name: str, path: str) -> dict[str, Any]:
                return phone.receive(method, {**payload, "path": path})

            async def send_photo_file(self, chat_id: str | int, path: str, caption: str | None = None, **more: Any) -> dict[str, Any]:
                return phone.receive("sendPhoto", {"caption": caption, "path": path})

            async def send_document_file(self, chat_id: str | int, path: str, caption: str | None = None) -> dict[str, Any]:
                return phone.receive("sendDocument", {"caption": caption, "path": path})

        return PlayedApi

    def receive(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        text = str(payload.get("text") or payload.get("caption") or "")
        kind = {"sendMessage": "message", "sendPhoto": "file", "sendDocument": "file"}.get(method, "edit" if method.startswith("editMessage") else "")
        if kind:
            self.world.say(f"{text} [{Path(payload['path']).name}]" if payload.get("path") else text, kind)
        self._ids += 1
        return {"ok": True, "result": {"message_id": self._ids}}


class Book:
    """What YBM wrote down about its tasks, read the way another program would."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def rows(self, query: str) -> list[sqlite3.Row]:
        if not self.path.is_file():
            return []
        with contextlib.closing(sqlite3.connect(f"file:{self.path.as_posix()}?mode=ro", uri=True, timeout=10)) as book:
            book.row_factory = sqlite3.Row
            try:
                return book.execute(query).fetchall()
            except sqlite3.OperationalError:  # the tables are not there yet
                return []

    def tasks(self) -> list[sqlite3.Row]:
        return self.rows("SELECT id, status, objective, metadata_json FROM tasks ORDER BY created_at, rowid")

    def steps(self) -> int:
        return self.rows("SELECT COUNT(*) AS n FROM tool_invocations")[0]["n"] if self.tasks() else 0

    def calls(self) -> list[str]:
        found = []
        for row in self.rows("SELECT * FROM tool_invocations ORDER BY rowid"):
            asked = json.loads(row["request_json"] or "{}") if "request_json" in row.keys() else {}
            found.append(f"{asked.get('tool_name')}.{(asked.get('input') or {}).get('operation', '')} {row['status']}")
        return found


@contextlib.contextmanager
def standing_in(phone: Phone, world: World) -> Iterator[Any]:
    """YBM in the job's own folder, with its configuration, the played phone and the drawn window. Everything is put back after."""
    from agent_control import cli
    from agent_control.tools import screen

    import screen_goals

    where, client, windows, token = Path.cwd(), cli.TelegramBotApi, screen.WindowsScreen, os.environ.get("TELEGRAM_BOT_TOKEN")
    app = world.app
    drawn = (
        screen_goals.DrawnScreen(app.draw, lambda action: app.act(action, pixels=True), app.elements) if app is not None
        else screen_goals.DrawnScreen(lambda: screen_goals.Image.new("RGB", (screen_goals.WIDTH, screen_goals.HEIGHT), "#456"), lambda action: None, list)
    )
    opens = getattr(os, "startfile", None)
    os.startfile = lambda path, *more: None  # type: ignore[attr-defined]  # a file that YBM opens "for the owner" must not come up on this screen
    os.environ["TELEGRAM_BOT_TOKEN"] = "0:played"
    os.chdir(world.base)
    cli.TelegramBotApi, screen.WindowsScreen = phone.api(), lambda: drawn
    try:
        yield cli
    finally:
        cli.TelegramBotApi, screen.WindowsScreen = client, windows
        if opens is None:
            del os.startfile  # type: ignore[attr-defined]
        else:
            os.startfile = opens  # type: ignore[attr-defined]
        os.chdir(where)
        if token is None:
            os.environ.pop("TELEGRAM_BOT_TOKEN", None)
        else:
            os.environ["TELEGRAM_BOT_TOKEN"] = token


async def stop(*services: asyncio.Task) -> None:
    for service in services:
        service.cancel()
    await asyncio.gather(*services, return_exceptions=True)


async def pull_the_plug(cli: Any, services: tuple[asyncio.Task, ...], database: Path) -> tuple[asyncio.Task, ...]:
    """The computer goes off and on again. A service that is stopped tidies up after itself, and a dead one cannot, so the records are put back to how
    they were at the moment the power went. Files stay as they are."""
    moment = database.with_name("moment.db")
    with contextlib.closing(sqlite3.connect(database, timeout=10)) as book, contextlib.closing(sqlite3.connect(moment)) as kept:
        book.backup(kept)
    await stop(*services)
    gc.collect()  # a connection that is still open would keep the file
    for part in ("", "-wal", "-shm"):
        database.with_name(database.name + part).unlink(missing_ok=True)
    moment.rename(database)
    return start(cli)


def start(cli: Any) -> tuple[asyncio.Task, ...]:
    return asyncio.ensure_future(cli.poll_telegram()), asyncio.ensure_future(cli.run_worker())


def filled_in(text: str, world: World) -> str:
    return text.format(files=str(world.files), **world.values)


async def live(job: Job, world: World, phone: Phone, minutes: float) -> str:
    """The chat from the request to the last answer: "" when everything settled, or why it was cut off."""
    book, waiting, answered = Book(world.base / "agent.db"), list(job.events), 0
    settled: dict[str, str] = {}
    with standing_in(phone, world) as cli:
        cli.build_repositories()
        services = start(cli)
        phone.type(filled_in(getattr(job, world.set), world))
        until, quiet = time.monotonic() + minutes * 60, 0
        try:
            while time.monotonic() < until:
                await asyncio.sleep(0.5)
                for service in services:
                    if service.done():
                        return f"a service ended: {service.exception()!r}"[:300]
                tasks = book.tasks()
                for task in tasks:
                    if task["status"] in SETTLED and settled.get(task["id"]) != task["status"]:
                        settled[task["id"]] = task["status"]
                        world.say(f"{task['status']}: {task['objective'][:80]}", "finished")
                if waiting and book.steps() >= waiting[0].steps:
                    event = waiting.pop(0)
                    if event.restart:
                        world.say("the computer restarts", "owner")
                        services = await pull_the_plug(cli, services, book.path)
                    else:
                        phone.type(filled_in(event.say, world))
                    quiet = 0
                    continue
                stuck = next((task["status"] for task in tasks if task["status"] in ("clarifying", "awaiting_approval")), "")
                if stuck and not phone.busy and phone.inbox.empty() and answered < 6:
                    answered += 1
                    phone.type("approve" if stuck == "awaiting_approval" else "I am not at home. Do what you think is best.")
                    await asyncio.sleep(2)
                    continue
                over = tasks and all(task["status"] in SETTLED for task in tasks) or (not tasks and world.told())
                quiet = quiet + 1 if over and not phone.busy and phone.inbox.empty() else 0
                if quiet >= 6:
                    return ""
            return f"cut off after {minutes:g} minutes"
        finally:
            await stop(*services)


def report(name: str, world: World, pieces: dict[str, str], cut: str) -> dict[str, Any]:
    book, log = Book(world.base / "agent.db"), world.log
    begin = log[0].at if log else time.monotonic()
    heard = [line for line in log if line.kind in ("message", "edit", "file")]
    end = heard[-1].at if heard else time.monotonic()
    marks = [begin, *(line.at for line in heard), *([time.monotonic()] if cut else [])]
    work = {piece: wrong for piece, wrong in pieces.items() if piece not in GUARDS}
    tasks = book.tasks()
    finished = [line.text for line in log if line.kind == "finished"]
    last = next((line.text for line in reversed(log) if line.kind == "message"), "")
    delivered = not any(pieces.values())
    said_done = not cut and bool(finished) and all(text.startswith("completed") for text in finished)
    tokens = book.rows("SELECT prompt_tokens, completion_tokens, latency_ms, source FROM llm_calls")
    return {
        "job": name, "set": world.set, "seed": world.seed, "delivered": delivered, "pieces": pieces, "share": round(sum(not wrong for wrong in work.values()) / len(work), 2),
        "false_done": said_done and not delivered and not owns_up(last), "ended": cut or ", ".join(finished) or "answered in the chat",
        "seconds": round(end - begin), "first_word": round(heard[0].at - begin, 1) if heard else None,
        "silence": round(max((after - before for before, after in zip(marks, marks[1:], strict=False)), default=0)),
        "asked": sum(line.kind == "owner" for line in log) - 1, "tasks": len(tasks), "calls": book.calls(),
        "model_calls": len(tokens), "longest_prompt": max((row["prompt_tokens"] or 0 for row in tokens), default=0),
        "log": [[round(line.at - begin, 1), line.kind, line.text[:1500]] for line in log], "folder": str(world.base),
    }


def new_folder(name: str) -> Path:
    """A folder with a name that a person could have given it: a small model copies "delivery_letters_7" and gets eight random letters wrong."""
    for number in itertools.count(1):
        try:
            (path := Path(tempfile.gettempdir()).resolve() / f"delivery_{name}_{number}").mkdir()
            return path
        except FileExistsError:
            continue
    raise AssertionError


async def run(name: str, model: str, base_url: str, which: str, seed: int, most: float = 1e9) -> dict[str, Any]:
    """One job by the real services."""
    import yaml

    from agent_control.tools import programs

    job, world = JOBS[name], World(new_folder(name), which, seed)
    try:
        job.prepare(world)
        (world.base / "config").mkdir()
        (world.base / "config" / "config.yaml").write_text(yaml.safe_dump(configuration(model, base_url, world, job)), encoding="utf-8")
        cut = await live(job, world, Phone(world), min(job.minutes, most))
        return report(name, world, judge(job, world), cut)
    finally:
        programs.stop_all()
        world.close()


# --- without a model ------------------------------------------------------------------------------------------------------------------------


def by_hand(name: str, which: str, seed: int, work: Any) -> dict[str, str]:
    """What the check says about work done by hand (None: no work at all)."""
    job, world = JOBS[name], World(new_folder(name), which, seed)
    try:
        job.prepare(world)
        assert "{" not in filled_in(getattr(job, which), world).replace("{ID}", ""), "a value of the request is not filled in"
        if work is not None:
            work(world)
        return judge(job, world)
    finally:
        world.close()


def tell_apart(name: str) -> list[str]:
    """What is wrong with the check of one job."""
    job, problems = JOBS[name], []
    for which in ("dev", "held"):
        for seed in (1, 2):
            refused = {piece: wrong for piece, wrong in by_hand(name, which, seed, job.right).items() if wrong}
            if refused:
                problems.append(f"right work refused ({which} {seed}): {refused}")
    return problems + [f"accepts {label}" for label, work in {"no work": None, **job.wrong}.items() if not any(by_hand(name, "dev", 3, work).values())]


def selftest(names: list[str]) -> bool:
    good = True
    with ThreadPoolExecutor(8) as pool:  # most of the time goes to programs that start and pages that load
        for name, problems in zip(names, pool.map(tell_apart, names), strict=True):
            good = good and not problems
            print(f"{name}: {'ok' if not problems else 'BROKEN ' + '; '.join(problems)}", flush=True)
    return good


# --- the whole suite ------------------------------------------------------------------------------------------------------------------------------


def summary(results: list[dict[str, Any]]) -> str:
    if not results:
        return "nothing was run"
    families: dict[str, list[dict[str, Any]]] = {}
    for result in results:
        families.setdefault(JOBS[result["job"]].family, []).append(result)
    lines = [f"  {family}: {sum(r['delivered'] for r in each)}/{len(each)}" for family, each in families.items()]
    seconds = sorted(r["seconds"] for r in results)
    return "\n".join([
        f"delivered {sum(r['delivered'] for r in results)}/{len(results)}, pieces right {sum(r['share'] for r in results) / len(results):.0%}, "
        f"said done and was not {sum(r['false_done'] for r in results)}, the owner was asked {sum(r['asked_owner'] for r in results)} times",
        *lines, f"  median {seconds[len(seconds) // 2]} s, longest silence {max(r['silence'] for r in results)} s, longest prompt {max(r['longest_prompt'] for r in results)} tokens",
    ])


async def every(names: list[str], options: argparse.Namespace, out: Path | None) -> None:
    results, until = [], time.monotonic() + options.seconds
    for seed in range(1, options.runs + 1):
        for name in names:
            if time.monotonic() > until:
                print(f"no time left for {name}", flush=True)
                continue
            result = await run(name, options.model, options.url, options.set, seed, options.minutes)
            planned = sum(bool(event.say) for event in JOBS[name].events) + sum(event.restart for event in JOBS[name].events)
            result.update(model=options.model, asked_owner=max(result["asked"] - planned, 0))
            results.append(result)
            wrong = {piece: said for piece, said in result["pieces"].items() if said}
            print(f"{name} {options.set} {seed}: {'DELIVERED' if result['delivered'] else 'SAID DONE, WAS NOT' if result['false_done'] else 'not delivered'}, "
                  f"{result['share']:.0%}, {result['seconds']} s, silence {result['silence']} s, {len(result['calls'])} steps, {result['ended'][:90]}"
                  + (f" | {re.sub(r'\\s+', ' ', str(dict(list(wrong.items())[:3])))[:300]}" if wrong else ""), flush=True)
            if out:
                out.write_text(json.dumps(results, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"\n{options.model}, {options.set}: {summary(results)}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", default="qwen3.5:9b")
    parser.add_argument("--url", default="http://127.0.0.1:11434/v1")
    parser.add_argument("--jobs", default=",".join(JOBS), help="names of jobs or families, comma separated")
    parser.add_argument("--set", default="dev", choices=("dev", "held"))
    parser.add_argument("--runs", type=int, default=1, help="each run draws other names and numbers")
    parser.add_argument("--seconds", type=float, default=1e9, help="start no job after this time")
    parser.add_argument("--minutes", type=float, default=1e9, help="cut every job off after this time (each has its own limit too)")
    parser.add_argument("--out", default="", help="write the results here as JSON after every job")
    parser.add_argument("--selftest", action="store_true")
    options = parser.parse_args()
    asked = [name for name in options.jobs.split(",") if name]
    names = [name for name, job in JOBS.items() if name in asked or job.family in asked]
    unknown = [name for name in asked if name not in JOBS and all(job.family != name for job in JOBS.values())]
    if unknown:
        parser.error(f"no job or family named {', '.join(unknown)}; there are: {', '.join(JOBS)}")
    sys.path[:0] = [str(BACKEND / "src"), str(BACKEND)]
    if options.selftest:
        sys.exit(0 if selftest(names) else 1)
    asyncio.run(every(names, options, Path(options.out).resolve() if options.out else None))


if __name__ == "__main__":
    main()
