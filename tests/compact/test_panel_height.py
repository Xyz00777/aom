"""The live bottom panel must fit inside the terminal.

Regression for the terminal-shrink bug: when the tree + host table +
status bar together were taller than the window, every repaint wrote
more rows than the screen held. The terminal scrolled, and because the
rewind/clear can only reach rows still on screen, the rows pushed into
scrollback were never reclaimed — so each frame deposited another copy
of the panel's top (the tree) into scrollback.

The renderer must therefore budget the *whole* panel (tree + host table
+ status bar) against the terminal's row count, clipping the host table
with a visible footer rather than overflowing.
"""

from __future__ import annotations

import datetime as dt
import time

import pytest

from ansible_aom.compact.display import _row_count
from ansible_aom.compact.format import _strip_sgr
from ansible_aom.compact.renderer import CompactRenderer
from ansible_aom.core.models import (
    HostRunState,
    PlayDefinition,
    PlayRunState,
    RunState,
    Status,
    TaskRunState,
)


class _CapturingDisplay:
    """Minimal Display stand-in that records the last rendered content."""

    is_tty = True
    is_running = True

    def __init__(self) -> None:
        self.content = ""

    def start(self, *args: object, **kwargs: object) -> None:
        pass

    def stop(self) -> None:
        pass

    def clear(self) -> None:
        self.content = ""

    def update(self, content: str | None = None, **kwargs: object) -> None:
        if content is not None:
            self.content = content

    def print_log(self, *args: object, **kwargs: object) -> None:
        pass

    def flush_logs(self) -> None:
        pass


def _renderer_with_hosts(n_hosts: int) -> tuple[CompactRenderer, _CapturingDisplay]:
    hosts = [f"web{i}" for i in range(n_hosts)]
    state = RunState(playbook="main.yml")
    state.definitions = [
        PlayDefinition(id="1", name="deploy", hosts="all", resolved_hosts=hosts, tasks=[]),
    ]
    play = PlayRunState(play_id="p1", name="deploy", status=Status.RUNNING)
    running = TaskRunState(
        task_id="t1",
        name="Install firewalld before applying host firewall rules",
        status=Status.RUNNING,
    )
    now = dt.datetime.now(dt.timezone.utc)
    for host in hosts:
        running.hosts[host] = HostRunState(hostname=host, status=Status.RUNNING, start_time=now)
    play.tasks["t1"] = running
    for i, name in enumerate(
        [
            "Enable and start firewalld before applying host firewall rules",
            "Remove stale container NTP forwarding rules before host NTP",
            "Configure chrony",
            "Verify NTP sync",
        ],
        start=2,
    ):
        play.tasks[f"t{i}"] = TaskRunState(task_id=f"t{i}", name=name, status=Status.PENDING)
    state.plays["p1"] = play

    renderer = CompactRenderer(is_tty=False)
    renderer._state = state
    renderer._projection = None
    renderer._start_time = time.time() - 90
    renderer._playbook = "main.yml"
    renderer._args = []
    capture = _CapturingDisplay()
    renderer._display = capture
    return renderer, capture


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
    monkeypatch.setattr(
        "ansible_aom.compact.renderer.shutil.get_terminal_size",
        lambda *a, **k: size,
    )


@pytest.mark.parametrize(("rows", "cols"), [(24, 80), (24, 120), (30, 120), (40, 120)])
def test_live_panel_fits_terminal_height(
    monkeypatch: pytest.MonkeyPatch, rows: int, cols: int
) -> None:
    """A 21-host run must not overflow any terminal at or above minimum size.

    ``rows - 1`` leaves one row for the log stream so a freshly printed
    line is always visible above the panel.
    """
    renderer, capture = _renderer_with_hosts(21)
    _force_terminal(monkeypatch, cols, rows)

    renderer._render_status_panel()

    rendered = capture.content
    total_rows = _row_count(rendered, cols)
    assert total_rows <= rows - 1, (
        f"panel occupies {total_rows} rows, which exceeds {rows - 1} (terminal {cols}x{rows})"
    )
    # The status bar is the bottom line and must always survive.
    last_line = _strip_sgr(rendered.split("\n")[-1])
    assert "main.yml" in last_line, last_line


def test_tall_terminal_keeps_full_host_table(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clipping only kicks in when needed — a roomy terminal is unchanged."""
    renderer, capture = _renderer_with_hosts(21)
    _force_terminal(monkeypatch, 120, 60)

    renderer._render_status_panel()

    plain = _strip_sgr(capture.content)
    for i in range(21):
        assert f"web{i}" in plain, f"host web{i} missing from full table"
    assert "more hosts" not in plain


def test_short_terminal_clips_host_table_with_footer(monkeypatch: pytest.MonkeyPatch) -> None:
    renderer, capture = _renderer_with_hosts(21)
    _force_terminal(monkeypatch, 120, 24)

    renderer._render_status_panel()

    plain = _strip_sgr(capture.content)
    assert "host" in plain, "host table header must survive the clip"
    assert "more hosts" in plain, "a truncated host table must say so"


def test_panel_fit_leaves_tree_visible(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tree gets priority up to its budget; the host table yields."""
    renderer, capture = _renderer_with_hosts(21)
    _force_terminal(monkeypatch, 120, 24)

    renderer._render_status_panel()

    plain = _strip_sgr(capture.content)
    assert "main.yml" in plain
    assert "play:" in plain
    assert "Install firewalld" in plain
