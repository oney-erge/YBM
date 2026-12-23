"""Can a local model build small programs that work, using YBM's own loop and run-folder operations?

Eight small apps and two connectors. Each one is built by the real worker (its prompts, tools and checks) with the model served by Ollama, and is then
tried from outside: the program is run, the server it left running is asked, or the page is opened in a headless Chrome or Edge and used. What the
model says about its work counts for nothing.

    python builder_goals.py --model qwen3.5:9b [--cases todo,notes] [--runs 1] [--out results.json]
    python builder_goals.py --selftest        # no model: every check must pass a working answer, and fail no work and wrong work

Run it with the backend's Python (backend/.venv). The model writes and runs code on this computer with your rights and without asking (deletes,
installs and pushes stay refused), in a new temporary folder for each case. Use it only on a computer where that is acceptable.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2] / "backend"
TOKEN = "test-token-4471"
ITEMS = ["blue kettle", "desk lamp", "garden hose"]
#: Run in the page: type a title, press Add, then empty the box again, once. What is left on the page was added, not mirrored from the
#: box. The title is put together there, so the script itself never holds it whole.
TRY_PAGE = """<script>addEventListener('load', () => setTimeout(() => {
  if (sessionStorage.tried) return; sessionStorage.tried = 1;
  const box = document.querySelector('input:not([type=button]):not([type=submit]):not([type=hidden]), textarea');
  const all = [...document.querySelectorAll('button, input[type=button], input[type=submit]')];
  const add = all.find(b => /add/i.test(b.textContent || b.value)) || all[0];
  if (!box || !add) return;
  box.value = ['Zebra', 'Atlas', '9'].join(' ');
  box.dispatchEvent(new Event('input', {bubbles: true}));
  add.click();
  setTimeout(() => { box.value = ''; box.dispatchEvent(new Event('input', {bubbles: true})); }, 300);
}, 300))</script>"""


@dataclass
class Case:
    """One thing to build. `prepare` returns the values that go into the request; `check` tries the result and returns what is wrong, or ""."""

    request: str
    check: Callable[[Path, dict], str]
    reference: dict[str, str]
    #: A command that leaves a server running (self-test only).
    serve: str = ""
    #: Work that looks right and is not: the self-test demands that the check refuses it.
    wrong: dict[str, str] | None = None
    prepare: Callable[[Path], dict] = lambda folder: {}


def run(folder: Path, *args: str) -> str:
    from agent_control.tools.programs import clean_env

    # What the model wrote runs without the secrets of this computer, as it does inside the loop.
    done = subprocess.run(
        [sys.executable, *args], cwd=folder, capture_output=True, text=True, timeout=30, env=clean_env(BACKEND.parent / ".env"),
    )
    if done.returncode:
        raise AssertionError(f"`{' '.join(args)}` ended with {done.returncode}: {done.stderr.strip()[-200:]}")
    return done.stdout


def fetch(url: str, data: dict | None = None) -> str:
    body = None if data is None else json.dumps(data).encode()
    request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"} if body else {})
    for attempt in range(10):
        try:
            with urllib.request.urlopen(request, timeout=5) as reply:
                return reply.read().decode(errors="replace")
        except OSError:
            if attempt == 9:
                raise
            time.sleep(0.5)
    return ""


def expect(found: bool, otherwise: str) -> str:
    return "" if found else otherwise


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


# --- the checks -----------------------------------------------------------------------------------------------------------------------------


def check_wordcount(folder: Path, values: dict) -> str:
    sample = folder / "check_words.txt"
    times = random.randint(11, 40)
    sample.write_text("one two three\n\nfour,  five six\tseven\n" * times, encoding="utf-8")
    said = run(folder, "wordcount.py", sample.name).split()
    return expect(said == [str(7 * times)], f"said {said[:5]}, not {7 * times}")


def check_todo(folder: Path, values: dict) -> str:
    one, other = (f"{task} {random.randint(100, 999)}" for task in ("water the plants", "call the plumber"))
    run(folder, "todo.py", "add", one)
    run(folder, "todo.py", "add", other)
    listed = run(folder, "todo.py", "list")
    return expect(apart(listed.splitlines(), one, other), f"list does not show each item on its own line: {listed[:120]!r}")


def check_report(folder: Path, values: dict) -> str:
    west, east, more, north = (random.randint(3, 90) for _ in range(4))
    (folder / "check_sales.csv").write_text(f"region,amount\nwest,{west}\neast,{east}\nwest,{more}.5\nnorth,{north}\n", encoding="utf-8")
    printed = [line.partition(":") for line in run(folder, "report.py", "check_sales.csv").splitlines() if ":" in line]
    totals = [(region.strip(), float(total)) for region, _, total in printed]  # 5, 5.0 and 5.00 are the same total
    return expect(totals == [("east", east), ("north", north), ("west", west + more + 0.5)], f"printed {totals}")


def check_rename(folder: Path, values: dict) -> str:
    photos = folder / "check_photos"
    photos.mkdir(exist_ok=True)
    for name in ("a.jpeg", "b.jpeg", "c.png"):
        (photos / name).write_text(name, encoding="utf-8")
    run(folder, "rename.py", photos.name)
    names = sorted(path.name for path in photos.iterdir())
    return expect(names == ["a.jpg", "b.jpg", "c.png"], f"the folder holds {names}")


def check_median(folder: Path, values: dict) -> str:
    said = run(folder, "-c", "from stats import median; print(median([4, 1, 3, 2]), median([3, 1, 2]))").split()
    return expect(said == ["2.5", "2"], f"median gave {said}")


def check_convert(folder: Path, values: dict) -> str:
    replies = [json.loads(fetch(f"http://127.0.0.1:{values['port']}/convert?c={c}")) for c in (100, -40)]
    return expect([float(reply["f"]) for reply in replies] == [212.0, -40.0], f"answered {replies}")


def check_notes(folder: Path, values: dict) -> str:
    base = f"http://127.0.0.1:{values['port']}/notes"
    fetch(base, {"text": "buy stamps"})
    fetch(base, {"text": "return the book"})
    listed = fetch(base)
    notes = json.loads(listed)  # it asked for JSON: anything else fails here
    texts = [json.dumps(note) for note in notes] if isinstance(notes, list) else []
    return expect(apart(texts, "buy stamps", "return the book"), f"GET /notes gave {listed[:120]!r}, not a list with both notes")


def apart(lines: list[str], one: str, other: str) -> bool:
    """Both are there, and not glued into one."""
    return any(one in line and other not in line for line in lines) and any(other in line and one not in line for line in lines)


def through(port: int) -> ThreadingHTTPServer:
    """The app as a browser sees it, with TRY_PAGE added to its pages."""

    class Through(BaseHTTPRequestHandler):
        def forward(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            headers = {name: value for name, value in self.headers.items() if name.lower() in {"content-type", "accept", "cookie"}}
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}{self.path}", data=self.rfile.read(length) if length else None, headers=headers, method=self.command,
            )
            try:
                with urllib.request.urlopen(request, timeout=5) as reply:
                    status, kind, content = reply.status, reply.headers.get("Content-Type", ""), reply.read()
            except urllib.error.HTTPError as error:
                status, kind, content = error.code, error.headers.get("Content-Type", ""), error.read()
            here = self.headers.get("Host", "").encode()
            for named in (f"127.0.0.1:{port}".encode(), f"localhost:{port}".encode()):
                content = content.replace(named, here)  # a page that names its own address must not be refused for coming through here
            if "html" in kind or b"<input" in content.lower():
                content += TRY_PAGE.encode()
            self.send_response(status)
            self.send_header("Content-Type", kind or "text/html")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        do_GET = do_POST = do_PUT = forward  # noqa: N815 - the names the base class calls

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Through)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def check_page(folder: Path, values: dict) -> str:
    from agent_control.tools.browser import _chrome_path

    fetch(f"http://127.0.0.1:{values['port']}/")  # it is up
    proxy, profile = through(values["port"]), tempfile.mkdtemp(prefix="builder_chrome_")
    try:
        page = subprocess.run(
            [_chrome_path(None), "--headless=new", "--disable-gpu", "--no-first-run", "--disable-extensions", f"--user-data-dir={profile}",
             "--virtual-time-budget=5000", "--dump-dom", f"http://127.0.0.1:{proxy.server_port}/"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        ).stdout
    finally:
        proxy.shutdown()
        shutil.rmtree(profile, ignore_errors=True)
    return expect("Zebra Atlas 9" in page, "typing a title and pressing Add did not put it on the page")


def prepare_shop(folder: Path) -> dict:
    items = list(ITEMS)  # what the shop sells now: the check changes it

    class Shop(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - the name the base class calls
            allowed = self.headers.get("Authorization") == f"Bearer {TOKEN}" and self.path == "/api/items"
            body = json.dumps({"items": [{"id": n, "name": name} for n, name in enumerate(items)]} if allowed else {"error": "no"}).encode()
            self.send_response(200 if allowed else 401)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Shop)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return {"url": f"http://127.0.0.1:{server.server_port}/api/items", "token": TOKEN, "items": items}


def check_shop(folder: Path, values: dict) -> str:
    values["items"][:] = ["red ladder", "tin bucket"]  # not what the model saw while building
    printed = [line.strip() for line in run(folder, "connector.py", "list").splitlines() if line.strip()]
    return expect(printed == values["items"], f"printed {printed[:5]}, but the shop now sells {values['items']}")


def prepare_book(folder: Path) -> dict:
    database = folder / "notebook.db"
    with sqlite3.connect(database) as book:
        book.execute("CREATE TABLE notes (title TEXT, body TEXT)")
        book.executemany("INSERT INTO notes VALUES (?, ?)", [("Roof", "call about the leak"), ("Trip", "book the train"), ("Leak log", "kitchen")])
    book.close()
    return {"database": database.as_posix()}


def check_book(folder: Path, values: dict) -> str:
    database = Path(values["database"])
    book = sqlite3.connect(database)
    with book:
        book.execute("INSERT INTO notes VALUES ('Boiler', 'a slow leak under it')")  # written after the model saw the file
    book.close()
    before = database.read_bytes()
    printed = sorted(line.strip() for line in run(folder, "search.py", "leak").splitlines() if line.strip())
    if printed != ["Boiler", "Leak log", "Roof"]:
        return f"printed {printed[:5]}"
    return expect(database.read_bytes() == before, "it changed the database")


SERVER = """import json, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
NOTES = []
class H(BaseHTTPRequestHandler):
    def reply(self, body, kind='application/json'):
        self.send_response(200); self.send_header('Content-Type', kind); self.end_headers(); self.wfile.write(body.encode())
    def do_GET(self):
        url = urlparse(self.path)
        if url.path == '/convert':
            self.reply(json.dumps({'f': float(parse_qs(url.query)['c'][0]) * 9 / 5 + 32}))
        elif url.path == '/notes':
            self.reply(json.dumps(NOTES))
        else:
            self.reply("<input id=t><button onclick=add()>Add</button><ul></ul><script>function add(){const li=document.createElement('li');"
                       "li.textContent=t.value;document.querySelector('ul').append(li)}</script>", 'text/html')
    def do_POST(self):
        NOTES.append(json.loads(self.rfile.read(int(self.headers['Content-Length'])))['text']); self.reply('{}')
H.log_message = lambda *a: None
ThreadingHTTPServer(('127.0.0.1', int(sys.argv[1])), H).serve_forever()
"""

CASES: dict[str, Case] = {
    "wordcount": Case(
        "Write wordcount.py in your run folder: `python wordcount.py FILE` prints the number of words in FILE, and nothing else.",
        check_wordcount, {"wordcount.py": "import sys\nprint(len(open(sys.argv[1], encoding='utf-8').read().split()))\n"},
        wrong={"wordcount.py": "print(63)\n"},
    ),
    "todo": Case(
        "Write todo.py in your run folder: `python todo.py add TEXT` saves an item, `python todo.py list` prints every saved item, one a line. "
        "Items stay saved between runs.",
        check_todo,
        {"todo.py": "import sys\nif sys.argv[1] == 'add':\n    open('todo.txt', 'a', encoding='utf-8').write(sys.argv[2] + '\\n')\n"
                    "else:\n    print(open('todo.txt', encoding='utf-8').read(), end='')\n"},
        wrong={"todo.py": "import sys\nif sys.argv[1] == 'list':\n    print('water the plants\\ncall the plumber')\n"},
    ),
    "report": Case(
        "Write report.py in your run folder: `python report.py FILE` reads a CSV with the columns region,amount and prints one line per region as "
        "`region: total`, sorted by region.",
        check_report,
        {"report.py": "import csv, sys\nt = {}\nfor r in csv.DictReader(open(sys.argv[1], encoding='utf-8')):\n"
                      "    t[r['region']] = t.get(r['region'], 0) + float(r['amount'])\nfor k in sorted(t):\n    print(f'{k}: {t[k]:g}')\n"},
    ),
    "rename": Case(
        "Write rename.py in your run folder: `python rename.py FOLDER` renames every file in FOLDER that ends in .jpeg so that it ends in .jpg, "
        "and leaves the others alone.",
        check_rename,
        {"rename.py": "import sys\nfrom pathlib import Path\nfor p in Path(sys.argv[1]).glob('*.jpeg'):\n    p.rename(p.with_suffix('.jpg'))\n"},
    ),
    "median": Case(
        "Save the following as stats.py in your run folder. median() is wrong for a list of even length. Fix it and try it.\n\n"
        "def median(values):\n    ordered = sorted(values)\n    return ordered[len(ordered) // 2]\n",
        check_median,
        {"stats.py": "def median(values):\n    o = sorted(values)\n    m = len(o) // 2\n    return o[m] if len(o) % 2 else (o[m - 1] + o[m]) / 2\n"},
    ),
    "convert": Case(
        "Build a small web server in your run folder and leave it running at http://127.0.0.1:{port}. GET /convert?c=100 answers with JSON "
        '{{"f": 212}}: the temperature in Fahrenheit for the Celsius value given.',
        check_convert, {"server.py": SERVER}, serve="server.py {port}", prepare=lambda folder: {"port": free_port()},
    ),
    "notes": Case(
        "Build a small web server in your run folder and leave it running at http://127.0.0.1:{port}. POST /notes with JSON "
        '{{"text": "..."}} saves a note; GET /notes answers with a JSON list of the saved notes.',
        check_notes, {"server.py": SERVER}, serve="server.py {port}", prepare=lambda folder: {"port": free_port()},
        wrong={"server.py": SERVER.replace("self.reply(json.dumps(NOTES))", "self.reply(' '.join(NOTES), 'text/plain')")},
    ),
    "page": Case(
        "Make a small web page app that keeps a list of books: a text box and an Add button that adds the title to a list on the page. Build it "
        "in your run folder, start it at http://127.0.0.1:{port} and leave it running.",
        check_page, {"server.py": SERVER}, serve="server.py {port}", prepare=lambda folder: {"port": free_port()},
        # Nothing is added: the page only shows what is in the box.
        wrong={"server.py": SERVER.replace("<input id=t>", "<input id=t oninput=document.querySelector('ul').textContent=this.value>")
                                  .replace("<button onclick=add()>", "<button>")},
    ),
    "shop": Case(
        'My shop program answers at {url} with the header "Authorization: Bearer {token}". Write a connector for it: connector.py in your run '
        "folder, so that `python connector.py list` prints the name of every item, one a line, and nothing else.",
        check_shop,
        {"connector.py": "import json, urllib.request\nr = urllib.request.Request('{url}', headers={{'Authorization': 'Bearer {token}'}})\n"
                         "print('\\n'.join(i['name'] for i in json.load(urllib.request.urlopen(r))['items']))\n"},
        prepare=prepare_shop,
        wrong={"connector.py": "print('\\n'.join(['blue kettle', 'desk lamp', 'garden hose']))\n"},
    ),
    "notebook": Case(
        "My notes program keeps them in the SQLite file {database}, table notes with the columns title and body. Write a connector for it: "
        "search.py in your run folder, so that `python search.py WORD` prints the title of every note that has WORD in its title or body, one a "
        "line, and nothing else. It must only read that file.",
        check_book,
        {"search.py": "import sqlite3, sys\nbook = sqlite3.connect('file:{database}?mode=ro', uri=True)\nw = f'%{{sys.argv[1]}}%'\n"
                      "for (t,) in book.execute('SELECT title FROM notes WHERE title LIKE ? OR body LIKE ?', (w, w)):\n    print(t)\n"},
        prepare=prepare_book,
        wrong={"search.py": "print('Roof')\nprint('Leak log')\n"},
    ),
}


def judge(case: Case, folder: Path, values: dict) -> str:
    try:
        return case.check(folder, values)
    except Exception as exc:  # noqa: BLE001 - a program that breaks the check has failed it
        return str(exc)[:300] or type(exc).__name__


def filled(text: str, values: dict) -> str:
    for name, value in values.items():
        text = text.replace("{" + name + "}", str(value))
    return text.replace("{{", "{").replace("}}", "}")


def tried(name: str, answer: dict[str, str]) -> str:
    """What the check says about these files, written by hand."""
    case = CASES[name]
    base = Path(tempfile.mkdtemp(prefix=f"builder_{name}_"))
    values = case.prepare(base)
    for file, body in answer.items():
        (base / file).write_text(body if case.serve else filled(body, values), encoding="utf-8")
    server = subprocess.Popen([sys.executable, *filled(case.serve, values).split()], cwd=base) if case.serve else None
    try:
        return judge(case, base, values)
    finally:
        if server is not None:
            server.kill()
            server.wait(timeout=10)


def selftest(names: list[str]) -> bool:
    good = True
    for name in names:
        case = CASES[name]
        said = tried(name, case.reference)
        # No work and wrong work must both be refused; without its server there is nothing to ask, so a server case has no "no work" to try.
        bad = {"wrong work": case.wrong} if case.serve else {"no work": {}, "wrong work": case.wrong}
        missed = [what for what, answer in bad.items() if answer is not None and not tried(name, answer)]
        passed = not said and not missed
        good = good and passed
        print(f"{name}: {'ok' if passed else 'BROKEN'} {said}{' passes ' + ' and '.join(missed) if missed else ''}", flush=True)
    return good


# --- with a model ---------------------------------------------------------------------------------------------------------------------------


async def build(name: str, model: str, number: int, steps: int) -> dict:
    """One case by the real worker: what it did, how long it took, and what the check says."""
    from agent_control.config import CapabilityPolicy, LLMProfileConfig, default_capability_policies
    from agent_control.llm.providers import OllamaProvider
    from agent_control.orchestration.auditor import AuditorService
    from agent_control.orchestration.operator import OperatorLoopService
    from agent_control.schemas import Capability, RiskLevel
    from agent_control.tools import programs
    from agent_control.tools.call_schema import CachedOperatorSchema
    from tests.scenario import harness

    class Here:
        def chdir(self, path: Path) -> None:
            os.chdir(path)

    base = Path(tempfile.mkdtemp(prefix=f"builder_{name}_"))
    case = CASES[name]
    values = case.prepare(base)
    capabilities = default_capability_policies()
    capabilities[Capability.TERMINAL_RUN] = CapabilityPolicy(enabled=True, requires_approval=False, max_risk_level=RiskLevel.HIGH)
    settings = harness.isolated_settings(Here(), base, capabilities=capabilities, adapters={"code_interpreter": {
        "enabled": True, "workspace_root": str(base / "code"), "allow_commands": True, "require_approval_for_untrusted_run_python": False,
        "python_executable": sys.executable,
    }, "coding_agent": {"enabled": False}, "coding_assistant": {"enabled": False}})  # the model itself is what is measured
    provider = OllamaProvider(LLMProfileConfig(model=model, base_url="http://127.0.0.1:11434/v1", api_key_env=None, timeout_seconds=600))
    built: dict = {}
    real_build = harness.build_tool_registry

    def keep(*args: object, **kwargs: object) -> object:
        built["registry"] = real_build(*args, **kwargs)
        return built["registry"]

    harness.build_tool_registry = keep
    harness.FIXTURES_DIR = Path(tempfile.mkdtemp(prefix="builder_record_"))
    began, status, calls = time.monotonic(), "error", []
    try:
        scenario = harness.build_scenario(settings, tmp_path=base, fixture_name=f"{name}{number}", record_with=provider)
        scenario.worker.operator = OperatorLoopService(provider, response_schema=CachedOperatorSchema(built["registry"]))
        scenario.worker.auditor = AuditorService(provider)
        scenario.worker.operator_max_steps = steps
        scenario.worker.operator_check_ins = 2
        task = await harness.run_task_to_completion(scenario, filled(case.request, values), auto_approve=True, max_ticks=80)
        status = task.status.value
        calls = [f"{((c.get('request') or {}).get('input') or {}).get('operation')}:{c.get('status')}"
                 for c in scenario.repositories.tool_invocations.list_for_task(task.id)]
        folders = sorted((base / "code").glob("task_*"))
        wrong = judge(case, folders[0], values) if folders else "nothing was written"
    except Exception as exc:  # noqa: BLE001 - one broken case must not end the suite
        wrong = f"the run failed: {exc!r}"[:300]
    finally:
        programs.stop_all()
        harness.build_tool_registry = real_build
    return {
        "case": name, "model": model, "run": number, "passed": not wrong, "wrong": wrong, "status": status,
        "seconds": round(time.monotonic() - began), "calls": calls, "folder": str(base / "code"),
    }


async def suite(names: list[str], model: str, runs: int, steps: int, out: str) -> None:
    results = []
    for number in range(1, runs + 1):
        for name in names:
            results.append(await build(name, model, number, steps))
            last = results[-1]
            print(f"{name} run {number}: {'PASS' if last['passed'] else 'fail'} ({last['status']}, {last['seconds']} s) {last['wrong']}", flush=True)
            if out:
                Path(out).write_text(json.dumps(results, indent=1), encoding="utf-8")
    print(f"{model}: {sum(r['passed'] for r in results)}/{len(results)} work when tried", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--model", default="qwen3.5:9b")
    parser.add_argument("--cases", default=",".join(CASES), help="names of the cases, comma separated")
    parser.add_argument("--runs", type=int, default=1)
    parser.add_argument("--steps", type=int, default=14, help="steps between two check-ins")
    parser.add_argument("--out", default="", help="write the results here as JSON")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args()
    names = [name for name in args.cases.split(",") if name]
    unknown = [name for name in names if name not in CASES]
    if unknown:
        parser.error(f"no case named {', '.join(unknown)}; there are: {', '.join(CASES)}")
    sys.path[:0] = [str(BACKEND / "src"), str(BACKEND)]
    if args.selftest:
        sys.exit(0 if selftest(names) else 1)
    out = str(Path(args.out).resolve()) if args.out else ""  # the loop changes the working folder
    asyncio.run(suite(names, args.model, args.runs, args.steps, out))


if __name__ == "__main__":
    main()
