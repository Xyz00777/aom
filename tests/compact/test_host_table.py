"""Per-host overview renders as a column-aligned table rather than a
flat row of count cells. Matches nom's `Done / Building / Waiting`
header style: numbers in fixed-width columns under labelled headers.

Columns: ``host | ok | changed | failed | current task``.
``unreachable`` is added as an extra column only when at least one host
has an unreachable count — keeps the common multi-host case tight.
"""

from __future__ import annotations

from ansible_aom.compact.format import _strip_sgr, format_host_rows
from ansible_aom.core.models import (
    HostRunState,
    PlayDefinition,
    PlayRunState,
    RunState,
    Status,
    TaskRunState,
)
from ansible_aom.core.tree import TreeProjection


def _state(hosts: list[str]) -> RunState:
    state = RunState(playbook="site.yml")
    state.definitions = [
        PlayDefinition(
            id="1",
            name="deploy",
            hosts="all",
            resolved_hosts=hosts,
            tasks=[],
        )
    ]
    return state


def _add_results(
    state: RunState,
    hostname: str,
    ok: int = 0,
    changed: int = 0,
    skipped: int = 0,
    failed: int = 0,
    unreachable: int = 0,
) -> None:
    """Synthesise OK/CHANGED/SKIPPED/FAILED/UNREACHABLE results for a host."""
    play = state.plays.setdefault(
        "p1",
        PlayRunState(play_id="p1", name="deploy", status=Status.RUNNING),
    )
    base = len(play.tasks)
    for status, count in (
        (Status.OK, ok),
        (Status.CHANGED, changed),
        (Status.SKIPPED, skipped),
        (Status.FAILED, failed),
        (Status.UNREACHABLE, unreachable),
    ):
        for i in range(count):
            tid = f"{hostname}-{status.name}-{base + i}"
            task = TaskRunState(task_id=tid, name=f"t-{tid}", status=Status.OK)
            task.hosts[hostname] = HostRunState(hostname=hostname, status=status)
            play.tasks[tid] = task


def _rows(rows: list[str]) -> list[list[str]]:
    """Split rows on whitespace runs after stripping SGR — coarse but
    enough to assert column position."""
    return [_strip_sgr(r).split() for r in rows]


def test_header_row_present() -> None:
    state = _state(["web1"])
    _add_results(state, "web1", ok=2)
    p = TreeProjection.from_run_state(state)
    rows = format_host_rows(p, width=120, ascii_mode=False, colorize=False)
    # First row carries the column headers.
    header = _strip_sgr(rows[0])
    for label in ("host", "ok", "changed", "failed"):
        assert label in header, header


def test_skipped_column_hidden_when_no_skipped() -> None:
    state = _state(["web1", "web2"])
    _add_results(state, "web1", ok=3, changed=1)
    _add_results(state, "web2", ok=5)
    p = TreeProjection.from_run_state(state)
    rows = format_host_rows(p, width=120, ascii_mode=False, colorize=False)
    header = _strip_sgr(rows[0])
    assert "skipped" not in header, header


def test_skipped_column_visible_when_any_host_has_skipped() -> None:
    state = _state(["web1", "web2"])
    _add_results(state, "web1", ok=3)
    _add_results(state, "web2", ok=2, skipped=1)
    p = TreeProjection.from_run_state(state)
    rows = format_host_rows(p, width=120, ascii_mode=False, colorize=False)
    header = _strip_sgr(rows[0])
    assert "skipped" in header, header


def test_unreachable_column_hidden_when_no_unreachable() -> None:
    state = _state(["web1", "web2"])
    _add_results(state, "web1", ok=3, changed=1)
    _add_results(state, "web2", ok=5)
    p = TreeProjection.from_run_state(state)
    rows = format_host_rows(p, width=120, ascii_mode=False, colorize=False)
    header = _strip_sgr(rows[0])
    assert "unreachable" not in header, header


def test_unreachable_column_visible_when_any_host_has_unreachable() -> None:
    state = _state(["web1", "web2"])
    _add_results(state, "web1", ok=3)
    _add_results(state, "web2", ok=2, unreachable=1)
    p = TreeProjection.from_run_state(state)
    rows = format_host_rows(p, width=120, ascii_mode=False, colorize=False)
    header = _strip_sgr(rows[0])
    assert "unreachable" in header, header


def test_columns_align_across_rows() -> None:
    state = _state(["web1", "longhostname-2"])
    _add_results(state, "web1", ok=3, changed=1)
    _add_results(state, "longhostname-2", ok=23, failed=1)
    p = TreeProjection.from_run_state(state)
    rows = format_host_rows(p, width=120, ascii_mode=False, colorize=False)

    # The "ok" column should land at the same character index across
    # the header row and every data row.
    header = _strip_sgr(rows[0])
    ok_col = header.index("ok")
    for data in rows[1:]:
        plain = _strip_sgr(data)
        # The digit at ok_col (or near it, within the right-aligned
        # column) belongs to the OK count cell. Allow the digit to land
        # at or just before ok_col + 2 since numbers right-align.
        # Just assert SOME digit is in the expected slice.
        window = plain[max(0, ok_col - 2) : ok_col + 3]
        assert any(c.isdigit() for c in window), (header, plain, window)


def test_idle_host_shows_idle_marker() -> None:
    state = _state(["web1"])
    _add_results(state, "web1", ok=2)
    p = TreeProjection.from_run_state(state)
    rows = format_host_rows(p, width=120, ascii_mode=False, colorize=False)
    plain = _strip_sgr(rows[1])
    assert "idle" in plain.lower(), plain


def test_running_host_shows_current_task() -> None:
    state = _state(["web1"])
    play = PlayRunState(play_id="p1", name="deploy", status=Status.RUNNING)
    task = TaskRunState(task_id="t-cur", name="Install nginx", status=Status.RUNNING)
    task.hosts["web1"] = HostRunState(hostname="web1", status=Status.RUNNING)
    play.tasks["t-cur"] = task
    state.plays["p1"] = play

    p = TreeProjection.from_run_state(state)
    rows = format_host_rows(p, width=120, ascii_mode=False, colorize=False)
    plain = _strip_sgr(rows[1])
    assert "Install nginx" in plain, plain


def test_failed_host_shows_failed_task_in_suffix() -> None:
    state = _state(["web1"])
    play = PlayRunState(play_id="p1", name="deploy", status=Status.RUNNING)
    task = TaskRunState(task_id="t-fail", name="Start service", status=Status.FAILED)
    task.hosts["web1"] = HostRunState(hostname="web1", status=Status.FAILED)
    play.tasks["t-fail"] = task
    state.plays["p1"] = play

    p = TreeProjection.from_run_state(state)
    rows = format_host_rows(p, width=120, ascii_mode=False, colorize=False)
    plain = _strip_sgr(rows[1])
    assert "✖ Start service" in plain, plain


def test_unreachable_host_shows_unreachable_task_in_suffix() -> None:
    state = _state(["db1"])
    play = PlayRunState(play_id="p1", name="deploy", status=Status.RUNNING)
    task = TaskRunState(task_id="t-unreach", name="Gather facts", status=Status.UNREACHABLE)
    task.hosts["db1"] = HostRunState(hostname="db1", status=Status.UNREACHABLE)
    play.tasks["t-unreach"] = task
    state.plays["p1"] = play

    p = TreeProjection.from_run_state(state)
    rows = format_host_rows(p, width=120, ascii_mode=False, colorize=False)
    plain = _strip_sgr(rows[1])
    assert "⊝ Gather facts" in plain, plain


def test_failed_host_shows_X_in_ascii_mode() -> None:
    state = _state(["web1"])
    play = PlayRunState(play_id="p1", name="deploy", status=Status.RUNNING)
    task = TaskRunState(task_id="t-fail", name="Start service", status=Status.FAILED)
    task.hosts["web1"] = HostRunState(hostname="web1", status=Status.FAILED)
    play.tasks["t-fail"] = task
    state.plays["p1"] = play

    p = TreeProjection.from_run_state(state)
    rows = format_host_rows(p, width=120, ascii_mode=True, colorize=False)
    plain = _strip_sgr(rows[1])
    assert "X Start service" in plain


def test_failed_task_suffix_clears_after_later_ok() -> None:
    """A failure is only surfaced while it is the host's latest result.

    Once a later task completes on the host (here: ok), the ``on`` column
    must fall back to ``(idle)`` instead of resurrecting the old failure
    (issue #95).  The ``failed`` count still records the failure.
    """
    state = _state(["web1"])
    _add_results(state, "web1", failed=1)
    _add_results(state, "web1", ok=2)
    p = TreeProjection.from_run_state(state)

    row = {r.hostname: r for r in p.host_rows()}["web1"]
    assert row.failed_task is None
    assert row.failed_status is None
    assert row.counts[Status.FAILED] == 1
    assert row.counts[Status.OK] == 2

    plain = _strip_sgr(format_host_rows(p, width=120, colorize=False)[1])
    assert "idle" in plain.lower(), plain
    assert "t-web1" not in plain, plain


def test_failed_task_suffix_clears_after_later_skip() -> None:
    """Skips are terminal results too: after a failed host is dropped and
    every follow-up task reports ``skipped``, the row shows ``(idle)``."""
    state = _state(["web1"])
    _add_results(state, "web1", failed=1)
    _add_results(state, "web1", skipped=1)
    p = TreeProjection.from_run_state(state)

    row = {r.hostname: r for r in p.host_rows()}["web1"]
    assert row.failed_task is None
    assert row.counts[Status.FAILED] == 1
    assert row.counts[Status.SKIPPED] == 1
    plain = _strip_sgr(format_host_rows(p, width=120, colorize=False)[1])
    assert "idle" in plain.lower(), plain


# --- Host-table height clipping -------------------------------------------
# The live bottom panel must never exceed the terminal height, or each
# repaint scrolls the screen and pushes duplicate panel fragments into
# scrollback. ``_clip_host_rows`` keeps the header, trims host rows to a
# limit, and replaces the tail with an explicit "N more hosts" footer so
# the truncation is visible rather than silent.
from ansible_aom.compact.format import _clip_host_rows  # noqa: E402


def _host_table(n_hosts: int) -> list[str]:
    return ["host  ok  changed  failed  on"] + [
        f"web{i}  {i}  0  0  (idle)" for i in range(1, n_hosts + 1)
    ]


def test_clip_host_rows_is_noop_when_it_fits() -> None:
    lines = _host_table(3)
    assert _clip_host_rows(lines, limit=len(lines)) == lines
    assert _clip_host_rows(lines, limit=99) == lines


def test_clip_host_rows_keeps_header_and_adds_footer() -> None:
    lines = _host_table(10)  # header + 10 rows = 11 lines
    out = _clip_host_rows(lines, limit=5)
    assert len(out) == 5
    assert out[0] == lines[0], "header must stay first"
    assert "more hosts" in _strip_sgr(out[-1])
    # kept rows = limit - 2 = 3; dropped = 10 - 3 = 7
    assert "7" in _strip_sgr(out[-1])


def test_clip_host_rows_limit_one_keeps_only_header() -> None:
    lines = _host_table(4)
    out = _clip_host_rows(lines, limit=1)
    assert out == [lines[0]]


def test_clip_host_rows_limit_two_is_header_plus_footer() -> None:
    lines = _host_table(4)
    out = _clip_host_rows(lines, limit=2)
    assert len(out) == 2
    assert out[0] == lines[0]
    assert "more hosts" in _strip_sgr(out[1])


def test_clip_host_rows_zero_or_negative_is_empty() -> None:
    lines = _host_table(4)
    assert _clip_host_rows(lines, limit=0) == []
    assert _clip_host_rows(lines, limit=-3) == []


def test_clip_host_rows_footer_colour_is_zero_width_safe() -> None:
    """The footer may be dimmed; its SGR must not count as visible width."""
    lines = _host_table(10)
    out = _clip_host_rows(lines, limit=4, colorize=True)
    footer = _strip_sgr(out[-1])
    assert footer.startswith("…") or footer.startswith("...")
    assert len(footer) <= 40
