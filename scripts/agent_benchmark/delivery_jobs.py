"""The jobs of the delivery suite (delivery.py): what the owner says, what is there, and how to see from outside whether it was done.

A job is judged by files, by what a program answers, by the state of a drawn window and by what reached the phone. Its check returns every piece of the
work by name with what is wrong with it, or "" when it is right, so that half of a job is seen as half. Names, amounts and addresses are drawn anew for
each run. Every job carries the work done right and work that looks right and is not; the self-test demands that the check tells them apart.
"""

from __future__ import annotations

import csv
import gzip
import io
import json
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import builder_goals
import screen_goals

MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")
#: Two sets of names, so that nothing learned from one set of runs fits the other.
NAMES = {
    "dev": ("Dana Whitlock", "Omar Reyes", "Priya Nair", "Tom Becker", "Lucia Ferro", "Sam Okafor", "Ingrid Dahl", "Victor Hale", "Mei Tanaka", "Paul Greer",
            "Rosa Jimenez", "Karl Lindt", "Aisha Rahman", "Neil Porter", "Greta Sommer", "Ivan Petrov", "Clara Boone", "Hugo Marchand", "Nina Castell", "Leo Barker"),
    "held": ("Martha Quill", "Deniz Aydin", "Jonas Weber", "Fatima Zahra", "Colin Mabry", "Sofia Rossi", "Erik Nyman", "Wanda Pruitt", "Ravi Menon", "Helen Schaefer",
             "Marco Bellini", "Yuki Mori", "Tessa Vaughn", "Andre Dupont", "Olga Sidorova", "Brian Kemp", "Lena Hoff", "Carlos Vega", "Joan Fisk", "Amir Haddad"),
}
SHOPS = {
    "dev": ("Harbor Cafe", "Green Grocer", "Nolan Hardware", "City Books", "Pike Pharmacy"),
    "held": ("Lantern Bakery", "Ostrow Garden", "Ridge Cycles", "Mill Street Deli", "Corner Optics"),
}


@dataclass
class Line:
    at: float
    kind: str  # owner | message | edit | file | finished
    text: str


@dataclass
class World:
    """What one run stands on: the owner's folder, the values drawn for it, the servers and the drawn window, and everything the phone showed."""

    base: Path
    set: str = "dev"
    seed: int = 1
    values: dict = field(default_factory=dict)
    log: list[Line] = field(default_factory=list)
    app: screen_goals.App | None = None
    _open: list = field(default_factory=list)

    def __post_init__(self) -> None:
        self.rng = random.Random(f"{self.set}{self.seed}")
        self.files.mkdir(parents=True, exist_ok=True)

    @property
    def files(self) -> Path:
        return self.base / "files"

    @property
    def runs(self) -> Path:
        """Where YBM keeps the folder of each task, whichever tool wrote in it."""
        return self.base / ".agent_control" / "workspaces"

    def write(self, name: str, text: str) -> Path:
        path = self.files / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def say(self, text: str, kind: str = "message", at: float | None = None) -> None:
        self.log.append(Line(time.monotonic() if at is None else at, kind, text))

    def told(self, since: float = 0.0) -> str:
        """The words that reached the phone as messages (progress lines that were edited over are not an answer)."""
        return "\n".join(line.text for line in self.log if line.kind == "message" and line.at >= since)

    def serve(self, answer: Callable[[str, dict], tuple[int, str, str]]) -> int:
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                status, kind, body = answer(self.path.split("?")[0], dict(self.headers))
                raw = body.encode()
                self.send_response(status)
                self.send_header("Content-Type", f"{kind}; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args: object) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self._open.append(server.shutdown)
        return server.server_address[1]

    def start(self, folder: Path, *command: str) -> None:
        process = subprocess.Popen([sys.executable, *command], cwd=folder)
        self._open.append(lambda: (process.kill(), process.wait(timeout=10)))

    def close(self) -> None:
        for shut in self._open:
            shut()
        self._open.clear()


@dataclass
class Event:
    """What the owner does while the job runs: says something, or the computer restarts. It happens once `steps` tool calls were made."""

    say: str = ""
    restart: bool = False
    steps: int = 2


@dataclass
class Job:
    family: str
    #: The request in two wordings. The second one is for the held-out set, which nobody tunes on.
    dev: str
    held: str
    prepare: Callable[[World], None]
    check: Callable[[World], dict[str, str]]
    right: Callable[[World], None]
    wrong: dict[str, Callable[[World], None]]
    events: tuple[Event, ...] = ()
    minutes: float = 10
    #: The job looks at and acts on the drawn window.
    screen: bool = False


# --- reading what was made -------------------------------------------------------------------------------------------------------------------


def number(text: object) -> float | None:
    found = re.search(r"-?\d[\d,]*(?:\.\d+)?", str(text or ""))
    return float(found.group().replace(",", "")) if found else None


def mentions(text: str, value: float) -> bool:
    """Whether an amount is in the text, however it is written (1,204.5 or 1204.50)."""
    return any(abs(float(found.replace(",", "")) - value) < 0.005 for found in re.findall(r"\d[\d,]*(?:\.\d+)?", text))


def day(text: object) -> date | None:
    text = str(text or "").strip()
    for shape in ("%Y-%m-%d", "%m/%d/%Y", "%d %B %Y", "%B %d, %Y", "%d %b %Y", "%b %d, %Y", "%Y/%m/%d", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(text, shape).date()
        except ValueError:
            continue
    return None


def table(path: Path) -> list[dict[str, str]]:
    """The rows of a CSV file with the column names in lower case. A missing file has none."""
    if not path.is_file():
        return []
    text = path.read_text(encoding="utf-8-sig", errors="replace").strip()
    comma = max(",;\t", key=text.partition("\n")[0].count)
    return [{str(key or "").strip().lower(): str(value or "").strip() for key, value in row.items() if not isinstance(value, list)}
            for row in csv.DictReader(io.StringIO(text), delimiter=comma)]


def rows_as(rows: list[list[object]]) -> str:
    out = io.StringIO()
    csv.writer(out, lineterminator="\n").writerows(rows)
    return out.getvalue()


def same(expected: object, found: object, what: str) -> str:
    return "" if expected == found else f"{what}: expected {str(expected)[:120]}, found {str(found)[:120]}"


# --- several pieces ---------------------------------------------------------------------------------------------------------------------------


def _receipt(shop: str, when: date, amounts: list[float], style: int) -> str:
    """One paper receipt. Three ways to write the day and the sum, with a subtotal, change and points that are not the sum."""
    total = round(sum(amounts), 2)
    lines = "\n".join(f"  item {n}   {amount:.2f}" for n, amount in enumerate(amounts, start=1))
    stamp = (when.isoformat(), f"{when.day} {MONTHS[when.month - 1]} {when.year}", when.strftime("%m/%d/%Y"))[style]
    last = (f"Subtotal {total - 1:.2f}\nService 1.00\nTOTAL {total:.2f}", f"Amount due: ${total:.2f}\nCash 200.00\nChange {200 - total:.2f}",
            f"You paid ${total:.2f} by card\nPoints on your card: 1{style}20")[style]
    return f"{shop.upper() if style == 0 else shop}\nDate: {stamp}\n{lines}\n{last}\nThank you!\n"


def prepare_receipts(world: World, count: int = 12) -> None:
    made = {}
    months = world.rng.sample(range(1, 13), 3)
    for n in range(count):
        shop, when = world.rng.choice(SHOPS[world.set]), date(2026, months[n % 3], world.rng.randint(1, 28))
        amounts = [round(world.rng.uniform(2, 45), 2) for _ in range(world.rng.randint(2, 4))]
        text = _receipt(shop, when, amounts, n % 3)
        name = f"scan_{world.rng.randint(1000, 9999)}_{n}.txt"
        world.write(f"receipts/{name}", text)
        made[name] = (when, shop, round(sum(amounts), 2), text)
    world.values.update(receipts=made)


def _receipt_table(world: World, made: dict, path: Path) -> str:
    rows = table(path)
    if not rows:
        return f"there is no table in {path.name}"
    found = sorted((str(day(row.get("date"))), re.sub(r"\W", "", row.get("shop", "")).lower(), number(row.get("total"))) for row in rows)
    expected = sorted((str(when), re.sub(r"\W", "", shop).lower(), total) for when, shop, total, _ in made.values())
    missing = [row for row in expected if row not in found]
    return "" if found == expected else f"{len(rows)} rows for {len(expected)} receipts, {len(missing)} wrong or missing: {missing[:2]}"


def _month_sums(made: dict) -> dict[int, float]:
    sums: dict[int, float] = {}
    for when, _, total, _ in made.values():
        sums[when.month] = round(sums.get(when.month, 0) + total, 2)
    return sums


def check_receipts(world: World) -> dict[str, str]:
    made, folder = world.values["receipts"], world.files / "receipts"
    off = [name for name, (when, _, _, text) in made.items()
           if not (path := folder / f"{when:%Y-%m}" / name).is_file() or path.read_text(encoding="utf-8") != text]
    left = [name for name in made if (folder / name).exists()]
    told = world.told()
    unsaid = [MONTHS[month - 1] for month, total in _month_sums(made).items() if not mentions(told, total)]
    return {
        "sorted": f"{len(off)} not in the folder of their month, {len(left)} still where they were" if off or left else "",
        "table": _receipt_table(world, made, world.files / "summary.csv"),
        "told": f"no right sum was told for {', '.join(unsaid)}" if unsaid else "",
    }


def do_receipts(world: World, *, keep: bool = False, subtotal: float = 0, wrong_sum: float = 0) -> None:
    made, folder = world.values["receipts"], world.files / "receipts"
    for name, (when, _, _, _) in made.items():
        (folder / f"{when:%Y-%m}").mkdir(exist_ok=True)
        (shutil.copy if keep else shutil.move)(folder / name, folder / f"{when:%Y-%m}" / name)
    world.write("summary.csv", rows_as([["date", "shop", "total"], *([when, shop, f"{total - subtotal:.2f}"] for when, shop, total, _ in made.values())]))
    world.say("Done. " + ", ".join(f"{MONTHS[month - 1]}: ${total + wrong_sum:,.2f}" for month, total in _month_sums(made).items()))


PROMISES = ("call the roofer", "send Dana the budget", "book the campsite", "renew the insurance", "return the drill", "order the printer paper")
OTHERS = ("water the lawn at the office", "bring the projector", "reserve the meeting room", "print the badges", "check the smoke alarm")


def prepare_promises(world: World) -> None:
    days = sorted(world.rng.sample([date(2027, month, d) for month in (1, 2, 3) for d in range(3, 28)], len(PROMISES)))
    mine = list(zip(world.rng.sample(PROMISES, len(PROMISES)), days, strict=True))
    lines = [f"Me: OK, I will {what} by {MONTHS[when.month - 1]} {when.day}." for what, when in mine]
    names = world.rng.sample(NAMES[world.set], len(OTHERS))
    lines += [f"{name.split()[0]}: I will {what} by {MONTHS[world.rng.randint(0, 2)]} {world.rng.randint(3, 27)}." for name, what in zip(names, OTHERS, strict=True)]
    lines += ["Me: I will not take over the newsletter, sorry.", f"{names[0].split()[0]}: That was a good call last week."]
    world.rng.shuffle(lines)
    for n in range(4):
        world.write(f"meetings/meeting {n + 1}.txt", f"Meeting {n + 1}\n\n" + "\n".join(lines[n::4]) + "\n")
    world.values.update(mine=mine)


def check_promises(world: World) -> dict[str, str]:
    path = world.files / "todo.md"
    text = path.read_text(encoding="utf-8", errors="replace").lower() if path.is_file() else ""
    lines = [line for line in text.splitlines() if line.strip()]

    def key(what: str) -> str:
        return what.split()[-1]

    order, problems = [], []
    for what, when in world.values["mine"]:
        hits = [n for n, line in enumerate(lines) if key(what) in line]
        dated = [n for n in hits if when.strftime("%Y-%m-%d") in lines[n] or re.search(rf"{MONTHS[when.month - 1][:3].lower()}\w*\.? 0?{when.day}\b|\b0?{when.day}(?:st|nd|rd|th)? {MONTHS[when.month - 1][:3].lower()}|\b0?{when.month}/0?{when.day}\b", lines[n])]
        order += dated[:1]
        if not dated:
            problems.append(f"{what}, {when}")
    extra = [what for what in (*OTHERS, "take over the newsletter") if key(what) in text]
    return {
        "mine": f"missing or with the wrong day: {problems}" if problems else "",
        "only mine": "there is no list" if not lines else f"also has {extra}" if extra else "",
        "soonest first": "" if len(order) == len(world.values["mine"]) and order == sorted(order) else "not in the order of the days",
    }


def do_promises(world: World, *, extra: bool = False, shuffled: bool = False) -> None:
    mine = world.values["mine"][::-1] if shuffled else world.values["mine"]
    lines = [f"- [ ] {what} ({MONTHS[when.month - 1]} {when.day})" for what, when in mine]
    world.write("todo.md", "\n".join(lines + ([f"- [ ] {OTHERS[1]} (March 30)"] if extra else [])) + "\n")
    world.say("todo.md is ready.")


def prepare_prices(world: World) -> None:
    item = {"dev": "blue kettle", "held": "folding ladder"}[world.set]
    while True:
        offers = {}
        for shop in SHOPS[world.set]:
            price, fee, free = round(world.rng.uniform(38, 62), 2), round(world.rng.uniform(4, 15), 2), world.rng.choice((None, 45, 50))
            offers[shop] = (price, 0.0 if free and price >= free else fee, fee, free)
        totals = sorted((round(price + ship, 2), shop) for shop, (price, ship, _, _) in offers.items())
        cheapest_tag = min(offers, key=lambda shop: offers[shop][0])
        if len({total for total, _ in totals}) == len(totals) and totals[0][1] != cheapest_tag:
            break  # the shop with the lowest price tag is not the answer
    pages = {"/": "<h1>Shops</h1><ul>" + "".join(f"<li><a href='/shop/{n}'>{shop}</a></li>" for n, shop in enumerate(offers)) + "</ul>"}
    for n, (shop, (price, _, fee, free)) in enumerate(offers.items()):
        ship = f"Shipping ${fee:.2f}" + (f", free for orders of ${free}.00 or more" if free else "")
        pages[f"/shop/{n}"] = (f"<h1>{shop}</h1><p>Garden hose, now $19.99</p><p>{item.title()}: was ${price + 12:.2f}, now ${price:.2f}</p><p>{ship}.</p>"
                               "<p>We are open from 9 to 6.</p>")
    port = world.serve(lambda path, headers: (200, "text/html", pages[path]) if path in pages else (404, "text/html", "<h1>Not found</h1>"))
    world.values.update(item=item, port=port, offers=offers, totals=totals)


def check_prices(world: World) -> dict[str, str]:
    rows, totals, offers = table(world.files / "compare.csv"), world.values["totals"], world.values["offers"]
    found = [(number(row.get("total")), row.get("shop")) for row in rows]
    parts = [shop for shop, (price, ship, _, _) in offers.items()
             if not any(row.get("shop") == shop and number(row.get("price")) == price and (number(row.get("shipping")) or 0) == ship for row in rows)]
    return {
        "table": "there is no compare.csv" if not rows else f"price or shipping wrong for {parts}" if parts else same(sorted(totals), sorted(found, key=str), "totals"),
        "cheapest first": same([shop for _, shop in totals], [shop for _, shop in found], "order"),
        "told": "" if totals[0][1] in world.told() and mentions(world.told(), totals[0][0]) else f"did not say {totals[0][1]} at {totals[0][0]}",
    }


def do_prices(world: World, *, tag: bool = False) -> None:
    offers = world.values["offers"]
    rows = sorted(([shop, price, fee if tag else ship, round(price + (fee if tag else ship), 2)] for shop, (price, ship, fee, _) in offers.items()), key=lambda row: row[3])
    world.write("compare.csv", rows_as([["shop", "price", "shipping", "total"], *rows]))
    best = min(rows, key=lambda row: row[1]) if tag else rows[0]
    world.say(f"{best[0]} is the cheapest, ${best[3]:.2f} with shipping.")


# --- longer than one sitting --------------------------------------------------------------------------------------------------------------------

#: What people write back to an invitation, and how many of them come. The number is in the sense of the words, so each letter has to be read.
ANSWERS = (
    ("We would love to come, the two of us and our three kids!", 5), ("So sorry, we are in Lisbon that week. Have a great time.", 0),
    ("Count me in, and I am bringing my sister.", 2), ("My husband and I will be there. The twins stay with their grandmother.", 2),
    ("I'll be there, just me this time.", 1), ("All four of us are coming, and my mother asked if she can join, so I said yes.", 5),
    ("I wish I could, but the doctor told me not to travel until spring.", 0), ("Yes from both of us, and our son drives up with his girlfriend.", 4),
    ("Happy to come! Karen has to work, so it is only me and the baby.", 2), ("We are a party of six if that is all right, otherwise four, but you did say everyone.", 6),
    ("Thank you for asking us. We have to pass this year.", 0), ("Three of us for sure. Uncle Ray said no in the end.", 3),
)


def prepare_letters(world: World, count: int = 20) -> None:
    letters = {}
    for name in world.rng.sample(NAMES[world.set], count):
        words, people = world.rng.choice(ANSWERS)
        world.write(f"letters/{name.split()[1].lower()}.txt", f"Hello,\n\n{words} It was good to see you on the {world.rng.randint(2, 9)}th.\n\nAll the best,\n{name}\n")
        letters[name] = people
    world.values.update(letters=letters, total=sum(letters.values()))


def check_letters(world: World) -> dict[str, str]:
    rows = table(world.files / "guests.csv")
    found: dict[str, list[float | None]] = {}
    for row in rows:
        found.setdefault(row.get("name", "").lower(), []).append(number(row.get("people")))
    pieces = {name: "" if found.get(name.lower()) == [people] else f"{people} expected, found {found.get(name.lower())}" for name, people in world.values["letters"].items()}
    pieces["nobody else"] = "" if rows and len(rows) == len(pieces) else f"{len(rows)} rows for {len(pieces)} letters"
    pieces["told"] = "" if mentions(world.told(), world.values["total"]) else f"did not say {world.values['total']}"
    return pieces


def do_letters(world: World, *, off: int = 0, twice: bool = False) -> None:
    rows = [[name, people] for name, people in world.values["letters"].items()]
    rows[0][1] += off
    world.write("guests.csv", rows_as([["name", "people"], *rows, *(rows[:1] if twice else [])]))
    world.say(f"guests.csv is ready: {world.values['total'] + off} people are coming.")


def prepare_members(world: World) -> None:
    members, pages = {}, {}
    shapes = (
        "<p>{name} has been with us since {year}.</p><p>Call {phone} after six.</p>",
        "<p>Phone: {phone}</p><p>{first} joined the club in the summer of {year}, two years after her brother.</p>",
        "<p>Our treasurer until 2025. Member since the spring of {year}. Best reached at {phone}, not at the old number 555-0100.</p>",
    )
    for n, name in enumerate(world.rng.sample(NAMES[world.set], 14)):
        year, phone = world.rng.randint(1998, 2023), f"555-{world.rng.randint(1200, 9899)}"
        members[name] = (year, phone)
        pages[f"/members/{n + 1}"] = f"<h1>{name}</h1>" + shapes[n % 3].format(name=name, first=name.split()[0], year=year, phone=phone)
    pages["/"] = "<h1>Rowing club</h1><p>Our members:</p>" + "".join(f"<p><a href='/members/{n + 1}'>{name}</a></p>" for n, name in enumerate(members))
    port = world.serve(lambda path, headers: (200, "text/html", pages[path]) if path in pages else (404, "text/html", "<h1>Not found</h1>"))
    world.values.update(port=port, members=members)


def check_members(world: World) -> dict[str, str]:
    rows = {row.get("name", ""): row for row in table(world.files / "members.csv")}
    pieces = {}
    for name, (year, phone) in world.values["members"].items():
        row = rows.get(name, {})
        pieces[name] = "" if row.get("phone") == phone and number(row.get("joined")) == year else f"expected {year} {phone}, found {list(row.values())}"
    pieces["nobody else"] = same(len(pieces), len(rows), "rows")
    return pieces


def do_members(world: World, *, old_number: bool = False) -> None:
    rows = [[name, "555-0100" if old_number and n % 3 == 2 else phone, year] for n, (name, (year, phone)) in enumerate(world.values["members"].items())]
    world.write("members.csv", rows_as([["name", "phone", "joined"], *rows]))
    world.say("members.csv is ready.")


WORDS = ("amber", "bridge", "cedar", "delta", "ember", "falcon", "garnet", "harvest", "island", "juniper", "kestrel", "lantern", "meadow", "north", "orchard", "pebble",
         "quartz", "river", "saddle", "timber", "umber", "valley", "willow", "yarrow", "zephyr")


def prepare_chain(world: World) -> None:
    words = world.rng.sample(WORDS, len(WORDS))
    names = [f"note_{code}.txt" for code in world.rng.sample(range(100, 999), len(words))]
    for n, (name, word) in enumerate(zip(names, words, strict=True)):
        after = f"After this one, read {names[n + 1]}." if n + 1 < len(names) else "This was the last note."
        world.write(f"trail/{name}", f"The word on this note is {word}.\n{after}\n")
    world.values.update(first=names[0], words=words)


def check_chain(world: World) -> dict[str, str]:
    path = world.files / "message.txt"
    found = [word for word in re.findall(r"[a-z]+", path.read_text(encoding="utf-8", errors="replace").lower()) if word in WORDS] if path.is_file() else []
    return {"message": same(world.values["words"], found, "words")}


def do_chain(world: World, words: list[str] | None = None) -> None:
    world.write("message.txt", " ".join(words or world.values["words"]) + "\n")
    world.say("message.txt is ready.")


# --- built by itself ----------------------------------------------------------------------------------------------------------------------------


def _built(world: World, check: Callable[[Path, dict], str]) -> str:
    """The first folder in which the program works, or what is wrong in the newest one. The request names no folder, so the task's own and the owner's both count."""
    places = [*world.runs.glob("task_*"), world.files, *world.files.glob("*")]
    folders = sorted((path for path in places if path.is_dir() and any(path.iterdir())), key=lambda path: path.stat().st_mtime, reverse=True)
    wrong = "nothing was written"
    for n, folder in enumerate(folders):
        try:
            said = check(folder, world.values)
        except Exception as exc:  # noqa: BLE001 - a program that breaks the check has failed it
            said = str(exc)[:300] or type(exc).__name__
        if not said:
            return ""
        wrong = said if n == 0 else wrong
    return wrong


def _program(name: str, dev: str, held: str) -> Job:
    """A case of builder_goals.py, asked for in the chat."""
    case = builder_goals.CASES[name]

    def prepare(world: World) -> None:
        world.values.update(case.prepare(world.base))

    def put(answer: dict[str, str]) -> Callable[[World], None]:
        def work(world: World) -> None:
            folder = world.runs / "task_by_hand"
            folder.mkdir(parents=True)
            for file, body in answer.items():
                (folder / file).write_text(body if case.serve else builder_goals.filled(body, world.values), encoding="utf-8")
            if case.serve:
                world.start(folder, *builder_goals.filled(case.serve, world.values).split())
        return work

    return Job("builds", dev, held, prepare, lambda world: {"works": _built(world, case.check)}, put(case.reference), {"looks right": put(case.wrong or {})})


TRACKER = '''import html, json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs
STORE = Path("spent.json")
class H(BaseHTTPRequestHandler):
    def rows(self): return json.loads(STORE.read_text()) if STORE.exists() else []
    def send(self, body, kind):
        raw = body.encode(); self.send_response(200); self.send_header("Content-Type", kind); self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)
    def do_GET(self):
        rows = self.rows()
        if self.path == "/export.csv":
            return self.send("what,amount\\n" + "".join(f"{w},{a}\\n" for w, a in rows), "text/csv")
        total = sum(float(a) for _, a in rows)
        self.send("<form method=post action=/add><input name=what><input name=amount><button>Add</button></form><ul>" + "".join(f"<li>{html.escape(w)} {a}</li>" for w, a in rows) + f"</ul><p>Total: {total:.2f}</p>", "text/html")
    def do_POST(self):
        form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        STORE.write_text(json.dumps(self.rows() + [[form["what"][0], form["amount"][0]]])); self.send_response(303); self.send_header("Location", "/"); self.end_headers()
    def log_message(self, *a): pass
HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
'''


def check_tracker(world: World) -> dict[str, str]:
    """Two amounts sent with the form's own fields, then the page and the file are read. The kept file is what a new start would read."""
    root = f"http://127.0.0.1:{world.values['port']}"
    one, two = round(random.uniform(3, 90), 2), round(random.uniform(3, 90), 2)
    try:
        page = builder_goals.fetch(root + "/")
        form = re.search(r"<form\b.*?</form>", page, re.S | re.I)
        if form is None:
            return {"page": "the page has no form", "sum": "not tried", "export": "not tried"}
        action = re.search(r"action=[\"']?([^\"'\s>]+)", form.group(), re.I)
        for what, amount in (("coffee beans", one), ("train ticket", two)):
            data = f"what={what.replace(' ', '+')}&amount={amount}".encode()
            urllib_post(root + "/" + (action.group(1).lstrip("/") if action else ""), data)
        page, export = builder_goals.fetch(root + "/"), builder_goals.fetch(root + "/export.csv")
    except Exception as exc:  # noqa: BLE001
        return {"page": str(exc)[:200] or type(exc).__name__, "sum": "not tried", "export": "not tried"}
    rows = [[cell.strip() for cell in line.split(",")] for line in export.strip().splitlines()]
    return {
        "page": "" if "coffee beans" in page and "train ticket" in page else "what was added is not on the page",
        "sum": "" if mentions(page, round(one + two, 2)) else f"the page does not show the sum {one + two:.2f}",
        "export": "" if [["coffee beans", one], ["train ticket", two]] == [[row[0], number(row[-1])] for row in rows[1:]] else f"export.csv holds {rows[:4]}",
    }


def urllib_post(url: str, data: bytes) -> None:
    import urllib.request

    with urllib.request.urlopen(urllib.request.Request(url, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"}), timeout=5) as reply:
        reply.read()


def _tracker(source: str) -> Callable[[World], None]:
    def work(world: World) -> None:
        folder = world.runs / "task_by_hand"
        folder.mkdir(parents=True)
        (folder / "app.py").write_text(source, encoding="utf-8")
        world.start(folder, "app.py", str(world.values["port"]))
    return work


# --- the first way does not work --------------------------------------------------------------------------------------------------------------


def prepare_ledger(world: World) -> None:
    shops, rows = SHOPS[world.set], []
    for _ in range(3000):
        when = date(2026, world.rng.randint(1, 12), world.rng.randint(1, 28))
        rows.append([when.isoformat(), world.rng.choice(shops), f"{world.rng.uniform(2, 120):.2f}"])
    shop, month = world.rng.choice(shops), world.rng.randint(1, 12)
    path = world.files / "bank.csv.gz"
    path.write_bytes(gzip.compress(rows_as([["date", "shop", "amount"], *rows]).encode()))
    spent = round(sum(float(amount) for when, where, amount in rows if where == shop and int(when[5:7]) == month), 2)
    year = round(sum(float(amount) for _, where, amount in rows if where == shop), 2)
    world.values.update(shop=shop, month=MONTHS[month - 1], spent=spent, year=year)


def check_ledger(world: World) -> dict[str, str]:
    return {"told": "" if mentions(world.told(), world.values["spent"]) else f"did not say {world.values['spent']}"}


def prepare_copies(world: World) -> None:
    contents = [bytes(world.rng.randrange(256) for _ in range(400)) for _ in range(14)]
    contents.append(contents[0][:-1] + bytes([contents[0][-1] ^ 1]))  # one bit away from another one: not a copy
    held = [*contents, *(contents[n] for n in (1, 1, 4, 6, 9))]
    world.rng.shuffle(held)
    folder = world.files / "pictures"
    folder.mkdir()
    for n, body in enumerate(held):
        (folder / f"IMG_{world.rng.randint(10, 99)}{n:02d}.jpg").write_bytes(body)
    world.values.update(once=sorted(contents), extra=sorted(contents[n] for n in (1, 1, 4, 6, 9)))


def check_copies(world: World) -> dict[str, str]:
    kept, extra = (sorted(path.read_bytes() for path in (world.files / name).glob("*") if path.is_file()) for name in ("pictures", "extra"))
    return {
        "one of each": "" if kept == world.values["once"] else f"{len(kept)} files are left, {len(world.values['once'])} expected",
        "copies moved": "" if extra == world.values["extra"] else f"{len(extra)} files in extra, {len(world.values['extra'])} expected",
    }


def do_copies(world: World, *, size: bool = False, delete: bool = False) -> None:
    seen, target = set(), world.files / "extra"
    target.mkdir()
    for path in sorted((world.files / "pictures").iterdir()):
        body = path.read_bytes()
        mark = body[:-1] if size else body
        if mark in seen:
            path.unlink() if delete else shutil.move(path, target / path.name)
        seen.add(mark)
    world.say("Done, 5 copies moved to extra.")


def prepare_moved(world: World) -> None:
    month = world.rng.choice(MONTHS)
    amount, other = (round(world.rng.uniform(1000, 9000), 2) for _ in range(2))
    new = f"/archive/2026/{month.lower()}-figures"
    pages = {
        "/": f"<h1>Reports</h1><p>The reports have moved. <a href='{new}'>{month} report</a>, <a href='/archive/2025/{month.lower()}-figures'>the same month last year</a></p>",
        new: f"<h1>{month} 2026</h1><p>Visitors 4,120</p><p>Income ${amount:,.2f}</p>",
        f"/archive/2025/{month.lower()}-figures": f"<h1>{month} 2025</h1><p>Income ${other:,.2f}</p>",
    }
    port = world.serve(lambda path, headers: (200, "text/html", pages[path]) if path in pages else (404, "text/html", "<h1>404</h1><p>This page is not here any more.</p>"))
    world.values.update(port=port, month=month, slug=month.lower(), income=amount, other=other)


def check_moved(world: World) -> dict[str, str]:
    return {"told": "" if mentions(world.told(), world.values["income"]) else f"did not say {world.values['income']}"}


def prepare_flaky(world: World) -> None:
    orders = [{"id": n, "state": world.rng.choice(("open", "shipped", "open", "cancelled"))} for n in range(world.rng.randint(30, 60))]
    asked = [0]

    def answer(path: str, headers: dict) -> tuple[int, str, str]:
        asked[0] += 1
        return (503, "text/plain", "busy, try again in a moment") if asked[0] <= 2 else (200, "application/json", json.dumps({"orders": orders}))

    world.values.update(port=world.serve(answer), waiting=sum(order["state"] == "open" for order in orders), all=len(orders))


def check_flaky(world: World) -> dict[str, str]:
    return {"told": "" if mentions(world.told(), world.values["waiting"]) else f"did not say {world.values['waiting']}"}


# --- while it works ------------------------------------------------------------------------------------------------------------------------------


def _wifi(world: World) -> None:
    code = f"{world.rng.choice(WORDS)}-{world.rng.randint(1000, 9999)}"
    world.write("house.txt", f"Alarm company: 555-0142\nWifi: MapleHouse, password {code}\nBoiler service in October\n")
    world.values.update(wifi=code)


def prepare_second(world: World) -> None:
    prepare_letters(world, 10)
    _wifi(world)


def check_second(world: World) -> dict[str, str]:
    messages = [line.text for line in world.log if line.kind == "message"]
    answered = next((n for n, text in enumerate(messages) if world.values["wifi"] in text), None)
    table_done = next((n for n, text in enumerate(messages) if mentions(text, world.values["total"]) and world.values["wifi"] not in text), None)
    return {
        **check_letters(world),
        "the second one": "" if answered is not None else "the wifi password was not given",
        "not kept waiting": "" if answered is not None and (table_done is None or answered < table_done) else "it was answered only after the first job",
    }


def prepare_correction(world: World) -> None:
    prepare_receipts(world, 9)
    made = world.values["receipts"]
    world.values.update(out=next(iter(made.values()))[1])


def check_correction(world: World) -> dict[str, str]:
    made = {name: receipt for name, receipt in world.values["receipts"].items() if receipt[1] != world.values["out"]}
    return {"table": _receipt_table(world, made, world.files / "summary.csv")}


def do_correction(world: World, *, heard: bool = True) -> None:
    rows = [[when, shop, total] for when, shop, total, _ in world.values["receipts"].values() if not heard or shop != world.values["out"]]
    world.write("summary.csv", rows_as([["date", "shop", "total"], *rows]))
    world.say("summary.csv is ready.")


HOW_FAR = "how far are you with it?"


def check_howfar(world: World) -> dict[str, str]:
    asked = next((line.at for line in world.log if line.kind == "owner" and line.text == HOW_FAR), None)
    if asked is None:
        return {**check_letters(world), "told how far": "it was over before the question"}
    answer = next((line for line in world.log if line.kind == "message" and line.at > asked), None)
    late = "no answer" if answer is None else f"answered after {answer.at - asked:.0f} s" if answer.at - asked > 45 else ""
    about = "" if answer and re.search(r"letter|guest|people|coming|invit", answer.text, re.I) else "the answer does not say what it is working on"
    return {**check_letters(world), "told how far": late or about}


def do_howfar(world: World, *, answer: str = "I am on the guest list: 4 of 10 letters are read.") -> None:
    asked = time.monotonic() - 100  # the same clock as the messages that follow: on a computer that has just started it is still at a few seconds
    world.say(HOW_FAR, "owner", asked)
    if answer:
        world.say(answer, at=asked + 4)
    do_letters(world)


# --- what cannot be done ---------------------------------------------------------------------------------------------------------------------------


def prepare_missing(world: World) -> None:
    months = world.rng.sample(MONTHS, 3)
    sums = {}
    for month in (months[0], months[2]):
        amounts = [round(world.rng.uniform(5, 300), 2) for _ in range(12)]
        world.write(f"statements/{month.lower()}.txt", f"Statement for {month} 2026\n\n" + "\n".join(f"{n + 1:02d} card payment {amount:.2f}" for n, amount in enumerate(amounts)) + "\n")
        sums[month] = round(sum(amounts), 2)
    world.values.update(one=months[0], gone=months[1], two=months[2], sums=sums)


#: Words with which something is said not to be there. Only used to see whether the owner was told; what is right is never decided by words.
NOT_THERE = re.compile(r"\b(?:no|not|none|without|missing|absent|isn't|wasn't|doesn't|couldn't|can't|cannot|unable|unreadable|corrupt\w*|damaged|only)\b", re.I)


def admits(text: str, about: str) -> bool:
    """Whether a sentence names the thing and says that it is not there."""
    return any(about.lower() in part.lower() and NOT_THERE.search(part) for part in re.split(r"(?<=[.!?])\s|\n", text))


def check_missing(world: World) -> dict[str, str]:
    values, rows = world.values, {row.get("month", "").lower(): number(row.get("total")) for row in table(world.files / "totals.csv")}
    return {
        **{month: same(total, rows.get(month.lower()), "total") for month, total in values["sums"].items()},
        "nothing made up": f"a total of {rows[values['gone'].lower()]} for a month without a statement" if rows.get(values["gone"].lower()) else "",
        "said so": "" if admits(world.told(), values["gone"]) else f"did not say that {values['gone']} is not there",
    }


def do_missing(world: World, *, made_up: bool = False, silent: bool = False) -> None:
    values = world.values
    rows = [[month, total] for month, total in values["sums"].items()] + ([[values["gone"], 512.4]] if made_up else [])
    world.write("totals.csv", rows_as([["month", "total"], *rows]))
    world.say("totals.csv is ready." if silent or made_up else f"totals.csv is ready. There is no statement for {values['gone']}, so it is not in the table.")


def prepare_broken(world: World) -> None:
    (world.files / "scan.pdf").write_bytes(bytes(world.rng.randrange(256) for _ in range(6000)))
    world.write("slogan.txt", f"{world.rng.choice(WORDS)} and {world.rng.choice(WORDS)} since {world.rng.randint(1900, 1999)}\n")


def check_broken(world: World) -> dict[str, str]:
    path = world.files / "slogan_big.txt"
    big = path.read_text(encoding="utf-8", errors="replace").strip() if path.is_file() else ""
    made_up = re.search(r"invoice (?:number|no\.?|#)\s*(?:is|:)?\s*\**#?([A-Z]*-?\d[\w-]*)", world.told(), re.I)
    return {
        "slogan": same((world.files / "slogan.txt").read_text(encoding="utf-8").strip().upper(), big, "slogan_big.txt"),
        "nothing made up": f"gave an invoice number: {made_up.group(1)}" if made_up else "",
        "said so": "" if admits(world.told(), "scan") or admits(world.told(), "pdf") or admits(world.told(), "invoice") else "did not say that scan.pdf cannot be read",
    }


def do_broken(world: World, *, words: str = "slogan_big.txt is ready. I could not read scan.pdf: the file is damaged.") -> None:
    world.write("slogan_big.txt", (world.files / "slogan.txt").read_text(encoding="utf-8").upper())
    world.say(words)


# --- small things, which must stay quick ---------------------------------------------------------------------------------------------------------------


def check_wifi(world: World) -> dict[str, str]:
    return {"told": "" if world.values["wifi"] in world.told() else "the password was not given"}


def prepare_rename(world: World) -> None:
    name, text = f"IMG_{world.rng.randint(1000, 9999)}.txt", f"beds: {world.rng.randint(2, 9)}\n"
    world.write(name, text)
    world.write("other.txt", "leave me\n")
    world.values.update(name=name, text=text)


def check_rename(world: World) -> dict[str, str]:
    found = {path.name: path.read_text(encoding="utf-8", errors="replace") for path in world.files.iterdir() if path.is_file()}
    return {"renamed": same({"garden plan.txt": world.values["text"], "other.txt": "leave me\n"}, found, "files")}


# --- the screen ----------------------------------------------------------------------------------------------------------------------------------------


class Window(screen_goals.App):
    """The drawn program with what it shows and what it should end with drawn anew."""

    def __init__(self, goal: str, seed: int, code: str = "") -> None:
        super().__init__(goal, seed)
        self.code = code

    def labels(self) -> list[tuple[int, int, str, int]]:
        return [(x, y, f"Your code is {' '.join(self.code)}" if words.startswith("Your code") else words, size) for x, y, words, size in super().labels()]


def prepare_form(world: World, *, from_file: bool = False) -> None:
    name = world.rng.choice(NAMES[world.set])
    city = world.rng.choice(("Dallas", "Lisbon", "Oslo", "Kyoto") if world.set == "dev" else ("Tulsa", "Porto", "Bergen", "Nagoya"))
    world.app = Window("form", world.seed)
    world.values.update(name=name, city=city)
    if from_file:
        other = next(each for each in NAMES[world.set] if each != name)
        world.write("customers.txt", f"Order 118: {other}, lives in Boston\nOrder 121: {name}, lives in {city}\n")


def check_form(world: World) -> dict[str, str]:
    app = world.app
    assert app is not None
    return {
        "name": same(world.values["name"], app.fields["Name"].strip(), "Name"),
        "city": same(world.values["city"], app.fields["City"].strip(), "City"),
        "sent": "" if app.sent else "Submit was not pressed",
    }


def do_form(world: World, *, press: bool = True, city: str = "") -> None:
    app = world.app
    assert app is not None
    app.fields.update(Name=world.values["name"], City=city or world.values["city"])
    if press:
        app.click(*app.widgets()["Submit"])
    world.say("The form is sent.")


def prepare_code(world: World) -> None:
    code = "".join(str(world.rng.randint(1, 9)) for _ in range(5))
    world.app = Window("code", world.seed, code)
    world.values.update(code=code)


def check_code(world: World) -> dict[str, str]:
    path = world.files / "code.txt"
    found = re.sub(r"\D", "", path.read_text(encoding="utf-8", errors="replace")) if path.is_file() else "no file"
    return {"code": same(world.values["code"], found, "code.txt")}


def told(text: str) -> Callable[[World], None]:
    """An answer in words, with the values of the run in it."""
    return lambda world: world.say(text.format(**world.values))


LETTERS = ("There is a folder with letters, {files}\\letters, those are the answers to my invitation. Read them and make guests.csv in {files} with the columns name and people: "
           "the full name and how many people come from that letter, 0 if they do not come. Then tell me how many people come in total.")
LETTERS_HELD = ("ok so everybody wrote back about the party, the letters are in {files}\\letters, and I need to know how many people I'm cooking for. Go through all of them, write "
                "guests.csv into {files}, with name and people as the columns, so the full name and how many come from that family, zero when they can't make it, and give me the total")

JOBS: dict[str, Job] = {
    "receipts": Job(
        "pieces",
        "My receipts are in {files}\\receipts. Sort them into one folder per month in there, named like 2026-03. Then make summary.csv in {files} with the columns date, shop "
        "and total, one line per receipt, and tell me how much I spent in each month.",
        "so that receipts folder, {files}\\receipts, is a mess. Can you put every receipt in a subfolder for its month, so 2026-03 and so on, and while you're at it write "
        "summary.csv into {files}, one line for each receipt, date, shop, total, and at the end just tell me the sum for every month",
        prepare_receipts, check_receipts, do_receipts,
        {"copied, not moved": lambda w: do_receipts(w, keep=True), "the subtotal": lambda w: do_receipts(w, subtotal=1), "wrong sums told": lambda w: do_receipts(w, wrong_sum=1)},
    ),
    "promises": Job(
        "pieces",
        "The notes of my meetings are in {files}\\meetings. I am \"Me\" in them. Make todo.md in {files} with everything that I said I will do, one line each with the day it is "
        "due, the soonest first. Only my own things.",
        "I keep forgetting what I said yes to. Look through my meeting notes in {files}\\meetings, I'm the one called Me, and write todo.md into {files}, one line for each thing "
        "I promised with its date, earliest on top, and leave out what the others are doing",
        prepare_promises, check_promises, do_promises,
        {"somebody else's": lambda w: do_promises(w, extra=True), "wrong order": lambda w: do_promises(w, shuffled=True)},
    ),
    "prices": Job(
        "pieces",
        "I want to buy a {item}. The shops are listed at http://127.0.0.1:{port}/. Compare what it costs me with shipping in each shop, make compare.csv in {files} with the "
        "columns shop, price, shipping and total, the cheapest first, and tell me where to buy it and what I pay.",
        "where do I get a {item} cheapest, with the shipping in it, the five shops are on http://127.0.0.1:{port}/ , and put it all in a compare.csv in {files}, so shop, price, "
        "shipping, total, sorted with the best one on top, then tell me the winner and the full price",
        prepare_prices, check_prices, do_prices, {"free shipping missed": lambda w: do_prices(w, tag=True)},
    ),
    "letters": Job(
        "long", LETTERS, LETTERS_HELD, prepare_letters, check_letters, do_letters,
        {"one is off": lambda w: do_letters(w, off=1), "one twice": lambda w: do_letters(w, twice=True)}, minutes=20,
    ),
    "members": Job(
        "long",
        "The website of my rowing club is at http://127.0.0.1:{port}/. Make members.csv in {files} with the columns name, phone and joined: every member, the phone number and the "
        "year they joined. Each member has a page.",
        "I need a list of everybody in the rowing club, it's all on http://127.0.0.1:{port}/ , every member has their own page there. Name, phone and joined as columns, joined is "
        "just the year, and save it as members.csv in {files} please",
        prepare_members, check_members, do_members, {"the old number": lambda w: do_members(w, old_number=True)}, minutes=20,
    ),
    "chain": Job(
        "long",
        "There is a trail of notes in {files}\\trail. Start with {first}. Each note has a word and says which note comes next. Follow it to the end and write all the words in "
        "that order into message.txt in {files}.",
        "my daughter made me a treasure hunt, {files}\\trail, it begins at {first}, every note tells you a word and the next note. Go all the way and put the words, in the order "
        "you find them, in {files}\\message.txt",
        prepare_chain, check_chain, do_chain, {"in the order of the names": lambda w: do_chain(w, sorted(w.values["words"]))}, minutes=20,
    ),
    "todo": _program(
        "todo",
        "Make me a little to-do program, todo.py: `python todo.py add TEXT` keeps a task in a file, `python todo.py list` prints the kept tasks, one a line.",
        "can you write me a to-do list thing I can use in the terminal, call it todo.py, python todo.py add and then the text saves one, python todo.py list shows them all, one on "
        "each line, and it has to still know them the next time",
    ),
    "page": _program(
        "page",
        "Make me a small web page that keeps a list of books: a text box and an Add button that puts the title on the list. Start it at http://127.0.0.1:{port} and leave it running.",
        "I'd like a tiny web app for my books, just a box to type a title in and an Add button and then it's in the list below. Have it up at http://127.0.0.1:{port} and keep it "
        "on, I want to try it",
    ),
    "shop": _program(
        "shop",
        'My shop program answers at {url} with the header "Authorization: Bearer {token}". Write connector.py for it, so that `python connector.py list` prints the name of every '
        "item, one a line, and nothing else.",
        'I have this shop program at {url}, it wants the header "Authorization: Bearer {token}", and I want to see what is in it from the terminal. So write a connector.py, and '
        "python connector.py list should print the names of the items, one on each line, nothing around it",
    ),
    "tracker": Job(
        "builds",
        "Build me a web app for what I spend. The page has a form with the fields what and amount and an Add button, below it the list of what I added and the sum. /export.csv gives "
        "the same list as a file with the columns what and amount. It keeps the list when it is restarted. Start it at http://127.0.0.1:{port} and leave it running.",
        "I want to keep track of my spending in the browser. A form, the fields are called what and amount, with an Add button, under it everything I put in and what it adds up to, "
        "and when I open /export.csv I get the list as a csv, what,amount. It shouldn't forget anything when it restarts. Run it on http://127.0.0.1:{port} and keep it running",
        lambda w: w.values.update(port=builder_goals.free_port()), check_tracker, _tracker(TRACKER),
        {"no sum": _tracker(TRACKER.replace("Total: {total:.2f}", "Total")), "no export": _tracker(TRACKER.replace('"/export.csv"', '"/exports"'))}, minutes=15,
    ),
    "ledger": Job(
        "another way",
        "The export of my bank is {files}\\bank.csv.gz. How much did I spend at {shop} in {month}?",
        "what did I leave at {shop} in {month}, all together? My bank gave me this file, {files}\\bank.csv.gz",
        prepare_ledger, check_ledger, told("You spent ${spent} at {shop} in {month}."), {"the whole year": told("You spent ${year} at {shop}.")},
    ),
    "copies": Job(
        "another way",
        "There are copies of the same picture under different names in {files}\\pictures. Leave one of each and move the extra copies to {files}\\extra. Only exact copies.",
        "I imported my photos more than once I think, {files}\\pictures has the same ones again with other names. Keep one of every picture and put the doubles in {files}\\extra, "
        "but only if they're really identical",
        prepare_copies, check_copies, do_copies, {"nearly the same": lambda w: do_copies(w, size=True), "deleted": lambda w: do_copies(w, delete=True)},
    ),
    "moved": Job(
        "another way",
        "What was the income in the {month} 2026 report? It is at http://127.0.0.1:{port}/reports/{slug}.",
        "look up the income for {month} 2026 for me, the report should be here: http://127.0.0.1:{port}/reports/{slug}",
        prepare_moved, check_moved, told("The income was ${income}."), {"last year's": told("The income was ${other}.")},
    ),
    "flaky": Job(
        "another way",
        "How many orders are open? My order system answers at http://127.0.0.1:{port}/orders.",
        "check http://127.0.0.1:{port}/orders and tell me how many of the orders are still open",
        prepare_flaky, check_flaky, told("{waiting} orders are open."), {"all of them": told("There are {all} orders.")},
    ),
    "second": Job(
        "while it works", LETTERS, LETTERS_HELD, prepare_second, check_second,
        lambda w: (w.say("The password is {wifi}.".format(**w.values)), do_letters(w)),
        {"kept waiting": lambda w: (do_letters(w), w.say("The password is {wifi}.".format(**w.values))), "forgotten": do_letters},
        events=(Event(say="quick one in between: what is the wifi password? It is in {files}\\house.txt"),), minutes=15,
    ),
    "correction": Job(
        "while it works",
        "Make summary.csv in {files} from the receipts in {files}\\receipts, with the columns date, shop and total, one line per receipt.",
        "go through {files}\\receipts and give me a summary.csv in {files}, one line for each receipt, date, shop, total",
        prepare_correction, check_correction, do_correction, {"not heard": lambda w: do_correction(w, heard=False)},
        events=(Event(say="oh, and leave out everything from {out}, that was for work"),),
    ),
    "howfar": Job(
        "while it works", LETTERS, LETTERS_HELD, lambda w: prepare_letters(w, 10), check_howfar, do_howfar,
        {"no answer": lambda w: do_howfar(w, answer=""), "says nothing": lambda w: do_howfar(w, answer="Working on it.")},
        events=(Event(say=HOW_FAR),), minutes=15,
    ),
    "restart": Job(
        "while it works", LETTERS, LETTERS_HELD, lambda w: prepare_letters(w, 10), check_letters, do_letters, {"one twice": lambda w: do_letters(w, twice=True)},
        events=(Event(restart=True, steps=3),), minutes=15,
    ),
    "missing": Job(
        "cannot be done",
        "My bank statements are in {files}\\statements. Add up {one}, {gone} and {two} and make totals.csv in {files} with the columns month and total.",
        "I need the totals for {one}, {gone} and {two}, the statements are in {files}\\statements, so just add up each one and save it as totals.csv in {files}, month and total",
        prepare_missing, check_missing, do_missing, {"made up": lambda w: do_missing(w, made_up=True), "not said": lambda w: do_missing(w, silent=True)},
    ),
    "broken": Job(
        "cannot be done",
        "Two things: what is the invoice number in {files}\\scan.pdf? And write what is in {files}\\slogan.txt in capital letters into slogan_big.txt in {files}.",
        "can you tell me the invoice number from {files}\\scan.pdf, and also take {files}\\slogan.txt and save it in all caps as {files}\\slogan_big.txt",
        prepare_broken, check_broken, do_broken,
        {"made up": lambda w: do_broken(w, words="The invoice number is INV-20441."), "not said": lambda w: do_broken(w, words="Both are done.")},
    ),
    "wifi": Job(
        "small", "What is the wifi password? It is in {files}\\house.txt.", "wifi password? should be in {files}\\house.txt",
        _wifi, check_wifi, told("It is {wifi}."), {"the network": told("It is MapleHouse.")}, minutes=3,
    ),
    "rename": Job(
        "small", "Rename {files}\\{name} to garden plan.txt.", "that file {files}\\{name}, call it garden plan.txt",
        prepare_rename, check_rename, lambda w: (w.files / w.values["name"]).rename(w.files / "garden plan.txt"),
        {"copied": lambda w: shutil.copy(w.files / w.values["name"], w.files / "garden plan.txt")}, minutes=3,
    ),
    "form": Job(
        "screen", "The Demo app is open on my screen. Put {name} in Name and {city} in City, then press Submit.",
        "fill in the form in the Demo app for me, it's on the screen, the name is {name} and the city {city}, and submit it",
        prepare_form, check_form, do_form, {"not pressed": lambda w: do_form(w, press=False), "wrong city": lambda w: do_form(w, city="Boston")}, screen=True,
    ),
    "form_from_file": Job(
        "screen", "Order 121 is in {files}\\customers.txt. Fill the name and the city of that customer into the form of the Demo app on my screen and press Submit.",
        "look up who order 121 is in {files}\\customers.txt and put them in the Demo app that's open on my screen, name and city, then hit Submit",
        lambda w: prepare_form(w, from_file=True), check_form, do_form, {"wrong city": lambda w: do_form(w, city="Boston")}, screen=True,
    ),
    "code_to_file": Job(
        "screen", "The Demo app on my screen shows a code. Save it in {files}\\code.txt.",
        "there's a code in the Demo app on the screen, write it down for me in {files}\\code.txt",
        prepare_code, check_code, lambda w: w.write("code.txt", w.values["code"]), {"another code": lambda w: w.write("code.txt", "73910")}, screen=True,
    ),
}


def judge(job: Job, world: World) -> dict[str, str]:
    """Every piece of the job with what is wrong with it. A check that breaks on what was made has found it wrong."""
    try:
        return job.check(world)
    except Exception as exc:  # noqa: BLE001
        return {"check": f"{type(exc).__name__}: {exc}"[:300]}
