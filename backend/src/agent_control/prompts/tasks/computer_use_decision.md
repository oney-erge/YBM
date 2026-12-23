Goal:
${objective}

What you did so far, oldest first:
${history}

Notes you kept:
${notes}

Screen information:
${observation}

Reply with one JSON object only:
{"seen": "what the screen shows now that matters, and whether the last action worked", "left": "which parts of the goal are still not done", "note": "a value on this screen you will need later, or empty", "action": {...}}

Actions:
- {"type": "click", "element": 3} or {"type": "click", "x": 500, "y": 500}; also double_click and right_click
- {"type": "type", "text": "..."} types into the field that has the focus, so click the field first
- {"type": "hotkey", "keys": ["ctrl", "a"]}, also for one key: ["enter"], ["tab"], ["esc"]
- {"type": "scroll", "clicks": -3} scrolls down (a positive number scrolls up); x and y are optional
- {"type": "drag", "x": 100, "y": 100, "to_x": 400, "to_y": 100}
- {"type": "wait", "seconds": 2}
- {"type": "focus_window", "title_contains": "..."}
- {"type": "launch_app", "app": "notepad"}
- {"type": "open_path", "path": "..."}
- {"type": "done"}

One action per reply. Choose done only when the screen or your record shows that every part of the goal is done.
