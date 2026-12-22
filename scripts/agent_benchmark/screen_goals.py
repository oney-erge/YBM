"""Can a local model that sees find a button, and finish a small goal from the picture alone?

Everything is drawn by this script: no real window is opened and nothing is clicked on the computer. The model is asked through Ollama.

    python screen_goals.py aim [--model qwen3.5:9b]
    python screen_goals.py goals [--model qwen3.5:9b] [--arms today,units,record,notes,facts,both] [--wordings a,b]
    python screen_goals.py product [--model qwen3.5:9b] [--what aim,goals] [--side 1920]

`aim` and `goals` are experiments on prompts and loop designs and do not run YBM. `product` runs YBM's own desktop loop (tools/computer_use.py), with its own
prompts and its own way of asking Ollama, against the same drawn programs; run it with the backend's Python (backend/.venv).

aim    Six buttons at 1080p, 1440p and 4K, asked with YBM's own computer-use prompt, without and with the list of elements that Windows gives for
       ordinary programs. The answer is read twice: as pixels (what YBM does today) and on a scale of 0 to 1000 of the picture. Then the same with the
       unit stated in the prompt and the element list converted to it.
goals  Five goals of 2 to 7 steps in three layouts, 15 in all, without an element list. The arms differ only in what the loop does:
         today    YBM's prompt, clicks read as pixels, no record of earlier steps, 8 steps
         units    the same with clicks read on the 0 to 1000 scale, 16 steps
         record   units, and the model is shown its earlier actions with its own reasons
         notes    a shorter prompt; the record holds each action, what the model said it saw, and what it chose to remember
         facts    the record holds each action and whether the picture changed (computed by code); the model's own words are left out
         both     notes, and whether the picture changed
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import random
import re
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont

PROMPTS = Path(__file__).resolve().parents[2] / "backend" / "src" / "agent_control" / "prompts"
SYSTEM = (PROMPTS / "base" / "computer_use_system.md").read_text(encoding="utf-8")
DECIDE = (PROMPTS / "tasks" / "computer_use_decision.md").read_text(encoding="utf-8")
WIDTH, HEIGHT = 1920, 1080
GOALS = {
    "quantity": "Set the quantity to 4 with the plus button, then press Save.",
    "ping": "Press the Ping button exactly three times, then finish.",
    "form": "Type Maya in Name and Dallas in City, then press Submit.",
    "menu": "Open the menu, go to Settings, turn Dark mode on, then go Back.",
    "code": "Read the code on this page, go to the next page, type the code in the Code box and press Check.",
}
#: Two wordings of the same instructions. They differ in one unused action and three words, to see how much of a score is the design and how much is the phrasing.
ENDINGS = {
    "a": ('{"type":"scroll","clicks":-3}, ', "your own record"),
    "b": ("", "the record"),
}
NOTES = (
    "You operate a computer to reach a goal. You see the screen as it is now, the goal, and what you did so far.\nReply with one JSON object only:\n"
    '{"seen": "what the screen shows now that matters, and whether the last action worked", "left": "which parts of the goal are still not done", '
    '"note": "anything on the screen you will need later, or empty", "action": {...}}\n'
    'Actions: {"type":"click","x":0-1000,"y":0-1000} (a scale of the picture, 0,0 top left, 1000,1000 bottom right), {"type":"type","text":"..."} '
    '(into the field you clicked), {"type":"hotkey","keys":["ctrl","a"]}, @scroll@{"type":"wait"}, {"type":"done"}.\n'
    "One action per reply. Choose done only when the screen or @record@ shows every part of the goal is done."
)
UNIT = "\n\nAll positions here, and the x and y of your answer, are on a scale of 0 to 1000 of the picture: 0,0 is the top left corner, 1000,1000 the bottom right."
RECORD_NOTE = (
    "\n\nWhat you did so far in this goal (oldest first), with your notes:\n{log}\n\nCompare the picture with your last action before you choose. If it did not "
    'work, do something else. Coordinates are on a 0-1000 scale of the picture. Add a field "note" with anything on the screen you will need later.'
)


def font(size: int) -> ImageFont.ImageFont:
    for name in ("segoeui.ttf", "DejaVuSans.ttf", "Arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size)


def ask(model: str, system: str, user: str, image: Image.Image) -> str:
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    picture = base64.b64encode(buffer.getvalue()).decode()
    body = {
        "model": model, "stream": False, "think": False, "keep_alive": "2m", "options": {"temperature": 0, "num_ctx": 12288, "num_predict": 260},
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user, "images": [picture]}],
    }
    request = urllib.request.Request("http://127.0.0.1:11434/api/chat", json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=600) as response:
        return json.loads(response.read())["message"]["content"]


def parse(text: str) -> dict:
    found = re.search(r"\{.*\}", text, re.S)
    return json.loads(found.group(0)) if found else {}


def product_prompt(goal: str, step: int, tree: list[dict]) -> str:
    observation = json.dumps({"platform": "windows", "ui_tree": tree})
    return DECIDE.replace("${objective}", goal).replace("${step_number}", str(step)).replace("${observation}", observation)


# ---- aim -------------------------------------------------------------------------------------------------------------------------------------------


def dialog(width: int, height: int) -> tuple[Image.Image, dict[str, tuple[float, float, float, float]]]:
    image, scale = Image.new("RGB", (width, height), "#dfe6ee"), height / 1080
    draw = ImageDraw.Draw(image)
    draw.rectangle([width * 0.08, height * 0.08, width * 0.92, height * 0.90], fill="white", outline="#888")
    draw.rectangle([width * 0.08, height * 0.08, width * 0.92, height * 0.13], fill="#2b579a")
    draw.text((width * 0.10, height * 0.09), "Export settings", font=font(int(26 * scale)), fill="white")
    boxes = {}
    places = {"Browse": (0.80, 0.30), "Reset": (0.22, 0.55), "Advanced": (0.55, 0.42), "Export": (0.84, 0.82), "Cancel": (0.70, 0.82), "Help": (0.14, 0.82)}
    for name, (cx, cy) in places.items():
        x, y, half_w, half_h = width * cx, height * cy, 70 * scale, 24 * scale
        draw.rectangle([x - half_w, y - half_h, x + half_w, y + half_h], fill="#e6e6e6", outline="#555")
        draw.text((x, y), name, font=font(int(22 * scale)), fill="black", anchor="mm")
        boxes[name] = (x, y, half_w, half_h)
    return image, boxes


def aim(model: str) -> None:
    for with_tree, stated in ((False, False), (True, False), (False, True), (True, True)):
        pixels = scaled = total = 0
        for width, height in ((1920, 1080), (2560, 1440), (3840, 2160)):
            image, boxes = dialog(width, height)
            sx, sy = (1000 / width, 1000 / height) if stated else (1, 1)  # one unit everywhere: the element list is converted too
            tree = [
                {"name": name, "control_type": "Button", "rectangle": {"left": int((x - w) * sx), "top": int((y - h) * sy), "right": int((x + w) * sx), "bottom": int((y + h) * sy)}}
                for name, (x, y, w, h) in boxes.items()
            ] if with_tree else []
            for name, (x, y, half_w, half_h) in boxes.items():
                total += 1
                prompt = product_prompt(f"Click the {name} button.", 1, tree) + (UNIT if stated else "")
                try:
                    action = parse(ask(model, SYSTEM, prompt, image))["action"]
                    px, py = float(action["x"]), float(action["y"])
                except (KeyError, TypeError, ValueError):
                    continue
                pixels += abs(px - x) <= half_w and abs(py - y) <= half_h
                scaled += abs(px * width / 1000 - x) <= half_w and abs(py * height / 1000 - y) <= half_h
        told = "unit stated" if stated else "YBM's prompt"
        print(f"{model} aim, {told}, element list {'given' if with_tree else 'absent'}: read as pixels {pixels}/{total}, on the 0-1000 scale {scaled}/{total}", flush=True)


# ---- goals -----------------------------------------------------------------------------------------------------------------------------------------


class App:
    """A small program: its state, its picture, and what a click or typing does to it."""

    def __init__(self, goal: str, seed: int) -> None:
        shift = random.Random(seed)
        self.dx, self.dy = shift.randint(-60, 60), shift.randint(-35, 60)
        self.goal, self.count, self.focus, self.page, self.menu, self.dark, self.sent, self.pings = goal, 1, None, 1, False, False, False, 0
        self.fields = {"Name": "", "City": "", "Code": ""}

    def widgets(self) -> dict[str, tuple[int, int]]:
        if self.goal == "quantity":
            shown = {"+": (900, 400), "-": (700, 400), "Save": (1500, 850)}
        elif self.goal == "ping":
            shown = {"Ping": (900, 500)}
        elif self.goal == "form":
            shown = {"[Name]": (900, 300), "[City]": (900, 450), "Submit": (1500, 850)}
        elif self.goal == "menu":
            settings = {"Dark mode": (900, 400), "Back": (300, 900)}
            shown = {"Settings": (330, 260), "About": (330, 340)} if self.menu else settings if self.page == 2 else {"Menu": (300, 170)}
        else:
            shown = {"Next page": (1500, 900)} if self.page == 1 else {"[Code]": (900, 400), "Check": (1500, 850)}
        return {name: (x + self.dx, y + self.dy) for name, (x, y) in shown.items()}

    def labels(self) -> list[tuple[int, int, str, int]]:
        shown: list[tuple[int, int, str, int]] = []
        if self.goal == "quantity":
            shown += [(800, 400, str(self.count), 44), (800, 300, "Quantity", 30)]
        if self.goal == "ping":
            shown.append((900, 300, "Ping sender", 30))
        if self.goal == "menu" and self.page == 2:
            shown += [(900, 250, "Settings", 30), (1150, 400, "On" if self.dark else "Off", 30)]
        if self.goal == "code" and self.page == 1:
            shown.append((900, 400, "Your code is 7 3 9 1", 44))
        if self.sent:
            shown.append((900, 700, {"quantity": "Saved", "form": "Submitted", "code": "Checked"}[self.goal], 30))
        return shown

    def elements(self) -> list[dict]:
        """What Windows would list for this program: buttons, fields and texts with their rectangles in screen pixels."""
        found = []
        for name, (x, y) in self.widgets().items():
            field = name.startswith("[")
            left, right = (700, 1100) if field else (x - 95, x + 95)
            found.append(_element(name.strip("[]"), "Edit" if field else "Button", left, y - 28, right, y + 28))
        return found + [_element(words, "Text", x - 12 * len(words), y - 20, x + 12 * len(words), y + 20) for x, y, words, _ in self.labels()]

    def draw(self) -> Image.Image:
        image = Image.new("RGB", (WIDTH, HEIGHT), "#eef1f5")
        draw = ImageDraw.Draw(image)

        def text(x: int, y: int, words: str, size: int = 30) -> None:
            draw.text((x, y), words, font=font(size), fill="black", anchor="mm")

        draw.rectangle([0, 0, WIDTH, 70], fill="#2b579a")
        draw.text((40, 15), "Demo app", font=font(30), fill="white")
        for x, y, words, size in self.labels():
            text(x, y, words, size)
        for name, (x, y) in self.widgets().items():
            if name.startswith("["):
                key = name[1:-1]
                active = self.focus == key
                text(620, y, key + ":")
                draw.rectangle([700, y - 28, 1100, y + 28], fill="white", outline="#2b579a" if active else "#777", width=4 if active else 2)
                text(900, y, self.fields[key])
            else:
                draw.rectangle([x - 95, y - 32, x + 95, y + 32], fill="#ddd", outline="#555")
                text(x, y, name)
        return image

    def click(self, px: float, py: float) -> None:
        for name, (x, y) in self.widgets().items():
            if abs(px - x) > (200 if name.startswith("[") else 95) or abs(py - y) > 32:
                continue
            if name.startswith("["):
                self.focus = name[1:-1]
            elif name in ("+", "-"):
                self.count += 1 if name == "+" else -1
            elif name in ("Save", "Submit", "Check"):
                self.sent = True
            elif name == "Ping":
                self.pings += 1
            elif name == "Menu":
                self.menu = True
            elif name == "Settings":
                self.menu, self.page = False, 2
            elif name == "About":
                self.menu = False
            elif name == "Dark mode":
                self.dark = not self.dark
            elif name == "Back":
                self.page = 1
            elif name == "Next page":
                self.page = 2
            return

    def act(self, action: dict, *, pixels: bool) -> str:
        kind = str(action.get("type"))
        if kind in ("click", "double_click"):
            x, y = float(action["x"]), float(action["y"])
            for _ in range(2 if kind == "double_click" else 1):
                self.click(x if pixels else x * WIDTH / 1000, y if pixels else y * HEIGHT / 1000)
            return f"{kind} at ({action['x']}, {action['y']})"
        if kind == "type":
            if self.focus:
                self.fields[self.focus] += str(action["text"])
            return f"type {action['text']!r}"
        if kind == "hotkey":
            if [str(key).lower() for key in action.get("keys", [])] == ["ctrl", "a"] and self.focus:
                self.fields[self.focus] = ""  # what is selected is replaced by what is typed next
            return f"hotkey {action.get('keys')}"
        return kind

    def reached(self) -> bool:
        return {
            "quantity": self.sent and self.count == 4,
            "ping": self.pings == 3,
            "form": self.sent and self.fields["Name"].strip() == "Maya" and self.fields["City"].strip() == "Dallas",
            "menu": self.dark and self.page == 1,
            "code": self.sent and self.fields["Code"].replace(" ", "") == "7391",
        }[self.goal]


def change(before: Image.Image, after: Image.Image) -> str:
    box = ImageChops.difference(before, after).getbbox()
    if box is None:
        return "the screen did not change"
    return f"the screen changed around ({(box[0] + box[2]) * 500 // WIDTH}, {(box[1] + box[3]) * 500 // HEIGHT})"


def work(model: str, goal: str, seed: int, arm: str, wording: str) -> tuple[bool, int, str]:
    app, log = App(goal, seed), []
    steps = 8 if arm == "today" else 16
    for step in range(1, steps + 1):
        picture, record = app.draw(), "\n".join(log[-14:]) or "(nothing yet)"
        if arm in ("today", "units", "record"):
            system, user = SYSTEM, product_prompt(GOALS[goal], step, [])
            if arm == "record":
                user += RECORD_NOTE.format(log=record)
        else:
            scroll, record_words = ENDINGS[wording]
            system = NOTES.replace("@scroll@", scroll).replace("@record@", record_words)
            user = f"Goal: {GOALS[goal]}\n\nWhat you did so far, oldest first:\n{record}\n\nThe picture is the screen now. Your next action?"
        try:
            reply = parse(ask(model, system, user, picture))
        except ValueError:
            log.append(f"{step}. (the reply was not JSON)")
            continue
        action = reply.get("action") if isinstance(reply.get("action"), dict) else {}
        if reply.get("completed") or action.get("type") == "done":
            return app.reached(), step, "said done"
        try:
            did = app.act(action, pixels=arm == "today")
        except (KeyError, TypeError, ValueError):
            did = f"not understood: {action}"
        line = f"{step}. {did}"
        note = str(reply.get("note") or "").strip()
        if arm == "record":
            line += f". Why: {str(reply.get('summary'))[:120]}"
        if arm in ("facts", "both"):
            line += f": {change(picture, app.draw())}"
        if arm in ("notes", "both"):
            line += f" | saw: {str(reply.get('seen'))[:140]}"
        if note and note.lower() not in ("empty", "none"):
            line += f" | note: {note[:100]}"
        log.append(line)
    return app.reached(), steps, "ran out of steps"


def goals(model: str, arms: list[str], wording: str) -> None:
    for arm in arms:
        started = time.time()
        results = {(goal, seed): work(model, goal, seed, arm, wording) for goal in GOALS for seed in (1, 2, 3)}
        by_goal = " ".join(f"{goal} {sum(results[goal, seed][0] for seed in (1, 2, 3))}/3" for goal in GOALS)
        false_done = sum(not ok and end == "said done" for ok, _, end in results.values())
        print(f"{model} {arm} (wording {wording}): {sum(ok for ok, _, _ in results.values())}/15 ({by_goal}), said done and was not {false_done}, {time.time() - started:.0f} s", flush=True)


# ---- product ---------------------------------------------------------------------------------------------------------------------------------------


def _element(name: str, kind: str, left: int, top: int, right: int, bottom: int) -> dict:
    return {"name": name, "control_type": kind, "rectangle": {"left": int(left), "top": int(top), "right": int(right), "bottom": int(bottom)}}


class DrawnScreen:
    """A drawn program standing where the real screen stands (tools/screen.py): YBM's loop looks at it and acts on it in pixels."""

    def __init__(self, draw, act, elements) -> None:
        self.draw, self.act, self.elements, self.actions = draw, act, elements, []

    def observe(self, screenshot_path, *, include_ui_tree: bool, max_ui_elements: int) -> dict:
        image = self.draw()
        image.save(screenshot_path)
        return {
            "platform": "windows", "screenshot_path": str(screenshot_path), "active_window": {"title": "Demo app"}, "visible_windows": [{"title": "Demo app"}],
            "monitors": [{"left": 0, "top": 0, "width": image.width, "height": image.height}],
            "ui_tree": self.elements()[:max_ui_elements] if include_ui_tree else [],
        }

    def execute_action(self, action: dict, config) -> dict:
        self.actions.append(action)
        self.act(action)
        return {"summary": "Done."}


def product(model: str, what: list[str], side: int, folder: Path) -> None:
    """The real loop, the real prompts and the real way of asking Ollama."""
    import asyncio

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend" / "src"))
    from agent_control.config import ComputerUseAdapterConfig, LLMProfileConfig
    from agent_control.llm.providers import OllamaProvider
    from agent_control.schemas import Capability, RiskLevel, ToolCallRequest
    from agent_control.tools import screen
    from agent_control.tools.computer_use import ComputerUseAdapter

    screen.MODEL_IMAGE_SIDE = side
    provider = OllamaProvider(LLMProfileConfig(model=model, base_url="http://127.0.0.1:11434/v1", api_key_env=None, max_tokens=600, temperature=0, timeout_seconds=600))

    async def run(backend: DrawnScreen, objective: str, listed: bool, max_steps: int | None) -> dict:
        config = ComputerUseAdapterConfig(enabled=True, screenshot_dir=str(folder), step_delay_seconds=0)
        request = ToolCallRequest(
            task_id=f"bench{time.monotonic_ns()}", tool_name="computer.use", capability=Capability.DESKTOP_CONTROL, risk_level=RiskLevel.CRITICAL,
            input={"operation": "run_goal", "objective": objective, "include_ui_tree": listed, **({"max_steps": max_steps} if max_steps else {})},
        )
        result = await ComputerUseAdapter(config, provider=provider, backend=backend).execute(request)
        return result.output if result.output else {"final_summary": str(result.error), "completed": False}

    for listed in (False, True):
        told = f"{model} product, element list {'given' if listed else 'absent'}, picture at most {side} wide"
        if "aim" in what:
            hits, missed, started = 0, [], time.time()
            for width, height in ((1920, 1080), (2560, 1440), (3840, 2160)):
                image, boxes = dialog(width, height)
                elements = [_element(name, "Button", x - w, y - h, x + w, y + h) for name, (x, y, w, h) in boxes.items()]
                for name, (x, y, half_w, half_h) in boxes.items():
                    backend = DrawnScreen(lambda: image, lambda action: None, lambda: elements)
                    asyncio.run(run(backend, f"Click the {name} button.", listed, 1))
                    clicks = [a for a in backend.actions if a["type"] in ("click", "double_click")]
                    if clicks and abs(clicks[0]["x"] - x) <= half_w and abs(clicks[0]["y"] - y) <= half_h:
                        hits += 1
                    else:
                        missed.append(f"{name}@{width} {backend.actions[:1]}")
            print(f"{told}: aim {hits}/18 in {time.time() - started:.0f} s {missed or ''}", flush=True)
        if "goals" in what:
            results, started = {}, time.time()
            for goal in GOALS:
                for seed in (1, 2, 3):
                    app = App(goal, seed)
                    backend = DrawnScreen(app.draw, lambda action, app=app: app.act(action, pixels=True), app.elements)
                    began = time.time()
                    output = asyncio.run(run(backend, GOALS[goal], listed, None))
                    results[goal, seed] = (app.reached(), bool(output["completed"]))
                    print(f"  {goal} {seed}: {'reached' if app.reached() else 'missed'}, {len(backend.actions)} actions, {time.time() - began:.0f} s: {str(output['final_summary'])[:150]}", flush=True)
            by_goal = " ".join(f"{goal} {sum(results[goal, seed][0] for seed in (1, 2, 3))}/3" for goal in GOALS)
            false_done = sum(done and not ok for ok, done in results.values())
            print(f"{told}: goals {sum(ok for ok, _ in results.values())}/15 ({by_goal}), said done and was not {false_done}, {time.time() - started:.0f} s", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("what", choices=("aim", "goals", "product"))
    parser.add_argument("--model", default="qwen3.5:9b")
    parser.add_argument("--arms", default="today,units,record,notes,facts,both")
    parser.add_argument("--wordings", default="a,b", help="which wordings of the instructions to run; today, units and record use YBM's own prompt")
    parser.add_argument("--what", dest="parts", default="aim,goals", help="product only: which of aim and goals to run")
    parser.add_argument("--side", type=int, default=1920, help="product only: the widest picture given to the model")
    parser.add_argument("--keep", default="", help="product only: the folder for the screenshots (a new temporary folder if not given)")
    options = parser.parse_args()
    if options.what == "aim":
        aim(options.model)
    elif options.what == "product":
        product(options.model, options.parts.split(","), options.side, Path(options.keep or tempfile.mkdtemp(prefix="screen_goals_")).resolve())
    else:
        for each in options.wordings.split(","):
            goals(options.model, options.arms.split(","), each)
