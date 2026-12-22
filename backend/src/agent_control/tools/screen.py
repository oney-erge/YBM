"""The screen hand: what is on the Windows desktop, and how to act on it (docs/DESIGN.md, E1).

One unit everywhere. A model is shown positions on a scale of 0 to 1000 of the picture, and gives positions back on the same scale; only this module knows screen
pixels. Qwen's vision models answer on that scale by themselves and read it back correctly when it is stated, at any screen size (docs/PLAN.md, section 3).

`WindowsScreen` reads and acts in pixels. The functions below it are pure: they turn what was read into what a model sees (`view`), turn a model's action into
pixels (`to_pixels`), and say in words what changed between two pictures (`changed`).
"""

from __future__ import annotations

import ctypes
import logging
import os
from pathlib import Path
import subprocess
import time
from typing import Any

from agent_control.config import ComputerUseAdapterConfig

logger = logging.getLogger(__name__)

SCALE = 1000
#: The longest side of the picture given to a model. Positions are relative, so a smaller copy loses no accuracy of aim and costs far fewer tokens on a large screen.
MODEL_IMAGE_SIDE = 1920
#: Controls a person can act on. They are listed first; named text fills what room is left.
_ACTABLE = frozenset(
    {"Button", "CheckBox", "ComboBox", "DataItem", "Edit", "Hyperlink", "ListItem", "MenuItem", "RadioButton", "Slider", "Spinner", "SplitButton", "TabItem", "TreeItem"}
)
_MAX_ELEMENTS_READ = 1500  # a large web page lists thousands of controls; reading stops here
_POINTER_ACTIONS = frozenset({"click", "double_click", "right_click", "drag", "scroll"})
_WHEEL_STEP = 120  # one notch of a mouse wheel in Windows' units
_dpi_ready = False


#: When the assistant last used the mouse or keyboard (time.monotonic), so that its own input is not taken for the person coming back.
LAST_ACTED: float | None = None
#: While an action is under way, whatever input there is counts as the assistant's own.
ACTING = False


#: The end of the name of a picture whose password boxes could not be looked for.
UNCHECKED = "_unchecked"


def is_unchecked(picture: object) -> bool:
    """Whether a picture (a path or a file address) is one that must not leave this computer by itself."""
    return Path(str(picture or "")).stem.endswith(UNCHECKED)


class WindowsScreen:
    """Reads and drives the real desktop. All positions here are screen pixels, over every monitor."""

    def observe(self, screenshot_path: Path, *, include_ui_tree: bool, max_ui_elements: int) -> dict[str, Any]:
        _dpi_aware()
        screenshot_path.parent.mkdir(parents=True, exist_ok=True)
        # Under a name the live card does not pick up, until the password boxes are covered.
        raw = screenshot_path.with_name(f"{screenshot_path.name}.part")
        monitors = _capture(raw)
        windows, active, handle = _windows()
        elements: list[dict[str, Any]] = []
        passwords: list[dict[str, int]] = []
        problem = ""
        controls: list[dict[str, Any]] = []
        if handle:
            try:
                controls, passwords = _elements(handle, monitors[0], _MAX_ELEMENTS_READ)
                elements = _most_useful(controls, max_ui_elements) if include_ui_tree else []
            except Exception as exc:  # noqa: BLE001 - a window that will not list its controls is still worked from the picture
                problem = str(exc)[:200]
                logger.warning("desktop_elements_unreadable: %s", problem)
        cover(raw, passwords, monitors[0])
        if problem or not handle:  # where the password boxes are is not known: this picture is for the model on this computer, not for the phone
            screenshot_path = screenshot_path.with_name(f"{screenshot_path.stem}{UNCHECKED}.png")
        raw.replace(screenshot_path)
        observation = {
            "platform": "windows",
            "screenshot_path": str(screenshot_path),
            "screenshot_uri": screenshot_path.resolve().as_uri(),
            "monitors": monitors,
            "cursor_position": self.cursor(),
            "active_window": {"title": active},
            "visible_windows": [{"title": title} for title in windows],
            "ui_tree": elements,
            # All of them, whatever the model asked to see: the money check reads these (tools/computer_use.py). view() leaves them out.
            "controls": controls,
            "focused": _focused(),
        }
        if problem:
            observation["elements_problem"] = problem
        return observation

    def names_at(self, x: int, y: int) -> list[str]:
        """The names of what is under a point in whatever window is there, and of what holds it: the element list is the front window's only."""
        try:
            from ctypes import wintypes

            from pywinauto.uia_defines import IUIA

            _dpi_aware()
            uia = IUIA()
            element = uia.iuia.ElementFromPoint(wintypes.POINT(int(x), int(y)))
            names: list[str] = []
            for _ in range(3):
                if not element or uia.known_control_type_ids.get(element.CurrentControlType) in ("Window", "Pane", "Document"):
                    break  # a page's title is not the name of a button
                names += [name] if (name := " ".join(str(element.CurrentName or "").split())) else []
                element = uia.iuia.ControlViewWalker.GetParentElement(element)
            return names
        except Exception:  # noqa: BLE001 - the element list is still read
            logger.debug("element under a point unavailable", exc_info=True)
            return []

    def point(self, across: float, down: float) -> tuple[int, int]:
        """The screen pixel at a place on a picture of the whole desktop, given as parts of its width and height. A pointer
        left in a corner of the main screen stops all input (pyautogui's fail-safe), so a place in a corner lands just inside it."""
        left, top, width, height = _desktop_box()
        x, y = left + min(int(across * width), width - 1), top + min(int(down * height), height - 1)
        for corner_x, corner_y in _pyautogui().FAILSAFE_POINTS:
            if abs(x - corner_x) < 5 and abs(y - corner_y) < 5:
                return corner_x + (5 if corner_x <= 0 else -5), corner_y + (5 if corner_y <= 0 else -5)
        return x, y

    def cursor(self) -> dict[str, int] | None:
        try:
            position = _pyautogui().position()
            return {"x": int(position.x), "y": int(position.y)}
        except Exception:  # noqa: BLE001 - no cursor to read is not a failure of the observation
            logger.debug("cursor position lookup failed", exc_info=True)
            return None

    def execute_action(self, action: dict[str, Any], config: ComputerUseAdapterConfig) -> dict[str, Any]:
        """Do one action whose positions are already screen pixels."""
        global LAST_ACTED, ACTING
        _dpi_aware()
        if str(action.get("type") or action.get("action") or "wait") == "wait":
            return self._do(action, config)  # it touches nothing
        LAST_ACTED, ACTING = time.monotonic(), True
        try:
            return self._do(action, config)
        finally:
            LAST_ACTED, ACTING = time.monotonic(), False  # a long typing is ours until it ends

    def _do(self, action: dict[str, Any], config: ComputerUseAdapterConfig) -> dict[str, Any]:
        kind = str(action.get("type") or action.get("action") or "wait")
        if kind == "wait":
            seconds = float(action.get("seconds") or config.step_delay_seconds or 1)
            time.sleep(max(0.0, min(seconds, 30.0)))
            return {"ok": True, "summary": f"Waited {seconds:g} second(s)."}
        if kind == "open_path":
            path = _inside_roots(str(action["path"]), config.allowed_roots)
            os.startfile(str(path))  # type: ignore[attr-defined]
            return {"ok": True, "summary": f"Opened path {path}."}
        if kind == "launch_app":
            app = str(action["app"])
            _check_app(app, config.allowed_apps)
            subprocess.Popen([app], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return {"ok": True, "summary": f"Launched {app}."}
        if kind == "focus_window":
            return _focus_window(str(action["title_contains"]))

        pyautogui = _pyautogui()
        pyautogui.FAILSAFE = True  # pushing the mouse into the top left corner stops the run
        pyautogui.PAUSE = config.step_delay_seconds
        if kind == "click":
            pyautogui.click(int(action["x"]), int(action["y"]))
        elif kind == "double_click":
            pyautogui.doubleClick(int(action["x"]), int(action["y"]))
        elif kind == "right_click":
            pyautogui.click(int(action["x"]), int(action["y"]), button="right")
        elif kind == "type":
            text = str(action["text"])
            if text.isascii():
                pyautogui.write(text, interval=float(action.get("interval", 0.01)))
            else:
                _type_unicode(text)  # pyautogui drops every character its keyboard table lacks, without saying so
        elif kind == "hotkey":
            keys = action.get("keys")
            if not isinstance(keys, list) or not keys:
                raise ValueError("hotkey action requires keys list")
            pyautogui.hotkey(*[str(key).lower() for key in keys])
        elif kind == "scroll":
            if action.get("x") is not None and action.get("y") is not None:
                pyautogui.moveTo(int(action["x"]), int(action["y"]))
            _wheel(int(action.get("clicks") or 0))
        elif kind == "drag":
            pyautogui.moveTo(int(action["x"]), int(action["y"]))
            pyautogui.dragTo(int(action["to_x"]), int(action["to_y"]), duration=float(action.get("duration_seconds") or 0.2), button=str(action.get("button") or "left"))
        else:
            raise ValueError(f"unsupported computer action: {kind}")
        return {"ok": True, "summary": f"Executed {kind}."}


# ---- what a model sees, and what it says back ------------------------------------------------------------------------------------------------------


def screen_box(observation: dict[str, Any]) -> dict[str, int]:
    """The rectangle the picture covers, in screen pixels. With two monitors it can start left of or above 0,0."""
    monitors = observation.get("monitors") or []
    if monitors and monitors[0].get("width") and monitors[0].get("height"):
        first = monitors[0]
        return {"left": int(first.get("left") or 0), "top": int(first.get("top") or 0), "width": int(first["width"]), "height": int(first["height"])}
    from PIL import Image

    with Image.open(str(observation["screenshot_path"])) as image:
        return {"left": 0, "top": 0, "width": image.width, "height": image.height}


def view(observation: dict[str, Any]) -> dict[str, Any]:
    """The observation as a model reads it: numbered elements with their middle on the 0 to 1000 scale, and no pixels."""
    elements = []
    for number, element in enumerate(observation.get("ui_tree") or [], start=1):
        entry: dict[str, Any] = {"id": number, "type": element.get("control_type") or "", "name": str(element.get("name") or "")[:80]}
        if element.get("rectangle"):
            box = screen_box(observation)
            x, y = _middle(element["rectangle"])
            entry["x"], entry["y"] = _to_scale(x - box["left"], box["width"]), _to_scale(y - box["top"], box["height"])
        if element.get("password"):
            entry["password"] = True
        elements.append(entry)
    shown = {key: observation[key] for key in ("platform", "screenshot_path", "screenshot_uri", "active_window", "visible_windows", "elements_problem") if key in observation}
    shown["elements"] = elements
    return shown


def to_pixels(action: dict[str, Any], observation: dict[str, Any]) -> dict[str, Any]:
    """A model's action with its positions turned into screen pixels. Raises ValueError with words the model can act on."""
    kind = str(action.get("type") or action.get("action") or "wait")
    result = {key: value for key, value in action.items() if key != "action"}
    if kind in ("press", "key"):
        kind, keys = "hotkey", action.get("keys") or action.get("key")
        result["keys"] = keys if isinstance(keys, list) else [keys]
    result["type"] = kind
    if kind not in _POINTER_ACTIONS:
        return result
    element = _find_element(action, observation)
    if element is not None:
        result["x"], result["y"] = _middle(element["rectangle"])
        result["named"] = str(element.get("name") or "")
    elif action.get("x") is not None and action.get("y") is not None:
        result["x"], result["y"] = _from_scale(action["x"], action["y"], observation)
    elif kind != "scroll":
        raise ValueError("a click needs x and y on the 0 to 1000 scale, or the number or name of a listed element")
    if kind == "drag":
        if action.get("to_x") is None or action.get("to_y") is None:
            raise ValueError("a drag needs to_x and to_y")
        result["to_x"], result["to_y"] = _from_scale(action["to_x"], action["to_y"], observation)
    return result


def name_of(control: dict[str, Any]) -> str:
    return " ".join(str(control.get("name") or "").split())  # a label over two lines reads as one


def controls_at(x: int, y: int, controls: list[dict[str, Any]]) -> list[str]:
    """The names of every control under a point (in screen pixels), the smallest first: a price inside a button does not hide the button."""
    under = [
        item for item in controls
        if (box := item.get("rectangle")) and box["left"] <= x <= box["right"] and box["top"] <= y <= box["bottom"]
    ]
    under.sort(key=lambda item: (item["rectangle"]["right"] - item["rectangle"]["left"]) * (item["rectangle"]["bottom"] - item["rectangle"]["top"]))
    return [name for item in under if (name := name_of(item))]


def _most_useful(controls: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """What the model is shown: the things that can be acted on first, then text, in the order they stand on the screen."""
    actable = [item for item in controls if item.get("control_type") in _ACTABLE]
    chosen = actable[:limit]
    chosen += [item for item in controls if item.get("control_type") not in _ACTABLE][: limit - len(chosen)]
    return sorted(chosen, key=lambda item: (item["rectangle"]["top"], item["rectangle"]["left"]))


def _focused() -> str:
    """The name of what has the keyboard, or ""."""
    try:
        from pywinauto.uia_defines import IUIA

        return " ".join(str(IUIA().iuia.GetFocusedElement().CurrentName or "").split())
    except Exception:  # noqa: BLE001 - not knowing is handled by the caller, which reads the whole window
        return ""


def describe(action: dict[str, Any], observation: dict[str, Any] | None = None) -> str:
    """One line for the record of what was done, in the model's own units."""
    kind = str(action.get("type") or action.get("action") or "wait")
    target = ""
    if action.get("element") is not None and observation is not None:
        element = _find_element(action, observation, strict=False)
        target = f" element {action['element']}" + (f" '{str(element.get('name') or '')[:40]}'" if element else "")
    elif action.get("x") is not None:
        target = f" at ({action.get('x')}, {action.get('y')})"
    elif action.get("name"):
        target = f" '{str(action['name'])[:40]}'"
    if kind == "type":
        return f"type {str(action.get('text'))[:80]!r}"
    if kind in ("hotkey", "press", "key"):
        return f"press {action.get('keys') or action.get('key')}"
    if kind == "scroll":
        return f"scroll {action.get('clicks')}{target}"
    if kind in ("launch_app", "open_path", "focus_window"):
        return f"{kind} {action.get('app') or action.get('path') or action.get('title_contains')}"
    return f"{kind}{target}"


def changed(before: str | None, after: str | None) -> str:
    """What happened on the screen between two pictures, said in words. Code computes it, so a model cannot tell itself that an action worked."""
    try:
        from PIL import Image, ImageChops

        with Image.open(str(before)) as first, Image.open(str(after)) as second:
            if first.size != second.size:
                return "the screen changed"
            difference = ImageChops.difference(first.convert("L"), second.convert("L")).point(lambda value: 255 if value > 30 else 0)
            box = difference.getbbox()
    except (OSError, ValueError, ImportError):
        return "it is not known whether the screen changed"
    thin = max(4, difference.width // 500)  # a blinking text cursor: a few pixels wide and about a line tall
    if box is None or difference.histogram()[255] < 20 or (box[2] - box[0] <= thin and box[3] - box[1] <= thin * 20):
        return "nothing on the screen changed"
    if difference.histogram()[255] > difference.width * difference.height * 0.4:
        return "most of the screen changed"
    return f"the screen changed around ({_to_scale((box[0] + box[2]) // 2, difference.width)}, {_to_scale((box[1] + box[3]) // 2, difference.height)})"


def model_image(path: str) -> str:
    """The picture to give a model: the screenshot itself, or a smaller copy of it when the screen is large."""
    try:
        from PIL import Image

        with Image.open(path) as image:
            if max(image.size) <= MODEL_IMAGE_SIDE:
                return path
            image.thumbnail((MODEL_IMAGE_SIDE, MODEL_IMAGE_SIDE))
            source = Path(path)
            smaller = source.with_name(f"{source.stem}_model.png")
            image.save(smaller)
            return str(smaller)
    except (OSError, ValueError, ImportError):
        return path


def _find_element(action: dict[str, Any], observation: dict[str, Any], *, strict: bool = True) -> dict[str, Any] | None:
    elements = [item for item in observation.get("ui_tree") or [] if isinstance(item, dict)]
    number = action.get("element")
    if isinstance(number, str) and number.strip().isdigit():
        number = int(number)
    if isinstance(number, int):
        if 1 <= number <= len(elements) and elements[number - 1].get("rectangle"):
            return elements[number - 1]
        if strict:
            raise ValueError(f"there is no element {number} on this screen")
        return None
    # A name, in whatever word the model used for it. A position given with it wins: it says which of several alike is meant.
    name = str(action.get("name") or (number if isinstance(number, str) else "") or action.get("target") or "").strip().lower()
    if not name or (action.get("x") is not None and action.get("y") is not None):
        return None
    placed = [item for item in elements if item.get("rectangle")]
    found = [item for item in placed if str(item.get("name") or "").strip().lower() == name] or [item for item in placed if name in str(item.get("name") or "").lower()]
    if found:
        return found[0]
    if strict:
        raise ValueError(f"there is no element named {name!r} on this screen")
    return None


def _middle(rectangle: dict[str, int]) -> tuple[int, int]:
    return int((rectangle["left"] + rectangle["right"]) / 2), int((rectangle["top"] + rectangle["bottom"]) / 2)


def _to_scale(offset: float, length: int) -> int:
    return max(0, min(SCALE, round(offset * SCALE / length))) if length else 0


def _from_scale(x: Any, y: Any, observation: dict[str, Any]) -> tuple[int, int]:
    try:
        x, y = float(x), float(y)
    except (TypeError, ValueError):
        raise ValueError(f"x and y must be numbers from 0 to {SCALE}, not {x!r} and {y!r}") from None
    if not (0 <= x <= SCALE and 0 <= y <= SCALE):
        raise ValueError(f"x and y are on a 0 to {SCALE} scale of the picture; ({x:g}, {y:g}) is outside it")
    box = screen_box(observation)
    return box["left"] + min(box["width"] - 1, round(x * box["width"] / SCALE)), box["top"] + min(box["height"] - 1, round(y * box["height"] / SCALE))


# ---- Windows ---------------------------------------------------------------------------------------------------------------------------------------


def _dpi_aware() -> None:
    """Make screen pixels, element rectangles and cursor positions the same pixels on a scaled display."""
    global _dpi_ready
    if _dpi_ready or os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # per monitor
    except (AttributeError, OSError):
        logger.debug("per-monitor DPI awareness unavailable", exc_info=True)
    _dpi_ready = True


def _capture(path: Path) -> list[dict[str, int]]:
    try:
        from mss import mss
        from PIL import Image

        with mss() as sct:
            image = sct.grab(sct.monitors[0])  # every monitor, as one picture
            Image.frombytes("RGB", image.size, image.rgb).save(path, format="PNG")
            return [{"index": index, "left": m["left"], "top": m["top"], "width": m["width"], "height": m["height"]} for index, m in enumerate(sct.monitors)]
    except Exception:  # noqa: BLE001 - mss is optional; Pillow alone captures the main screen
        from PIL import ImageGrab

        image = ImageGrab.grab()
        image.save(path, format="PNG")
        return [{"index": 0, "left": 0, "top": 0, "width": image.width, "height": image.height}]


def cover(path: Path, rectangles: list[dict[str, int]], box: dict[str, int]) -> None:
    """Black out password fields in the picture itself, before anything reads it or sends it anywhere."""
    if not rectangles:
        return
    from PIL import Image, ImageDraw

    with Image.open(path) as opened:
        image = opened.convert("RGB")
    draw = ImageDraw.Draw(image)
    for rectangle in rectangles:
        draw.rectangle([rectangle["left"] - box["left"], rectangle["top"] - box["top"], rectangle["right"] - box["left"], rectangle["bottom"] - box["top"]], fill="black")
    image.save(path, format="PNG")


def _windows() -> tuple[list[str], str, int]:
    """The titles of the open windows, the title of the one in front, and its handle."""
    try:
        user32 = ctypes.windll.user32
        titles: list[str] = []

        def title_of(handle: int) -> str:
            buffer = ctypes.create_unicode_buffer(200)
            user32.GetWindowTextW(handle, buffer, 200)
            return buffer.value

        @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
        def each(handle, _):
            if user32.IsWindowVisible(ctypes.c_void_p(handle)) and (title := title_of(ctypes.c_void_p(handle))):
                titles.append(title)
            return len(titles) < 20

        user32.EnumWindows(each, 0)
        user32.GetForegroundWindow.restype = ctypes.c_void_p
        front = user32.GetForegroundWindow() or 0
        return titles, title_of(ctypes.c_void_p(front)) if front else "", int(front)
    except (AttributeError, OSError):
        logger.debug("window list unavailable", exc_info=True)
        return [], "", 0


def _elements(handle: int, box: dict[str, int], limit: int) -> tuple[list[dict[str, Any]], list[dict[str, int]]]:
    """The controls of one window that are on the screen (at most ``limit``), and where all its password fields are, read with one cached UI Automation query.
    A window run as administrator answers with none."""
    from pywinauto.uia_defines import IUIA

    uia = IUIA()
    automation, ids = uia.iuia, uia.UIA_dll
    cache = automation.CreateCacheRequest()
    for prop in (ids.UIA_NamePropertyId, ids.UIA_ControlTypePropertyId, ids.UIA_BoundingRectanglePropertyId, ids.UIA_IsOffscreenPropertyId, ids.UIA_IsPasswordPropertyId):
        cache.AddProperty(prop)
    # Only what is on the screen: thousands of scrolled-past rows must not use up the number read before a button further down is reached.
    wanted = automation.CreateAndCondition(
        automation.CreatePropertyCondition(ids.UIA_IsControlElementPropertyId, True), automation.CreatePropertyCondition(ids.UIA_IsOffscreenPropertyId, False),
    )
    found = automation.ElementFromHandle(handle).FindAllBuildCache(ids.TreeScope_Descendants, wanted, cache)
    actable: list[dict[str, Any]] = []
    texts: list[dict[str, Any]] = []
    # Asked for by themselves, so that a box far down a long window is covered too.
    hidden = automation.ElementFromHandle(handle).FindAllBuildCache(ids.TreeScope_Descendants, automation.CreatePropertyCondition(ids.UIA_IsPasswordPropertyId, True), cache)
    boxes = [hidden.GetElement(index).CachedBoundingRectangle for index in range(hidden.Length)]
    passwords = [{"left": int(box_.left), "top": int(box_.top), "right": int(box_.right), "bottom": int(box_.bottom)} for box_ in boxes]
    for index in range(min(found.Length, _MAX_ELEMENTS_READ)):
        element = found.GetElement(index)
        if element.CachedIsOffscreen:
            continue
        rect = element.CachedBoundingRectangle
        rectangle = {"left": int(rect.left), "top": int(rect.top), "right": int(rect.right), "bottom": int(rect.bottom)}
        x, y = _middle(rectangle)
        if rectangle["right"] <= rectangle["left"] or rectangle["bottom"] <= rectangle["top"]:
            continue
        if not (box["left"] <= x < box["left"] + box["width"] and box["top"] <= y < box["top"] + box["height"]):
            continue
        kind = uia.known_control_type_ids.get(element.CachedControlType, "")
        name = element.CachedName or ""
        entry: dict[str, Any] = {"name": name, "control_type": kind, "rectangle": rectangle}
        if element.CachedIsPassword:
            entry["password"] = True
        if kind in _ACTABLE:
            actable.append(entry)
        elif name and kind == "Text":
            texts.append(entry)
    chosen = actable[:limit]
    chosen += texts[: limit - len(chosen)]
    return sorted(chosen, key=lambda item: (item["rectangle"]["top"], item["rectangle"]["left"])), passwords


def _type_unicode(text: str) -> None:
    """Type any text, whatever the keyboard layout, by sending each character itself."""
    from ctypes import wintypes

    class Key(ctypes.Structure):
        _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

    class Mouse(ctypes.Structure):  # only so that the union has the size Windows expects
        _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]

    class Union(ctypes.Union):
        _fields_ = [("key", Key), ("mouse", Mouse)]

    class Input(ctypes.Structure):
        _fields_ = [("type", wintypes.DWORD), ("union", Union)]

    def send(virtual: int, scan: int, flags: int) -> None:
        event = Input(type=1, union=Union(key=Key(virtual, scan, flags, 0, 0)))
        ctypes.windll.user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(event))

    unicode_flag, up_flag = 0x0004, 0x0002
    for character in text.replace("\r\n", "\n"):
        if character in ("\n", "\t"):
            virtual = 0x0D if character == "\n" else 0x09
            send(virtual, 0, 0)
            send(virtual, 0, up_flag)
            continue
        units = character.encode("utf-16-le")
        for offset in range(0, len(units), 2):
            code = int.from_bytes(units[offset : offset + 2], "little")
            send(0, code, unicode_flag)
            send(0, code, unicode_flag | up_flag)
        time.sleep(0.005)


def _wheel(clicks: int) -> None:
    ctypes.windll.user32.mouse_event(0x0800, 0, 0, ctypes.c_long(clicks * _WHEEL_STEP), 0)


def _focus_window(title_contains: str) -> dict[str, Any]:
    from pywinauto import Desktop

    wanted = title_contains.lower()
    for window in Desktop(backend="uia").windows(visible_only=True):
        if wanted in window.window_text().lower():
            window.set_focus()
            return {"ok": True, "summary": f"Focused window {window.window_text()}."}
    raise ValueError(f"no visible window matches {title_contains!r}")


def _inside_roots(value: str, allowed_roots: list[str]) -> Path:
    path = Path(value).expanduser().resolve()
    if not allowed_roots:
        return path
    roots = [Path(root).expanduser().resolve() for root in allowed_roots]
    if not any(root == path or root in path.parents for root in roots):
        raise ValueError(f"path is outside configured computer-use roots: {path}")
    return path


def _check_app(app: str, allowed_apps: list[str]) -> None:
    if allowed_apps and Path(app).name.lower() not in {Path(item).name.lower() for item in allowed_apps}:
        raise ValueError(f"app is not allowed: {app}")


def _desktop_box() -> tuple[int, int, int, int]:
    """Left, top, width and height of the whole desktop, over every monitor, in screen pixels."""
    _dpi_aware()
    metric = ctypes.windll.user32.GetSystemMetrics
    return metric(76), metric(77), metric(78), metric(79)


def _pyautogui():
    try:
        import pyautogui
    except ImportError as exc:
        raise RuntimeError("pyautogui is required for desktop control actions") from exc
    return pyautogui
