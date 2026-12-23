"""Keep the computer awake while a long job runs or a task is being worked on, and let it sleep again when neither is.

A campaign (a survey for a night, a research for hours) stops being a background job the moment Windows goes to sleep with it half done. The owner said a campaign may keep the PC awake
(11/19), so while a job of any kind but a watch is running, the process asks Windows not to sleep (`SetThreadExecutionState`, the call a video player makes); when the last such job ends,
pauses or fails, the request is withdrawn. It keeps the system awake, not the screen: the display may turn off. It is a no-op away from Windows.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable

logger = logging.getLogger(__name__)

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002

#: What each holder asks for, for each system call. A call replaces what was asked before, so every holder's wish is said together.
_HOLDERS: dict[int, dict[str, int]] = {}


def _windows_setter(flags: int) -> None:
    import ctypes

    ctypes.windll.kernel32.SetThreadExecutionState(flags)  # type: ignore[attr-defined]


class KeepAwake:
    """`want(True)` while there is long work; `want(False)` when there is none. Only a change calls the system.

    ``display``: the screen is kept on too, so that the computer does not lock itself while it is being worked through the screen.
    """

    def __init__(self, setter: Callable[[int], None] | None = None, *, name: str = "jobs", display: bool = False) -> None:
        self._setter = setter if setter is not None else (_windows_setter if sys.platform == "win32" else None)
        self.name = name
        self._flags = ES_SYSTEM_REQUIRED | (ES_DISPLAY_REQUIRED if display else 0)

    @property
    def holding(self) -> bool:
        return self.name in _HOLDERS.get(id(self._setter), {})

    def want(self, awake: bool) -> None:
        if awake == self.holding or self._setter is None:
            return
        wanted = {name: flags for name, flags in _HOLDERS.get(id(self._setter), {}).items() if name != self.name}
        if awake:
            wanted[self.name] = self._flags
        together = ES_CONTINUOUS
        for flags in wanted.values():
            together |= flags
        try:
            self._setter(together)
            _HOLDERS[id(self._setter)] = wanted
            logger.info("keep_awake %s %s", self.name, "on" if awake else "off")
        except Exception:  # noqa: BLE001 - sleeping on a long job is a loss of time, never a failed job
            logger.warning("keep_awake_failed", exc_info=True)
