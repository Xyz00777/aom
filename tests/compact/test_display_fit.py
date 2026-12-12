"""Display-level guards for terminal resize / panel overflow.

Two independent invariants live here:

1. **Height clamp** — ``Display`` must never write a status block taller
   than the visible screen. If a caller hands it oversized content
   anyway, it keeps the bottom (status line) and drops leading rows so
   the terminal never scrolls the panel into scrollback.

2. **Width-change rewind** — the previously drawn block's height must be
   re-measured at the new width before rewinding. Modern terminals
   reflow wrapped lines on resize; using the pre-resize row count could
   land the cursor below the real top and leave a stale fragment behind.
"""

from __future__ import annotations

import io
from contextlib import redirect_stdout

import pytest

from ansible_aom.compact import display as display_module
from ansible_aom.compact.display import Display, _row_count

BSU = "\x1b[?2026h"
ESU = "\x1b[?2026l"


def _force_terminal(monkeypatch: pytest.MonkeyPatch, cols: int, rows: int) -> None:
    size = type(
        "Size",
        (),
        {
            "columns": cols,
            "lines": rows,
            "__iter__": lambda self: iter((cols, rows)),
        },
    )()
    monkeypatch.setattr(display_module.shutil, "get_terminal_size", lambda *a, **k: size)
    monkeypatch.setattr(display_module, "_terminal_width", lambda: cols)


def test_oversized_panel_is_clamped_to_terminal_height(monkeypatch: pytest.MonkeyPatch) -> None:
    _force_terminal(monkeypatch, cols=80, rows=24)
    content = "\n".join(f"line{i}" for i in range(40))

    display = Display(is_tty=True)
    buf = io.StringIO()
    with redirect_stdout(buf):
        display.start()
        display.update(content)

    assert _row_count(display._last_rendered, 80) <= 23
    assert display._status_rows <= 23
    # Bottom line (the status bar in production) is preserved.
    assert display._last_rendered.split("\n")[-1] == "line39"


def test_width_shrink_reflows_previous_block_before_rewind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_terminal(monkeypatch, cols=200, rows=40)
    content = "x" * 150  # 1 row at 200 cols, 2 rows at 80 cols

    display = Display(is_tty=True)
    with redirect_stdout(io.StringIO()):
        display.start()
        display.update(content)
    assert display._status_rows == 1

    # Shrink the terminal; the previously drawn block now wraps to 2 rows.
    _force_terminal(monkeypatch, cols=80, rows=40)
    display._last_status_update_time = 0.0  # bypass the 250ms throttle

    buf = io.StringIO()
    with redirect_stdout(buf):
        display.update()

    out = buf.getvalue()
    # Rewind must move up 2-1 = 1 row, not 1-1 = 0.
    assert "\x1b[1F" in out, f"expected reflow-aware rewind, got:\n{out!r}"
    assert display._status_rows == 2


def test_width_grow_reflows_previous_block_before_rewind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _force_terminal(monkeypatch, cols=80, rows=40)
    content = "x" * 150  # 2 rows at 80 cols, 1 row at 200 cols

    display = Display(is_tty=True)
    with redirect_stdout(io.StringIO()):
        display.start()
        display.update(content)
    assert display._status_rows == 2

    _force_terminal(monkeypatch, cols=200, rows=40)
    display._last_status_update_time = 0.0

    buf = io.StringIO()
    with redirect_stdout(buf):
        display.update()

    out = buf.getvalue()
    # Grown back to 1 row: no cursor-up rewind is needed.
    assert "\x1b[1F" not in out, f"stale rewind after growing:\n{out!r}"
    assert display._status_rows == 1
