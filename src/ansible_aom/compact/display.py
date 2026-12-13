"""Display logic for compact mode — nom-style fixed-bottom status panel.

Renders directly to stdout using ANSI cursor positioning and DEC mode 2026
(synchronized output) — no Rich Live, no alternate screen buffer. This gives
a true nom-style "logs scroll above, status fixed at bottom" experience
without flicker. See SPECIFICATION.md Section 4.1 and
.sisyphus/notepads/new-spec/open-questions.md "Summary of nom-Style Compact
View Research".

Note on ``print()``: every ``print()`` in this module writes user-facing
output that downstream tests capture via ``redirect_stdout`` / ``capsys``
(see ``tests/compact/test_small_terminal.py``). Converting them to
``logger.*`` calls would route the output through the logging handler
configuration and silently break the contract — so they stay as
``print()``. Structured logging is still available via ``logger`` below
for any future debug-only diagnostics.
"""

from __future__ import annotations

import logging
import re
import shutil
import sys
import time

logger = logging.getLogger(__name__)

# ANSI escape sequences (SGR, cursor moves, mode-set, etc.) take zero
# visible columns. ``_row_count`` must strip them before measuring or
# a colourised status bar reports as wider than it actually renders —
# the over-counted row total then makes the rewind step land on a log
# line above and the clear-to-EOS eats it.
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")

# Terminal size constants (SPECIFICATION.md Section 4.4)
MINIMUM_LINES = 24
MINIMUM_COLUMNS = 80
# (cols, rows) threshold for the live panel. Below this we degrade to
# a plain log-only stream — see R4 in .sisyphus/notepads/plans/robustness.md.
MINIMUM_SIZE = (MINIMUM_COLUMNS, MINIMUM_LINES)

# The live status block is capped to this many rows below the terminal
# height, leaving one row for the log stream above it.
_PANEL_LOG_RESERVE_ROWS = 1

# Maximum status redraws per second. Bursts of state events get coalesced
# into the most-recent content; the next eligible update flushes whatever
# the latest state happens to be. Matches Rich Live's old refresh_per_second=4.
_THROTTLE_INTERVAL_S = 0.25

# Log-line flush window (~30 Hz). Every log frame rewinds and repaints
# the whole status block; at hundreds of events/sec that repaint storm
# is visible flicker even on DEC-2026 terminals (kitty times out
# synchronized updates under sustained back-to-back frames). Leading
# edge: the first line after a quiet gap renders immediately, lines
# arriving within the window buffer and go out together in one frame.
_LOG_FLUSH_INTERVAL_S = 1 / 30

# DEC mode 2026 — Synchronized Output. Wrapping a frame between BSU/ESU
# tells the terminal to buffer the bytes and apply them atomically, so
# multi-line redraws never produce a torn frame. Terminals that don't
# implement 2026 ignore the codes silently.
_BSU = "\x1b[?2026h"
_ESU = "\x1b[?2026l"

_HIDE_CURSOR = "\x1b[?25l"
_SHOW_CURSOR = "\x1b[?25h"
# Erase from cursor to end of screen. Used to wipe the previous status
# block before redrawing.
_CLEAR_TO_EOS = "\x1b[J"
# Move cursor up N lines, column 1.
_CURSOR_UP_FMT = "\x1b[{n}F"


def check_terminal_size(lines: int | None = None, columns: int | None = None) -> tuple[bool, str]:
    """Check if terminal meets minimum size requirements.

    Args:
        lines: Number of lines (rows). If None, auto-detect.
        columns: Number of columns. If None, auto-detect.

    Returns:
        Tuple of (is_ok, error_message). error_message is empty string if OK.

    Example:
        >>> ok, msg = check_terminal_size(24, 80)
        >>> ok
        True
        >>> ok, msg = check_terminal_size(20, 60)
        >>> ok
        False
        >>> "Terminal too small" in msg
        True
    """
    if lines is None or columns is None:
        try:
            import shutil

            detected_columns, detected_lines = shutil.get_terminal_size()
            if lines is None:
                lines = detected_lines
            if columns is None:
                columns = detected_columns
        except OSError, AttributeError:
            # OSError: no controlling terminal (CI, pipes).
            # AttributeError: shutil.get_terminal_size's fallback arg has
            # been observed to raise on exotic platforms without a TTY.
            if lines is None:
                lines = 24
            if columns is None:
                columns = 80

    if lines < MINIMUM_LINES or columns < MINIMUM_COLUMNS:
        return (
            False,
            f"Terminal too small: {lines}×{columns}. "
            f"Minimum: {MINIMUM_LINES}×{MINIMUM_COLUMNS}. "
            "Resize the terminal to continue.",
        )
    return True, ""


class Display:
    """Manages the nom-style compact display.

    Owns stdout for the duration of the run. The status panel is drawn
    at the cursor and stays "anchored" by tracking how many lines it
    occupies — every redraw rewinds that many lines, clears, and writes
    the new content. Log lines are printed by first wiping the status
    block, writing the log, then re-emitting the status below it.

    Public API is intentionally identical to the previous Rich Live
    implementation so callers (CompactRenderer) don't need to change.
    """

    MINIMUM_LINES = MINIMUM_LINES
    MINIMUM_COLUMNS = MINIMUM_COLUMNS

    def __init__(self, is_tty: bool = True) -> None:
        """Initialize the display manager.

        Args:
            is_tty: Whether stdout is a TTY. If False, all positioning
                and synchronization codes are suppressed and updates
                become no-ops; log lines still print as plain text.
        """
        self._is_tty = is_tty
        self._is_running = False
        self._content = ""
        # Number of terminal rows the current status block occupies.
        # 0 means nothing is currently drawn that needs to be cleared.
        self._status_rows = 0
        # Monotonic timestamp of the last *status* frame written to stdout.
        # Log frames do not touch this clock; compact mode needs status/tree
        # refresh cadence to stay independent from log storms.
        self._last_status_update_time = 0.0
        # R4: True when the terminal is below MINIMUM_SIZE. Degraded
        # mode disables the live panel entirely and falls back to a
        # plain log-only stream. Re-checked on every update() so the
        # panel re-enables transparently when the terminal grows.
        self._degraded = False
        # Tracks whether we've already printed the "terminal too small"
        # warning so we don't spam it on every update() while degraded.
        self._degraded_warning_printed = False
        # Log lines waiting for the next flush window. Every frame-writing
        # path (print_log flush, update, stop, clear, shrink-to-degraded)
        # drains this so lines are never lost or reordered.
        self._pending_logs: list[str] = []
        # Monotonic timestamp of the last frame that carried log lines.
        # 0.0 means "never" — the next print_log flushes immediately.
        self._last_log_flush_time = 0.0
        # Terminal width of the last frame and the exact content that was
        # drawn. On resize a modern terminal reflows the previous block,
        # so its height must be re-measured at the new width before the
        # next rewind (otherwise the cursor lands below the real top and
        # leaves a stale fragment behind).
        self._last_width: int | None = None
        self._last_rendered = ""

    def start(self, force_size: tuple[int, int] | None = None) -> None:
        """Begin owning the bottom of the terminal.

        Args:
            force_size: ``(cols, rows)`` override for ``shutil.get_terminal_size``.
                Used by tests to drive the degraded-mode logic deterministically.
                When None, the actual terminal size is queried.
        """
        if not self._is_tty:
            return

        cols, rows = force_size if force_size is not None else shutil.get_terminal_size()
        if (cols, rows) < MINIMUM_SIZE:
            # Degraded mode: no panel, no cursor anchoring, no DEC frames.
            # Print the warning OUTSIDE any synchronization sequence so it
            # survives on terminals that don't implement DEC 2026.
            self._degraded = True
            if not self._degraded_warning_printed:
                print(
                    f"[aom] terminal too small ({cols}×{rows}); "
                    f"minimum is {MINIMUM_SIZE[0]}×{MINIMUM_SIZE[1]}. "
                    f"Falling back to plain log output until you resize.",
                )
                self._degraded_warning_printed = True
            return

        self._degraded = False
        sys.stdout.write(_HIDE_CURSOR)
        sys.stdout.flush()
        self._is_running = True

    def stop(self) -> None:
        """Erase the status block and release the terminal."""
        if not self._is_tty:
            return
        if self._degraded:
            # No panel, no cursor anchoring — nothing to undo.
            self._is_running = False
            return
        # Wipe whatever status block is currently visible so the user's
        # shell prompt doesn't appear on top of leftover content. Any
        # buffered log lines ride along into scrollback first.
        self._refresh_prev_rows(self._current_size(None)[0])
        frame = (
            _BSU
            + self._rewind_status()
            + _CLEAR_TO_EOS
            + self._drain_pending_logs()
            + _SHOW_CURSOR
            + _ESU
        )
        sys.stdout.write(frame)
        sys.stdout.flush()
        self._is_running = False
        self._status_rows = 0

    def update(
        self,
        content: str | None = None,
        *,
        force_size: tuple[int, int] | None = None,
    ) -> None:
        """Redraw the status block with new content.

        Updates within _THROTTLE_INTERVAL_S of the last write are coalesced:
        the new content is stored but no frame is emitted. The next eligible
        call will render whatever the latest content is. If content is None,
        the current content is re-rendered.

        Re-checks the terminal size on every call (R4): if the terminal
        has grown past MINIMUM_SIZE since we last looked, exit degraded
        mode and re-enable the panel; if it has shrunk below, enter
        degraded mode and wipe any visible panel.

        In degraded mode the status content is stored on the instance
        but no frame is emitted — flooding stdout with 4Hz status
        snapshots would be unreadable. Log lines still print via
        print_log() — that's the user's window into what's happening.

        Args:
            content: New status content, or None to re-render the
                previously-stored content.
            force_size: Test seam — overrides the kernel-reported size.
                Production callers leave this None.
        """
        if not self._is_tty:
            return
        if content is not None:
            self._content = content

        # R4: re-check size on every update so resize is reflected within
        # one render. shutil.get_terminal_size reads TIOCGWINSZ which the
        # kernel keeps current — no signal handler required.
        cols, rows = self._current_size(force_size)
        too_small = (cols, rows) < MINIMUM_SIZE

        if too_small and not self._degraded:
            # Terminal shrank mid-run: wipe the live panel before going
            # dark, carrying any buffered log lines into the wipe frame
            # so they land in scrollback instead of being dropped.
            if self._is_running:
                self._refresh_prev_rows(cols)
                frame = (
                    _BSU
                    + self._rewind_status()
                    + _CLEAR_TO_EOS
                    + self._drain_pending_logs()
                    + _SHOW_CURSOR
                    + _ESU
                )
                sys.stdout.write(frame)
                sys.stdout.flush()
                self._status_rows = 0
                self._is_running = False
            elif self._pending_logs:
                # No panel to wipe but lines are still queued — print
                # them plainly before degraded mode takes over.
                sys.stdout.write(self._drain_pending_logs())
                sys.stdout.flush()
            self._degraded = True
            if not self._degraded_warning_printed:
                print(
                    f"[aom] terminal too small ({cols}×{rows}); "
                    f"minimum is {MINIMUM_SIZE[0]}×{MINIMUM_SIZE[1]}. "
                    f"Falling back to plain log output until you resize.",
                )
                self._degraded_warning_printed = True
            return

        if not too_small and self._degraded:
            # Terminal grew back: re-enable the live panel.
            self._degraded = False
            sys.stdout.write(_HIDE_CURSOR)
            sys.stdout.flush()
            self._is_running = True
            # Reset throttle so the very first re-enabled frame goes
            # through immediately rather than waiting on a stale clock.
            self._last_status_update_time = 0.0

        if self._degraded:
            return
        if not self._is_running:
            return

        now = time.monotonic()
        if (
            self._last_status_update_time
            and (now - self._last_status_update_time) < _THROTTLE_INTERVAL_S
        ):
            # Status write throttled — but stale pending logs still owe
            # the user a frame (which carries the latest content anyway).
            if self._pending_logs and self._log_flush_due(now):
                self._write_frame(now, force_size)
                self._last_status_update_time = now
            return

        self._write_frame(now, force_size)
        self._last_status_update_time = now

    def print_log(self, message: str) -> None:
        """Queue a log line for printing above the status block.

        Leading-edge batching: if the flush window has elapsed since the
        last log-carrying frame, the line (plus anything already queued)
        goes out immediately as one synchronized frame — wipe status,
        write logs, re-render status. Lines arriving within the window
        are buffered; the next flush (a later print_log, ``flush_logs``,
        ``update``, or ``stop``) emits them together. This caps the
        repaint rate at ~30 Hz during event storms instead of one full
        status repaint per log line.

        In degraded mode (R4) and non-TTY mode, falls through to a
        plain ``print()`` — there's no panel to wipe-and-restore.
        """
        if not self._is_tty or self._degraded:
            print(message)
            return

        # Ensure the log line ends with exactly one newline so the
        # following status rendering starts on a fresh row.
        self._pending_logs.append(message if message.endswith("\n") else message + "\n")
        now = time.monotonic()
        if self._log_flush_due(now):
            self._write_frame(now)

    def flush_logs(self) -> None:
        """Drain any buffered log lines in one synchronized frame.

        Called by the renderer's quiet-period tick so the tail of a
        burst never sits buffered longer than one tick interval. No-op
        when the buffer is empty or there's no panel to repaint.
        """
        if not self._is_tty or self._degraded or not self._pending_logs:
            return
        self._write_frame(time.monotonic())

    def _log_flush_due(self, now: float) -> bool:
        """True when the flush window has elapsed (or never started)."""
        return (
            not self._last_log_flush_time
            or (now - self._last_log_flush_time) >= _LOG_FLUSH_INTERVAL_S
        )

    def _drain_pending_logs(self) -> str:
        """Take the queued log lines (each already newline-terminated)."""
        logs = "".join(self._pending_logs)
        self._pending_logs = []
        return logs

    def _write_frame(self, now: float, force_size: tuple[int, int] | None = None) -> None:
        """One synchronized frame: pending logs, then the status block.

        The status block is capped to the visible screen height. A block
        taller than the terminal scrolls on every repaint, and the rows
        pushed into scrollback can never be reclaimed by a cursor-up
        rewind — they accumulate as duplicated frames.
        """
        if force_size is not None:
            cols, rows = force_size
        else:
            cols = _terminal_width()
            rows = self._current_size(None)[1]
        self._refresh_prev_rows(cols)
        logs = self._drain_pending_logs()
        rendered = self._content
        max_rows = max(1, rows - _PANEL_LOG_RESERVE_ROWS)
        if _row_count(rendered, cols) > max_rows:
            rendered = _clip_to_last_rows(rendered, max_rows, cols)
        new_rows = _row_count(rendered, cols)
        frame = _BSU + self._rewind_status() + _CLEAR_TO_EOS + logs + rendered + _ESU
        sys.stdout.write(frame)
        sys.stdout.flush()
        self._status_rows = new_rows
        self._last_rendered = rendered
        self._last_width = cols
        if logs:
            self._last_log_flush_time = now

    def _refresh_prev_rows(self, width: int) -> None:
        """Re-measure the previously drawn block after a width change.

        Terminals reflow wrapped lines on resize, so the row count
        recorded when the block was drawn no longer describes its height.
        Recomputing at the current width keeps the rewind on the block's
        real first row.
        """
        if self._last_width is not None and width != self._last_width and self._last_rendered:
            self._status_rows = _row_count(self._last_rendered, width)

    def clear(self) -> None:
        """Erase the status content (but leave the display running)."""
        self._content = ""
        if not self._is_tty or not self._is_running or self._degraded:
            return
        self._refresh_prev_rows(self._current_size(None)[0])
        frame = _BSU + self._rewind_status() + _CLEAR_TO_EOS + self._drain_pending_logs() + _ESU
        sys.stdout.write(frame)
        sys.stdout.flush()
        self._status_rows = 0

    @property
    def is_running(self) -> bool:
        return self._is_running

    @property
    def is_tty(self) -> bool:
        return self._is_tty

    def _current_size(self, force_size: tuple[int, int] | None) -> tuple[int, int]:
        """Resolve (cols, rows) — the test override or the live kernel value.

        ``shutil.get_terminal_size`` reads TIOCGWINSZ which the kernel
        keeps current via SIGWINCH, so calling it on every render is the
        cheapest "did the user resize?" check. No real signal handler
        needed — see R4 in .sisyphus/notepads/plans/robustness.md.
        """
        if force_size is not None:
            return force_size
        size = shutil.get_terminal_size((MINIMUM_COLUMNS, MINIMUM_LINES))
        return (size.columns, size.lines)

    def _rewind_status(self) -> str:
        """Cursor sequence to move back to the start of the status block.

        After writing an N-row status (no trailing newline), the cursor
        sits on the LAST row of the block. To get back to the first row
        and column 1 we need to move up N-1 lines, then to col 1.

        N = 1: cursor is already on the right row → just `\\r`.
        N > 1: `CSI (N-1) F` (cursor previous line, N-1 up + col 1).

        Using `CSI N F` for N=1 was a bug: it moved up onto the line
        above the status, which is the user's shell command line.
        The subsequent `CSI J` then wiped that command line.
        """
        if self._status_rows == 0:
            return ""
        if self._status_rows == 1:
            return "\r"
        return _CURSOR_UP_FMT.format(n=self._status_rows - 1)


def _terminal_width() -> int:
    """Current terminal width in columns, with a sensible fallback.

    Queried fresh on every render so that resizing the terminal mid-run
    (SIGWINCH) is picked up by the next redraw without needing an
    explicit signal handler. ``shutil.get_terminal_size`` reads the
    underlying TIOCGWINSZ ioctl, which the kernel keeps current.
    """
    return shutil.get_terminal_size((80, 24)).columns


def _row_count(text: str, width: int) -> int:
    """How many terminal rows `text` occupies at the given terminal `width`.

    Each logical line consumes ``ceil(len(line) / width)`` rows because
    the terminal wraps at the right margin. A trailing newline doesn't
    contribute a row — the cursor sits at the start of the next line
    but nothing has been rendered there yet. The empty string is zero
    rows.

    Width-awareness is what makes the rewind step correct on narrow
    terminals: with the previous newline-only counter, a status bar
    that wrapped from 1 logical line into 2 rendered rows would only
    rewind by 1, leaving stale half-bar visible on the next redraw.

    ANSI escape sequences (SGR colour codes, cursor moves) are
    stripped before measuring — they take zero visible columns but
    `len()` would count their bytes, over-reporting the row total and
    corrupting later rewinds (the cursor would land on a log line
    above the visible status, then clear-to-EOS would eat it).

    Note: even after stripping, ``len()`` undercounts East Asian wide
    chars (emoji, CJK) — those occupy two columns each but Python
    counts them as one. Status bar content is BMP punctuation and
    ASCII, so this approximation is safe for the AOM call sites;
    revisit if we ever push wide content through ``Display.update()``.
    """
    if not text:
        return 0
    lines = text.split("\n")
    # A trailing newline produces an empty final element ("abc\n" -> ["abc", ""]).
    return _count_rows(lines, width)


def _clip_to_last_rows(text: str, max_rows: int, width: int) -> str:
    """Keep only the bottom ``max_rows`` rendered rows of ``text``.

    The status bar is the last line, so dropping from the top preserves
    the most important content when content somehow exceeds the screen.
    A single line that still wraps past ``max_rows`` is returned as-is —
    the production renderer keeps every line within the terminal width,
    so this is a last-resort guard, not a general-purpose truncator.
    """
    if not text or max_rows <= 0:
        return ""
    lines = text.split("\n")
    start = 0
    while start < len(lines) - 1 and _count_rows(lines[start:], width) > max_rows:
        start += 1
    return "\n".join(lines[start:])


def _count_rows(lines: list[str], width: int) -> int:
    """Row total for already-split logical lines (see :func:`_row_count`)."""
    if not lines:
        return 0
    # A trailing newline produces an empty final element ("abc\n" -> ["abc", ""]).
    # That empty trailing line is "where the cursor sits next", not a rendered row.
    if lines[-1] == "":
        lines = lines[:-1]
    rows = 0
    for line in lines:
        visible = _ANSI_ESCAPE_RE.sub("", line)
        if not visible:
            rows += 1
        else:
            # ceil(len / width); the -1/+1 dance avoids importing math.
            rows += (len(visible) - 1) // width + 1
    return rows
