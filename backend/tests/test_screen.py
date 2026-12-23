"""One click unit, a numbered element list, and what changed between two pictures (tools/screen.py), and the record a desktop goal keeps of its own steps."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw

from agent_control.config import ComputerUseAdapterConfig
from agent_control.schemas import Capability, RiskLevel, ToolCallRequest
from agent_control.orchestration.autonomy import payment_in
from agent_control.tools import computer_use, screen
from agent_control.channels.live_card import newest_picture
from agent_control.tools.computer_use import ComputerUseAdapter

TWO_MONITORS = [{"index": 0, "left": -1920, "top": 0, "width": 4480, "height": 1440}]


def _element(name: str, left: int, top: int, right: int, bottom: int, **more: Any) -> dict[str, Any]:
    return {"name": name, "control_type": "Button", "rectangle": {"left": left, "top": top, "right": right, "bottom": bottom}, **more}


def test_positions_are_one_scale_in_and_out_at_any_screen_size_and_with_a_monitor_on_the_left() -> None:
    observation = {"monitors": TWO_MONITORS, "ui_tree": [_element("Save", -1900, 700, -1800, 740)]}
    shown = screen.view(observation)
    [element] = shown["elements"]
    assert element == {"id": 1, "type": "Button", "name": "Save", "x": 16, "y": 500}
    assert "rectangle" not in json.dumps(shown)  # a model never sees pixels, so it cannot answer in them

    by_number = screen.to_pixels({"type": "click", "element": 1}, observation)
    assert (by_number["x"], by_number["y"]) == (-1850, 720)
    by_position = screen.to_pixels({"type": "click", "x": 0, "y": 0}, observation)
    assert (by_position["x"], by_position["y"]) == (-1920, 0)
    corner = screen.to_pixels({"type": "drag", "x": 1000, "y": 1000, "to_x": 500, "to_y": 500}, observation)
    assert (corner["x"], corner["y"], corner["to_x"], corner["to_y"]) == (2559, 1439, 320, 720)


@pytest.mark.parametrize(
    "action, words",
    [
        ({"type": "click", "x": 1700, "y": 500}, "0 to 1000 scale"),
        ({"type": "click", "x": "left", "y": 5}, "must be numbers"),
        ({"type": "click"}, "needs x and y"),
        ({"type": "click", "element": 9}, "no element 9"),
        ({"type": "drag", "x": 1, "y": 2}, "needs to_x"),
    ],
)
def test_an_action_that_cannot_be_placed_is_refused_in_words_the_model_can_use(action, words) -> None:
    with pytest.raises(ValueError, match=words):
        screen.to_pixels(action, {"monitors": TWO_MONITORS, "ui_tree": []})


def test_one_key_and_a_scroll_without_a_position_are_understood() -> None:
    observation = {"monitors": TWO_MONITORS}
    assert screen.to_pixels({"type": "press", "key": "enter"}, observation) == {"type": "hotkey", "key": "enter", "keys": ["enter"]}
    assert screen.to_pixels({"type": "scroll", "clicks": -3}, observation) == {"type": "scroll", "clicks": -3}


def _picture(path: Path, box: tuple[int, int, int, int] | None = None) -> str:
    image = Image.new("RGB", (1000, 1000), "white")
    if box:
        ImageDraw.Draw(image).rectangle(box, fill="black")
    image.save(path)
    return str(path)


def test_what_changed_is_computed_from_the_two_pictures(tmp_path) -> None:
    blank = _picture(tmp_path / "a.png")
    assert screen.changed(blank, _picture(tmp_path / "b.png")) == "nothing on the screen changed"
    assert screen.changed(blank, _picture(tmp_path / "c.png", (10, 10, 11, 40))) == "nothing on the screen changed"  # a text cursor
    assert screen.changed(blank, _picture(tmp_path / "d.png", (700, 100, 900, 200))) == "the screen changed around (800, 150)"
    assert screen.changed(blank, _picture(tmp_path / "f.png", (300, 300, 310, 310))) == "the screen changed around (305, 305)"  # a ticked box
    assert screen.changed(blank, _picture(tmp_path / "e.png", (0, 0, 999, 999))) == "most of the screen changed"
    assert screen.changed(blank, str(tmp_path / "missing.png")) == "it is not known whether the screen changed"


def test_a_large_screen_is_shown_to_the_model_as_a_smaller_copy(tmp_path) -> None:
    large = tmp_path / "large.png"
    Image.new("RGB", (3840, 2160), "white").save(large)
    with Image.open(screen.model_image(str(large))) as shown:
        assert shown.size == (1920, 1080)
    small = _picture(tmp_path / "small.png")
    assert screen.model_image(small) == small


class _Desk:
    """A screen with one button that does nothing when clicked, and a mouse that can be taken."""

    def __init__(self, *, takes_mouse_after: int = 99) -> None:
        self.actions: list[dict[str, Any]] = []
        self.takes_mouse_after = takes_mouse_after
        self.observed = 0

    def observe(self, screenshot_path: Path, *, include_ui_tree: bool, max_ui_elements: int) -> dict[str, Any]:
        self.observed += 1
        _picture(screenshot_path.with_suffix(f".{self.observed}.png"))
        return {
            "screenshot_path": str(screenshot_path.with_suffix(f".{self.observed}.png")),
            "monitors": [{"left": 0, "top": 0, "width": 1000, "height": 1000}],
            "active_window": {"title": "Demo"},
            "ui_tree": [_element("Save", 100, 100, 200, 140)],
        }

    def cursor(self) -> dict[str, int]:
        return {"x": 900, "y": 900} if self.observed > self.takes_mouse_after else {"x": 150, "y": 120}

    def execute_action(self, action: dict[str, Any], config: ComputerUseAdapterConfig) -> dict[str, Any]:
        self.actions.append(action)
        return {"ok": True}


class _Says:
    def __init__(self, *replies: Any) -> None:
        self.replies, self.prompts = list(replies), []

    async def generate_multimodal_text(self, system_prompt: str, user_prompt: str, image_paths: list[str]) -> str:
        self.prompts.append(user_prompt)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        return reply if isinstance(reply, str) else json.dumps(reply)


async def _work(tmp_path, desk: _Desk, model: _Says, max_steps: int = 12) -> dict[str, Any]:
    config = ComputerUseAdapterConfig(enabled=True, screenshot_dir=str(tmp_path / "shots"), step_delay_seconds=0)
    request = ToolCallRequest(
        task_id="t", tool_name="computer.use", capability=Capability.DESKTOP_CONTROL, risk_level=RiskLevel.CRITICAL,
        input={"operation": "run_goal", "objective": "press Save", "max_steps": max_steps},
    )
    result = await ComputerUseAdapter(config, provider=model, backend=desk).execute(request)
    assert result.status.value == "succeeded", result.error
    return result.output


@pytest.mark.asyncio
async def test_each_step_is_told_what_the_steps_before_it_did_and_an_action_that_does_nothing_three_times_stops_the_goal(tmp_path) -> None:
    desk = _Desk()
    model = _Says({"seen": "a Save button", "note": "order 71", "action": {"type": "click", "element": 1}})
    output = await _work(tmp_path, desk, model)

    assert len(desk.actions) == 3 and output["completed"] is False
    assert "changed nothing three times" in output["final_summary"]
    second, third = model.prompts[1], model.prompts[2]
    assert "1. click element 1 'Save': nothing on the screen changed | you saw: a Save button" in second
    assert "do something else" in third and "- order 71" in third


@pytest.mark.asyncio
async def test_the_goal_lets_go_of_the_screen_when_the_mouse_is_taken(tmp_path) -> None:
    desk = _Desk(takes_mouse_after=2)  # one look to decide, one just before the click
    output = await _work(tmp_path, desk, _Says({"action": {"type": "click", "x": 150, "y": 120}}))
    assert len(desk.actions) == 1 and "mouse was moved" in output["final_summary"] and output["completed"] is False


@pytest.mark.asyncio
async def test_an_unreadable_reply_is_noted_and_the_third_in_a_row_ends_the_goal(tmp_path) -> None:
    model = _Says("I will click it")
    output = await _work(tmp_path, _Desk(), model)
    assert len(model.prompts) == 3 and "could not be read" in output["final_summary"]
    assert "not the JSON object asked for" in model.prompts[1]


@pytest.mark.asyncio
async def test_done_ends_the_goal_and_what_the_model_cannot_place_is_said_back_to_it(tmp_path) -> None:
    model = _Says({"action": {"type": "click", "element": 4}}, {"seen": "Saved", "action": {"type": "done"}})
    desk = _Desk()
    output = await _work(tmp_path, desk, model)
    assert output["completed"] is True and output["final_summary"] == "Saved" and desk.actions == []
    assert "there is no element 4 on this screen" in model.prompts[1]


@pytest.mark.asyncio
async def test_one_action_says_what_it_changed_when_both_pictures_are_taken_at_once(tmp_path) -> None:
    """Each picture is written where the adapter says, as the real screen does it: two in the same second must not be one file."""

    class Switch(_Desk):
        def observe(self, screenshot_path: Path, *, include_ui_tree: bool, max_ui_elements: int) -> dict[str, Any]:
            image = Image.new("RGB", (1000, 1000), "white")
            if self.actions:
                ImageDraw.Draw(image).rectangle([100, 100, 200, 140], fill="black")
            image.save(screenshot_path)
            return {"screenshot_path": str(screenshot_path), "monitors": [{"left": 0, "top": 0, "width": 1000, "height": 1000}], "ui_tree": []}

    config = ComputerUseAdapterConfig(enabled=True, screenshot_dir=str(tmp_path / "shots"))
    request = ToolCallRequest(
        task_id="t", tool_name="computer.use", capability=Capability.DESKTOP_CONTROL, risk_level=RiskLevel.CRITICAL,
        input={"operation": "act", "action": {"type": "click", "x": 150, "y": 120}},
    )
    result = await ComputerUseAdapter(config, backend=Switch()).execute(request)
    assert result.output["final_summary"].endswith("After it, the screen changed around (150, 120).")


@pytest.mark.asyncio
async def test_a_goal_stops_before_a_click_that_spends_money(tmp_path) -> None:
    class Shop(_Desk):
        def observe(self, screenshot_path: Path, *, include_ui_tree: bool, max_ui_elements: int) -> dict[str, Any]:
            return {**super().observe(screenshot_path, include_ui_tree=include_ui_tree, max_ui_elements=max_ui_elements),
                    "ui_tree": [_element("Place your order", 100, 100, 200, 140)]}

    for click in ({"type": "click", "element": 1}, {"type": "click", "x": 150, "y": 120}):
        desk = Shop()
        output = await _work(tmp_path, desk, _Says({"action": click}))
        assert desk.actions == [] and "needs your yes" in output["final_summary"]


@pytest.mark.asyncio
async def test_pressing_an_order_button_by_its_number_is_judged_by_its_name(tmp_path) -> None:
    from agent_control.orchestration.autonomy import payment_reason

    class Shop(_Desk):
        def observe(self, screenshot_path: Path, *, include_ui_tree: bool, max_ui_elements: int) -> dict[str, Any]:
            return {**super().observe(screenshot_path, include_ui_tree=include_ui_tree, max_ui_elements=max_ui_elements),
                    "ui_tree": [_element("Place your order", 100, 100, 200, 140)]}

    desk = Shop()
    adapter = ComputerUseAdapter(ComputerUseAdapterConfig(enabled=True, screenshot_dir=str(tmp_path / "shots"), step_delay_seconds=0), backend=desk)

    def request(**action) -> ToolCallRequest:
        return ToolCallRequest(task_id="t", tool_name="computer.use", capability=Capability.DESKTOP_CONTROL, risk_level=RiskLevel.CRITICAL,
                               input={"operation": "act", "action": action})

    unseen = await adapter.execute(request(type="click", element=1))  # nothing looked at yet, so no approval could have named the button
    assert unseen.status.value == "failed" and desk.actions == []

    asked = request(type="click", element=1)
    assert payment_reason(asked) is None
    named = adapter.lands_on(asked)
    assert named == "Place your order"
    approved = asked.model_copy(update={"input": {**asked.input, "lands_on": named}})
    assert "place your order" in payment_reason(approved)
    assert (await adapter.execute(approved)).status.value == "succeeded" and len(desk.actions) == 1


def test_a_picture_is_covered_before_it_has_its_name_and_is_kept_home_when_the_boxes_cannot_be_read(tmp_path, monkeypatch) -> None:
    from PIL import Image

    def capture(path):
        Image.new("RGB", (100, 100), "white").save(path, format="PNG")
        assert not list(tmp_path.glob(f"{path.name[:2]}_*.png"))  # nothing the live card could send yet
        return [{"index": 0, "left": 0, "top": 0, "width": 100, "height": 100}]

    monkeypatch.setattr(screen, "_capture", capture)
    monkeypatch.setattr(screen, "_dpi_aware", lambda: None)
    monkeypatch.setattr(screen, "_windows", lambda: (["Sign in"], "Sign in", 1))
    monkeypatch.setattr(screen, "_elements", lambda *args: ([], [{"left": 10, "top": 10, "right": 50, "bottom": 30}]))
    monkeypatch.setattr(screen.WindowsScreen, "cursor", lambda self: None)
    shown = screen.WindowsScreen().observe(tmp_path / "t1_a.png", include_ui_tree=True, max_ui_elements=10)
    with Image.open(shown["screenshot_path"]) as picture:
        assert picture.getpixel((20, 20)) == (0, 0, 0)
    assert newest_picture("t1", [tmp_path]) == tmp_path / "t1_a.png"

    def unreadable(*args):
        raise OSError("no controls")

    monkeypatch.setattr(screen, "_elements", unreadable)
    shown = screen.WindowsScreen().observe(tmp_path / "t2_a.png", include_ui_tree=True, max_ui_elements=10)
    assert shown["screenshot_path"].endswith("t2_a_unchecked.png") and newest_picture("t2", [tmp_path]) is None


class _Page(_Desk):
    """A desktop whose controls can change between two looks."""

    def __init__(self, *controls: dict[str, Any], shown: int = 80, **more: Any) -> None:
        super().__init__()
        self.controls, self.shown, self.more = list(controls), shown, more

    def observe(self, screenshot_path: Path, *, include_ui_tree: bool, max_ui_elements: int) -> dict[str, Any]:
        seen = super().observe(screenshot_path, include_ui_tree=include_ui_tree, max_ui_elements=max_ui_elements)
        return {**seen, "controls": list(self.controls), "ui_tree": self.controls[: self.shown] if include_ui_tree else [], **self.more}


@pytest.mark.parametrize(
    "desk, action",
    [
        (_Page(_element("Place your order", 100, 100, 200, 140), shown=0), {"type": "click", "x": 150, "y": 120}),  # not in the model's list
        (_Page(_element("Place your order", 100, 100, 200, 140)), {"type": "drag", "x": 150, "y": 120, "to_x": 150, "to_y": 120}),
        (_Page(_element("Buy now $49", 100, 100, 200, 140), _element("$49", 140, 110, 160, 130)), {"type": "click", "x": 150, "y": 120}),
        (_Page(_element("Place your\norder", 100, 100, 200, 140)), {"type": "click", "x": 150, "y": 120}),
        (_Page(_element("Place your order", 100, 100, 200, 140)), {"type": "hotkey", "keys": ["enter"]}),
        (_Page(_element("Card number", 100, 100, 200, 140)), {"type": "type", "text": "go\n"}),
        (_Page(_element("OK", 100, 100, 200, 140), elements_problem="no answer"), {"type": "click", "x": 150, "y": 120}),
    ],
)
@pytest.mark.asyncio
async def test_every_way_of_pressing_a_buy_button_waits_for_the_owner(tmp_path, desk, action) -> None:
    output = await _work(tmp_path, desk, _Says({"action": action}), max_steps=2)
    assert desk.actions == [] and "needs your yes" in output["final_summary"]


@pytest.mark.asyncio
async def test_an_ordinary_key_or_link_on_a_page_with_a_subscribe_button_is_not_held(tmp_path) -> None:
    desk = _Page(_element("Subscribe", 100, 100, 200, 140), _element("Search", 300, 100, 400, 140))
    await _work(tmp_path, desk, _Says({"action": {"type": "hotkey", "keys": ["enter"]}}, {"completed": True}))
    assert len(desk.actions) == 1


@pytest.mark.asyncio
async def test_a_click_is_refused_when_the_screen_changed_after_it_was_asked_for(tmp_path) -> None:
    desk = _Page(_element("Next", 100, 100, 200, 140))
    adapter = ComputerUseAdapter(ComputerUseAdapterConfig(enabled=True, screenshot_dir=str(tmp_path / "shots"), step_delay_seconds=0), backend=desk)
    look = ToolCallRequest(task_id="t", tool_name="computer.use", capability=Capability.DESKTOP_CONTROL, risk_level=RiskLevel.CRITICAL,
                           input={"operation": "observe", "summarize": False})
    await adapter.execute(look)
    click = look.model_copy(update={"input": {"operation": "act", "action": {"type": "click", "x": 150, "y": 120}}})
    approved = click.model_copy(update={"input": {**click.input, "lands_on": adapter.lands_on(click)}})
    desk.controls = [_element("Delete account", 100, 100, 200, 140)]
    result = await adapter.execute(approved)
    assert result.status.value == "failed" and "Delete account" in str(result.error_message) and desk.actions == []


def test_the_card_for_a_click_says_what_it_presses_and_that_it_spends_money() -> None:
    from agent_control.human_text import describe_action

    click = {"operation": "act", "action": {"type": "click", "x": 1, "y": 1}}
    assert describe_action("computer.use", {**click, "lands_on": "Place your order"}) == "THIS SPENDS MONEY. Click on your computer, on 'Place your order'"
    assert describe_action("computer.use", {**click, "lands_on": "Next"}) == "Click on your computer, on 'Next'"


def _text(name: str, left: int, top: int, right: int, bottom: int) -> dict[str, Any]:
    return {**_element(name, left, top, right, bottom), "control_type": "Text"}


def _on_a_page(action: dict[str, Any], *controls: dict[str, Any], focused: str = "Email", under=None) -> str | None:
    return computer_use._spends(action, {"controls": list(controls), "focused": focused}, under)[1]


@pytest.mark.parametrize("action", [
    {"type": "type", "text": " "}, {"type": "type", "text": "\t "}, {"type": "type", "text": "hello world"},
    {"type": "hotkey", "keys": [" "]}, {"type": "hotkey", "keys": ["\n"]}, {"type": "hotkey", "keys": ["\r"]},
])
def test_space_and_enter_under_any_name_are_judged(action) -> None:
    assert _on_a_page(action, _element("Place your order", 100, 100, 200, 140), focused="Place your order")


@pytest.mark.parametrize("label", ["Order now", "Purchase", "Start free trial", "Add card", "Subscribe and pay now", "Pay $45.00", "Buy with 1-Click"])
def test_enter_in_a_field_is_held_when_the_window_has_a_button_that_pays(label) -> None:
    assert _on_a_page({"type": "type", "text": "me@example.com\t\n"}, _element(label, 100, 100, 200, 140))


def test_what_a_page_only_says_does_not_hold_enter() -> None:
    calm = [
        _text("Enter the security code we texted", 0, 0, 90, 20), _text("Password expiration: 90 days", 0, 30, 90, 50),
        {**_element("Purchase history", 0, 60, 90, 80), "control_type": "Hyperlink"}, _element("Subscribe", 0, 90, 90, 110), _element("Checkout", 0, 120, 90, 140),
    ]
    assert _on_a_page({"type": "hotkey", "keys": ["enter"]}, *calm) is None
    labelled = [_element("", 100, 100, 200, 140), _text("Place your order", 110, 110, 190, 130)]  # a button labelled by the text inside it
    assert _on_a_page({"type": "hotkey", "keys": ["enter"]}, *labelled)


@pytest.mark.parametrize("label", ["Pay $45.00", "Pay", "Buy", "Confirm and pay", "Buy with 1-Click"])
def test_a_click_on_a_button_that_only_says_pay_or_buy_is_held(label) -> None:
    assert _on_a_page({"type": "click", "x": 150, "y": 120}, _element(label, 100, 100, 200, 140))
    assert payment_in("browser.control", {"operation": "click", "text": label})


def test_a_button_in_a_window_behind_is_seen_by_what_is_under_the_click() -> None:
    assert _on_a_page({"type": "click", "x": 5, "y": 5}) is None
    assert _on_a_page({"type": "click", "x": 5, "y": 5}, under=lambda x, y: ["Place your order"])


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, told", [("Edit", True), ("Button", False)])
async def test_a_click_on_a_text_field_that_shows_nothing_says_to_type(tmp_path, kind, told) -> None:
    class Field(_Desk):
        def observe(self, screenshot_path: Path, *, include_ui_tree: bool, max_ui_elements: int) -> dict[str, Any]:
            seen = super().observe(screenshot_path, include_ui_tree=include_ui_tree, max_ui_elements=max_ui_elements)
            return {**seen, "ui_tree": [_element("Code", 100, 100, 200, 140, control_type=kind)]}

    model = _Says({"seen": "a Code box", "action": {"type": "click", "element": 1}}, {"action": {"type": "done"}})
    await _work(tmp_path, Field(), model)

    assert ("nothing on the screen changed; it is a text field and has the focus now: type into it" in model.prompts[1]) is told
