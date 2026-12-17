"""The terminal list of the workers, drawn with Textual: `vahtovik board`. board.py gives what it shows.

The interface's own thread only draws. A thread of its own reads a snapshot every REFRESH seconds and asks for
the AI texts it needs, which a pool of threads writes (board.Board). A timer every SPIN seconds turns the marks of
the texts being written and shows the texts that have come: a worker's block is drawn again only when what it
shows changed. The workers are one widget, WorkerList, that keeps each worker's lines as drawn and puts on the
screen only the lines in sight: with a widget for each part of each worker, every key and every frame took longer
the more workers there were. The sign on the top line swaps at each good read, green while all is well
(board.health), so a list that stopped shows a still sign."""

from __future__ import annotations

import bisect
import colorsys
import functools
import gc
import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone

from rich.console import Group as Lines
from rich.console import ConsoleOptions, RenderableType
from rich.segment import Segment
from rich.style import Style
from rich.table import Table
from rich.text import Text as Line
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.color import Color
from textual.containers import Horizontal, Vertical
from textual.geometry import Size
from textual.scroll_view import ScrollView
from textual.strip import Strip
from textual.widget import Widget
from textual.widgets import Footer, Input, SelectionList, Static
from textual.widgets.selection_list import Selection

from . import board
from .config import Config

REFRESH = 2.0  # seconds between two reads of the database
SPIN = 0.15  # seconds between two frames of the marks
SPINNER = "|/-\\"
WHY_SHOWN = 80  # characters of why a text could not be written
WIDTHS = {"name": 40, "role": 24, "when": 24}  # the most the columns of the name line take
WATCH_SHOWN = 2  # entries of a watch line shown at once: the box scrolls to the others
ENTRY_X = 17  # where a watch line's entries begin: after the worker's margin, the watch line's, and the label
FLASH = 1.5  # seconds a worker's block flashes after a jump to it
FILTER_SHOWN = 40  # characters of the names chosen, on a part of the filter line
STATUSES = tuple(status for _title, statuses in board.GROUPS for status in statuses)  # without the person's own
LIST_ACTIONS = {"accounts", "old", "choose", "clear_filter", "search", "search_next", "clear_search"}  # not on a page
MATCH, CURRENT_MATCH = "#000000 on #e3c14d", "bold #000000 on #f0883e"  # yellow, and orange for the current one
ERROR = "bold #e5534b"
HEALTH_COLOURS = {board.WELL: "#3fb950", board.LATE: "#d9a21b", board.DOWN: "#e5534b"}  # green, orange, red


def colour(used: float, total: float) -> str:
    """Green when nothing is used, red when all is: the hue of the web page's numbers."""
    share = min(1.0, max(0.0, used / total)) if total else 1.0
    red, green, blue = colorsys.hls_to_rgb((1 - share) * 120 / 360, 0.5, 0.75)
    return f"bold #{round(red * 255):02x}{round(green * 255):02x}{round(blue * 255):02x}"


def limits_line(snapshot: board.Snapshot | None, health: board.Health | None = None,
                beat: bool = False) -> RenderableType:
    """The top line: what the accounts that can take work have used of each limit, the dollars spent, and on the
    right the sign, in the colour of the health, and the time of the data."""
    limits = snapshot.limits if snapshot else None
    left = Line("used  ", style="dim")
    if limits is None:
        left.append("no Claude accounts", style="dim")
    elif not limits.line:
        left.append("no usage numbers", style="dim")
    for number, limit in enumerate(limits.line if limits else ()):
        if number:
            left.append(" · ", style="dim")
        left.append(f"{round(limit.used)}/{round(limit.total)}%", style=colour(limit.used, limit.total))
        left.append(f" {limit.label}")
    if snapshot is not None:
        left.append("   spent ", style="dim")
        left.append(f"${snapshot.spent[0]:.2f}", style="bold")
        left.append(" in 24 hours · ", style="dim")
        left.append(f"${snapshot.spent[1]:.2f}", style="bold")
        left.append(" in 30 days", style="dim")
    level = health.level if health else board.WELL
    sign = Line("●" if beat else "○", style=f"bold {HEALTH_COLOURS[level]}")
    clock = Line(f" {snapshot.at.astimezone():%H:%M:%S}" if snapshot else "", style="dim")
    grid = Table.grid(expand=True)
    grid.add_column(ratio=1)
    grid.add_column(justify="right", no_wrap=True)
    grid.add_row(left, Line(" ") + sign + clock)
    return grid


def health_line(health: board.Health) -> RenderableType:
    """Why the sign is orange or red, the worst first."""
    return Line(" · ".join(health.reasons), style=f"bold {HEALTH_COLOURS[health.level]}")


def accounts_table(limits: board.Limits | None, now: datetime | None = None) -> RenderableType:
    """Each account's own numbers: the percent it has used of each limit and the time until it resets, and why
    the account does not count, if so. The `all` row has the soonest reset of the accounts that count."""
    if limits is None or not limits.accounts:
        return Line("")
    now = now or datetime.now(timezone.utc)
    labels = list(dict.fromkeys([limit.label for limit in limits.line]
                                + [label for a in limits.accounts for label, _ in a.used or ()]))
    table = Table(box=None, padding=(0, 2, 0, 0), show_edge=False, header_style="dim")
    table.add_column("")
    for label in labels:
        table.add_column(label)
    table.add_column("")
    sums = {limit.label: limit for limit in limits.line}
    table.add_row(Line("all", style="bold"),
                  *[used_cell(f"{round(sums[label].used)}/{round(sums[label].total)}%",
                              colour(sums[label].used, sums[label].total), sums[label].resets_at, now)
                    if label in sums else Line("—") for label in labels], Line(""))
    for account in limits.accounts:
        used, resets = dict(account.used or ()), dict(account.resets)
        table.add_row(Line(account.name),
                      *[used_cell(f"{round(used[label])}%", colour(used[label], 100), resets.get(label), now)
                        if label in used else Line("—", style="dim") for label in labels],
                      Line(f"{account.note}, not counted" if account.note else "", style="dim"))
    return table


def used_cell(text: str, style: str, resets_at: datetime | None, now: datetime) -> Line:
    """A cell of the accounts' table: the percent used, and the time until the limit resets, such as
    "30% (in 2d 3h)"."""
    cell = Line(text, style=style)
    if resets_at is not None and resets_at > now:
        cell.append(f" (in {board.span((resets_at - now).total_seconds())})", style="dim")
    return cell


def mark(text: board.Text, frame: int) -> Line:
    """The mark in front of a text: turning while it is being written, a dot while it waits for its turn."""
    if text.progress == "running":
        return Line(SPINNER[frame % len(SPINNER)], style="bold")
    if text.progress == "queued":
        return Line("·", style="dim")
    return Line("")


def worker_block(worker: board.Worker, description: board.Text, doing: board.Text, widths: dict[str, int],
                 frame: int, now: float | None = None, found: re.Pattern | None = None,
                 current: tuple[int, int] | None = None) -> RenderableType:
    """A worker's three lines: its name line, its description, and what it is doing now; with the matches of a
    search marked, and its current match, as (line, number of the match in the line), marked apart."""
    head, about, now_line = worker_lines(worker, description, doing, widths, now)
    for number, line in enumerate((head, about, now_line)):
        mark_matches(line, found, current[1] if current and current[0] == number else None)
    rows = Table.grid(expand=True)
    rows.add_column(width=2, no_wrap=True)
    rows.add_column(ratio=1)
    rows.add_row(mark(description, frame), about)
    rows.add_row(mark(doing, frame), now_line)
    return Lines(head, rows)


def mark_matches(line: Line, found: re.Pattern | None, current: int | None = None) -> None:
    """Mark the matches of a search in a line, as Vim does: the current one apart from the others."""
    for number, match in enumerate(matches(found, line.plain)):
        line.stylize(CURRENT_MATCH if number == current else MATCH, match.start(), match.end())


def matches(found: re.Pattern | None, text: str) -> list[re.Match]:
    """The matches of a search in a text, without empty ones."""
    return [m for m in found.finditer(text) if m.end() > m.start()] if found else []


@dataclass(frozen=True)
class Search:
    """A search, as typed after `/`, or after `?` to search up the list: then `n` goes up, and `N` down."""
    text: str
    up: bool = False


@functools.lru_cache(maxsize=64)
def pattern(text: str) -> re.Pattern:
    """A search's pattern: a Python regular expression, or plain text when it is not a valid one. Case counts only
    when the pattern has a capital letter, as with Vim's `ignorecase` and `smartcase`."""
    flags = 0 if any(c.isupper() for c in text) else re.IGNORECASE
    try:
        return re.compile(text, flags)
    except re.error:
        return re.compile(re.escape(text), flags)


def worker_lines(worker: board.Worker, description: board.Text, doing: board.Text, widths: dict[str, int],
                 now: float | None = None) -> tuple[Line, Line, Line]:
    """A worker's three lines as text: the name line, the description, and what it is doing now."""
    head = Line(no_wrap=True, overflow="ellipsis")
    head.append(fit(worker.name, widths["name"]), style="bold")
    head.append(" │ ", style="dim")
    head.append(fit(worker.role, widths["role"]), style="dim")
    head.append(" │ ", style="dim")
    head.append(fit(worker.when, widths["when"]), style=worker.style)
    head.append(" │ ", style="dim")
    head.append(worker.model, style="dim")
    about = Line(description.text, style="" if description.at else "dim italic")
    now_line = Line("Currently: ", style="dim bold")
    now_line.append(doing.text or "—")
    if doing.at:
        now_line.append(f"  {board.ago(doing.at, now)}", style="dim")
    for text, line in ((description, about), (doing, now_line)):
        if text.progress == "failed" and text.why:
            why = text.why if len(text.why) <= WHY_SHOWN else text.why[:WHY_SHOWN - 3] + "..."
            line.append(f"  (no AI text: {why})", style="dim")
    return head, about, now_line


def fit(text: str, width: int) -> str:
    """The text in exactly `width` characters: cut with an ellipsis, or filled with spaces."""
    return (text if len(text) <= width else text[:max(0, width - 1)] + "…").ljust(width)


def link_line(link: board.Link, width: int) -> Line:
    """An entry of a watch line: the other worker's name, and its status in the status's colour."""
    line = Line(no_wrap=True, overflow="ellipsis")
    line.append(fit(link.name, width))
    line.append("  ")
    line.append(link.status, style=link.style)
    return line


def where(index: int, count: int, wrapped: bool, up: bool) -> str:
    """Where the current match is, as Vim says it: "[2/5]", after a note when the search went past an end."""
    note = ("search hit TOP, continuing at BOTTOM " if up else "search hit BOTTOM, continuing at TOP ") if wrapped \
        else ""
    return f"{note}[{index + 1}/{count}]"


def links_width(worker: board.Worker) -> int:
    """The width of the names in a worker's watch lines: the longest, at most WIDTHS."""
    return min(WIDTHS["name"], max([len(link.name) for link in (*worker.watching, *worker.watched_by)] or [0]))


def more_text(count: int, top: int) -> str:
    """The line under a watch line's entries: how many are out of sight above and below; "" when none are."""
    below = max(0, count - WATCH_SHOWN - top)
    parts = ([f"{top} above ↑"] if top > 0 else []) + ([f"{below} more ↓"] if below else [])
    return "… " + ", ".join(parts) if parts else ""


def column_widths(groups: tuple[board.Group, ...], old_shown: bool) -> dict[str, int]:
    """The widths of the name line's columns: the longest of the workers shown, at most WIDTHS."""
    shown = [w for g in groups if old_shown or not g.old for w in g.workers]
    return {column: min(most, max([len(getattr(w, column)) for w in shown] or [0]))
            for column, most in WIDTHS.items()}


@dataclass(frozen=True)
class Filter:
    """Which workers the list shows: those of the roles and the statuses chosen; all, when none are."""
    roles: frozenset[str] = frozenset()
    statuses: frozenset[str] = frozenset()

    def keeps(self, worker: board.Worker) -> bool:
        return (not self.roles or worker.role in self.roles) and (not self.statuses or worker.status in self.statuses)

    def __bool__(self) -> bool:
        return bool(self.roles or self.statuses)


def filtered(groups: tuple[board.Group, ...], chosen: Filter) -> tuple[board.Group, ...]:
    """The groups with only the workers that the filter keeps; a group left with none is left out."""
    found = []
    for group in groups:
        kept = tuple(w for w in group.workers if chosen.keeps(w))
        if kept:
            found.append(replace(group, workers=kept))
    return tuple(found)


def filter_text(kind: str, chosen: frozenset[str], order: tuple[str, ...] = STATUSES) -> str:
    """A part of the filter line, such as "roles: all ▾" or "statuses: running, blocked ▾". `order`: the statuses,
    as the list groups them (board.Board.order)."""
    names = ", ".join(sorted(chosen, key=lambda name: (order.index(name) if name in order else 0, name)))
    if len(names) > FILTER_SHOWN:
        names = names[:FILTER_SHOWN - 1] + "…"
    return f"{kind}: {names or 'all'} ▾"


def choices(kind: str, groups: tuple[board.Group, ...], chosen: frozenset[str],
            order: tuple[str, ...] = STATUSES) -> list[tuple[str, int]]:
    """What a filter's list of choices offers, with how many workers of the list have each: the roles of the
    workers, and those chosen before; or all the statuses, in the order of the groups (`order`), and a status of
    no group that a worker has, such as one that vahtovik.yaml no longer defines."""
    counts = Counter(w.role if kind == "roles" else w.status for g in groups for w in g.workers)
    names = sorted(set(counts) | chosen) if kind == "roles" else [*order, *sorted(set(counts) - set(order))]
    return [(name, counts.get(name, 0)) for name in names]


MOVES = [Binding("down", "app.move(1)", "next", show=False), Binding("up", "app.move(-1)", "previous", show=False)]


class LimitsLine(Static):
    """The top line. It has the highlight when the list opens: Enter, like `a` or a click, unfolds the accounts."""
    can_focus = True
    BINDINGS = [Binding("enter", "app.accounts", "each account", show=False), *MOVES]

    def on_click(self) -> None:
        self.app.action_accounts()

    def on_focus(self) -> None:
        self.app.focused_id = None


class FilterPart(Static):
    """A part of the filter line: `roles` and `statuses` open their lists of choices, and `× clear` clears the
    filter. The left and right arrows move between the parts."""
    can_focus = True
    BINDINGS = [Binding("enter", "use", show=False), Binding("left", "app.filter_step(-1)", show=False),
                Binding("right", "app.filter_step(1)", show=False), *MOVES]

    def __init__(self, kind: str):
        super().__init__("", id=f"filter-{kind}", classes="part")
        self.kind = kind

    def on_focus(self) -> None:
        self.app.focused_id = None

    async def on_click(self, event: events.Click) -> None:
        event.stop()
        await self.action_use()

    async def action_use(self) -> None:
        if self.kind == "clear":
            await self.app.action_clear_filter()
        else:
            self.app.action_choose(self.kind)


class Choices(SelectionList):
    """A filter's list of choices, under the filter line: Space or Enter ticks or unticks, Escape closes it."""
    BINDINGS = [Binding("escape", "app.close_choices", "close")]


class SearchInput(Input):
    """Where a search's pattern is typed: Enter searches, Escape gives up, and the up and down arrows go through
    the searches typed before."""
    BINDINGS = [Binding("escape", "app.cancel_search", "give up", show=False),
                Binding("up", "app.search_history(-1)", "earlier", show=False),
                Binding("down", "app.search_history(1)", "later", show=False)]


@dataclass(eq=False)
class Row:
    """A part of the list: a group's title, a worker's block, or a note such as "No workers.". It keeps its lines
    as drawn, without the highlight, and what each line is: "margin" (the empty line above it), "title", "note",
    "lines" (the worker's three lines), or for its watch lines ("entry", n) for its n-th entry, counting both
    lines, ("more", w) and ("none", w) for watch line w's more line and its "—"."""
    kind: str  # "title", "worker" or "note"
    key: str  # the worker's id, the group's title, or "note"
    group: board.Group | None = None
    worker: board.Worker | None = None
    note: str = ""
    start: int = 0  # its first line in the list
    strips: list[Strip] = field(default_factory=list)
    kinds: list = field(default_factory=list)
    shown: tuple | None = None  # what the worker's lines show, to draw them again only when that changed
    render: Callable[[], RenderableType] | None = None  # the worker's three lines
    found: re.Pattern | None = None  # the search whose matches are marked
    current: tuple[int, int] | None = None  # the current match in it: (line, number in the line)
    stale: bool = False  # what it shows changed while it was far from sight: it is drawn when it comes in sight


class WorkerList(ScrollView, can_focus=True):
    """The workers, as one widget that draws only the lines in sight: a widget for each part of each worker made
    every key slow once there were many workers. The highlight is on a worker, or on an entry of its watch lines.
    The arrows move it; the right arrow moves into the watch lines, and the left arrow or Escape back. Enter or a
    click opens a worker's page; on an entry, they jump to its worker. The mouse wheel over a watch line's entries
    scrolls them one at a time, and a click on its more line shows the next ones."""

    BINDINGS = [Binding("down", "move(1)", "next", show=False), Binding("up", "move(-1)", "previous", show=False),
                Binding("enter", "open", "open", show=False), Binding("enter", "jump", "jump to it"),
                Binding("right", "watches", "watches"), Binding("left", "leave", "back", show=False),
                Binding("escape", "leave", "back")]

    def __init__(self, note: str, **kwargs):
        super().__init__(**kwargs)
        self.rows: list[Row] = [Row("note", "note", note=note)]
        self.by_key: dict[str, Row] = {}  # the workers' rows, by worker id
        self.starts: list[int] = []  # the first line of each row
        self.cursor: str | None = None  # the worker with the highlight
        self.entry: int | None = None  # the entry of its watch lines with the highlight; None: the worker itself
        self.tops: dict[tuple[str, int], int] = {}  # the first entry in sight of each watch line: (worker id, w)
        self.flashing: set[str] = set()
        self.styles_for: str | None = None  # the theme of self.colours
        self.colours: dict[str, Style] = {}
        self.options: dict[tuple[int, bool], ConsoleOptions] = {}
        self.drawn_width = 0  # the width the rows were drawn at

    # what it shows

    def ids(self) -> list[str]:
        """The workers shown, in the list's order."""
        return [row.key for row in self.rows if row.kind == "worker"]

    def set_rows(self, groups: tuple[board.Group, ...], old_open: bool, note: str | None) -> None:
        """The groups to show: their titles and their workers, but those of the old group while it is folded."""
        rows = []
        for group in groups:
            rows.append(self._title(group, old_open))
            if group.old and not old_open:
                continue
            for worker in group.workers:
                row = self.by_key.get(worker.id) or Row("worker", worker.id)
                row.worker = worker
                rows.append(row)
        if note is not None:
            rows.append(Row("note", "note", note=note))
        self.rows = rows
        self.by_key = {row.key: row for row in rows if row.kind == "worker"}
        for row in rows:
            if row.kind != "worker":  # a worker's block is drawn when what it shows changed (draw)
                self._render(row)
        if self.cursor in self.by_key and self.entry is not None and self.entry >= len(self._links(self.cursor)):
            self.entry = None
            self.refresh_bindings()
        self._place()

    def draw(self, worker: board.Worker, shown: tuple, render: Callable[[], RenderableType],
             found: re.Pattern | None, current: tuple[int, int] | None) -> bool:
        """Draw a worker's block again, when what it shows changed. False when the worker is not shown."""
        row = self.by_key.get(worker.id)
        if row is None:
            return False
        if shown == row.shown:
            return True
        row.shown, row.worker, row.render, row.found, row.current = shown, worker, render, found, current
        if row.strips and not self._near(row):
            row.stale = True  # such as the marks of a search being typed, in every worker
        else:
            self._render_again(row)
        return True

    def _near(self, row: Row) -> bool:
        """Whether a row is in sight, or within a screen of it."""
        height, top = self.size.height, self.scroll_offset.y
        return row.start < top + 2 * height and row.start + len(row.strips) > top - height

    def _title(self, group: board.Group, old_open: bool) -> Row:
        row = Row("title", group.title, group=group)
        if group.old:
            row.note = f"{'▾' if old_open else '▸'} {group.title} · {len(group.workers)}   " \
                       f"f: {'fold' if old_open else 'unfold'}"
        else:
            row.note = f"▌ {group.title} · {len(group.workers)}"
        return row

    def _render_again(self, row: Row) -> None:
        count = len(row.strips)
        self._render(row)
        if len(row.strips) != count:
            self._place()
        else:
            self.refresh_lines(row.start, count)

    def _render(self, row: Row) -> None:
        """Draw a row's lines at the list's width; nothing until the list has one."""
        width = self.size.width
        if width <= 0:
            return
        row.stale = False
        if row.kind == "title":
            line = Line(" " + row.note, style="bold dim" if row.group.old else "bold", no_wrap=True,
                        overflow="ellipsis")
            row.strips, row.kinds = [Strip.blank(width), self._strip(line, width)], ["margin", "title"]
            return
        if row.kind == "note":
            line = Line("  " + row.note, style="dim", no_wrap=True, overflow="ellipsis")
            row.strips, row.kinds = [Strip.blank(width), self._strip(line, width), Strip.blank(width)], \
                ["margin", "note", "margin"]
            return
        if row.render is None:
            row.strips, row.kinds = [], []
            return
        strips, kinds = [Strip.blank(width)], ["margin"]
        for segments in self.app.console.render_lines(row.render(), self._options(width - 3), pad=True):
            strips.append(Strip([Segment("  "), *segments]).adjust_cell_length(width))
            kinds.append("lines")
        worker, names, number = row.worker, links_width(row.worker), 0
        for which, (label, links) in enumerate((("watching:", worker.watching), ("watched by:", worker.watched_by))):
            top = self._top(worker.id, which)
            if not links:
                strips.append(self._watch_strip(label, Line("—", style="dim"), width))
                kinds.append(("none", which))
            for index in range(top, min(len(links), top + WATCH_SHOWN)):
                line = link_line(links[index], names)
                at = row.current if row.current and row.current[0] == 3 + number + index else None
                mark_matches(line, row.found, at[1] if at else None)
                strips.append(self._watch_strip(label if index == top else "", line, width))
                kinds.append(("entry", number + index))
            if len(links) > WATCH_SHOWN:
                strips.append(self._watch_strip("", Line(more_text(len(links), top), style="dim"), width))
                kinds.append(("more", which))
            number += len(links)
        row.strips, row.kinds = strips, kinds

    def _strip(self, line: Line, width: int) -> Strip:
        [segments] = self.app.console.render_lines(line, self._options(width - 1, no_wrap=True), pad=True)
        return Strip(segments).adjust_cell_length(width)

    def _options(self, width: int, no_wrap: bool = False) -> ConsoleOptions:
        """Rich's options to draw lines this wide, made once for each width: making them asks for the size of
        the terminal."""
        key = (max(1, width), no_wrap)
        if key not in self.options:
            self.options[key] = self.app.console.options.update(width=key[0], height=None, no_wrap=no_wrap)
        return self.options[key]

    def _watch_strip(self, label: str, content: Line, width: int) -> Strip:
        """A line of a watch line: its label on its first line, then an entry, the more line or "—"."""
        line = Line("    ") + Line(fit(label, ENTRY_X - 4), style="dim") + content
        line.no_wrap, line.overflow = True, "ellipsis"
        return self._strip(line, width)

    def _place(self) -> None:
        """Where each row begins, and how long the list is; then draw what is in sight again."""
        line, self.starts = 0, []
        for row in self.rows:
            row.start = line
            self.starts.append(line)
            line += len(row.strips)
        self.virtual_size = Size(self.size.width, line)
        self.refresh()

    def on_resize(self) -> None:
        """Draw every row again for a new width; a new height, as when the search bar opens, needs nothing."""
        if self.size.width != self.drawn_width:
            self.drawn_width = self.size.width
            for row in self.rows:
                self._render(row)
            self._place()

    # drawing the lines in sight

    def render_line(self, y: int) -> Strip:
        width, line = self.size.width, self.scroll_offset.y + y
        found = self._at(line)
        if found is None:
            return Strip.blank(width, self.rich_style)
        row, local = found
        if row.stale:
            count = len(row.strips)
            self._render(row)
            if len(row.strips) != count:  # its text wraps on more or fewer lines now: the rows below move
                self.call_later(self._place)
                if local >= len(row.strips):
                    return Strip.blank(width, self.rich_style)
        return self._highlighted(row, row.strips[local], row.kinds[local]).adjust_cell_length(width).apply_style(
            self.rich_style)

    def _at(self, line: int) -> tuple[Row, int] | None:
        """The row at a line of the list, and the line's number in the row."""
        at = bisect.bisect_right(self.starts, line) - 1
        if at < 0 or at >= len(self.rows) or line - self.rows[at].start >= len(self.rows[at].strips):
            return None
        return self.rows[at], line - self.rows[at].start

    def _highlighted(self, row: Row, strip: Strip, kind) -> Strip:
        """A line with the backgrounds: the group titles', the highlight's, and a flashing worker's."""
        colours = self._colours()
        if kind == "margin":
            return strip
        if kind == "title":
            return strip.apply_style(colours["boost"])
        if row.kind != "worker":
            return strip
        chosen = self.has_focus and row.key == self.cursor
        if chosen and self.entry is not None and kind == ("entry", self.entry) and strip.cell_length > ENTRY_X:
            left, right = strip.divide([ENTRY_X, strip.cell_length - 1])[:2]
            strip = Strip.join([left, right.apply_style(colours["entry"]), Strip.blank(1)])
        if row.key in self.flashing:
            return strip.apply_style(colours["flash"])
        return strip.apply_style(colours["boost"]) if chosen else strip

    def _colours(self) -> dict[str, Style]:
        """The backgrounds, in the theme's colours, as the list's CSS had them: $boost for a group's title and the
        worker with the highlight, $accent 40% on top for its entry, and $warning 45% for a flashing worker."""
        if self.styles_for != self.app.theme:
            variables = self.app.get_css_variables()
            base = self.background_colors[1]
            boost = base + Color.parse(variables["boost"])
            self.colours = {
                "boost": Style(bgcolor=boost.rich_color),
                "entry": Style(bgcolor=(boost + Color.parse(variables["accent"]).multiply_alpha(0.4)).rich_color),
                "flash": Style(bgcolor=(base + Color.parse(variables["warning"]).multiply_alpha(0.45)).rich_color)}
            self.styles_for = self.app.theme
        return self.colours

    # the highlight

    def select(self, worker_id: str, entry: int | None = None) -> None:
        """Give the highlight to a worker, or to an entry of its watch lines, which then comes in sight in it."""
        mode = (entry is None) != (self.entry is None)
        self.cursor, self.entry = worker_id, entry
        self.app.focused_id = worker_id
        if entry is not None:
            self._reveal(worker_id, entry)
        if mode:
            self.refresh_bindings()
        self.refresh()

    def on_focus(self) -> None:
        if self.cursor not in self.by_key:
            ids = self.ids()
            self.cursor, self.entry = (ids[0] if ids else None), None
        self.app.focused_id = self.cursor
        self.refresh()

    def on_blur(self) -> None:
        self.refresh()

    def show(self, worker_id: str, local: int | None = None, center: bool = False) -> None:
        """Scroll the list so that a worker's block is in sight, or one of its lines; or so it is in the middle."""
        row = self.by_key.get(worker_id)
        if row is None:
            return
        top, bottom = (row.start, row.start + len(row.strips)) if local is None else \
            (row.start + local, row.start + local + 1)
        height, now = self.size.height, round(self.scroll_offset.y)
        if center:
            y = (top + bottom) // 2 - height // 2
        elif top < now:
            y = top
        elif bottom > now + height:
            y = min(top, bottom - height)
        else:
            return
        self.scroll_to(y=max(0, y), animate=False, immediate=True)

    def reveal(self, worker_id: str, line: int) -> None:
        """Bring a line of a worker in sight, as a search names it: its three lines count first, then the entries
        of its watch lines."""
        if line < 3:
            self.show(worker_id)
            return
        self._reveal(worker_id, line - 3)
        self._show_entry(worker_id, line - 3)

    def _reveal(self, worker_id: str, entry: int) -> None:
        """Scroll an entry's watch line so that the entry is in sight in it."""
        worker = self.by_key[worker_id].worker
        which, index = (0, entry) if entry < len(worker.watching) else (1, entry - len(worker.watching))
        top = self._top(worker_id, which)
        if index < top:
            self._set_top(worker_id, which, index)
        elif index >= top + WATCH_SHOWN:
            self._set_top(worker_id, which, index - WATCH_SHOWN + 1)

    def _show_entry(self, worker_id: str, entry: int) -> None:
        row = self.by_key.get(worker_id)
        if row is not None and ("entry", entry) in row.kinds:
            self.show(worker_id, row.kinds.index(("entry", entry)))

    def _top(self, worker_id: str, which: int) -> int:
        worker = self.by_key[worker_id].worker
        count = len(worker.watching if which == 0 else worker.watched_by)
        return max(0, min(self.tops.get((worker_id, which), 0), count - WATCH_SHOWN))

    def _set_top(self, worker_id: str, which: int, top: int) -> None:
        if self.tops.get((worker_id, which), 0) != top:
            self.tops[(worker_id, which)] = top
            self._render_again(self.by_key[worker_id])

    def _links(self, worker_id: str | None) -> tuple[board.Link, ...]:
        row = self.by_key.get(worker_id) if worker_id else None
        return (*row.worker.watching, *row.worker.watched_by) if row and row.worker else ()

    def entry_link(self) -> board.Link | None:
        """The worker of the entry with the highlight."""
        links = self._links(self.cursor)
        return links[self.entry] if self.entry is not None and self.entry < len(links) else None

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """The keys of a worker, or those of an entry: Escape on a worker is the list's, which hides a search."""
        if action == "open":
            return self.entry is None and self.cursor is not None
        if action in ("jump", "leave"):
            return self.entry is not None
        if action == "watches":
            return self.entry is None and bool(self._links(self.cursor))
        return True

    def action_move(self, step: int) -> None:
        if self.entry is not None:
            entry = max(0, min(len(self._links(self.cursor)) - 1, self.entry + step))
            self.select(self.cursor, entry)
            self._show_entry(self.cursor, entry)
            return
        ids = self.ids()
        at = ids.index(self.cursor) if self.cursor in ids else -1
        if at + step < 0:
            self.app.query_one("#filter-roles").focus()  # above the workers: the filter line
            return
        if ids:
            self.select(ids[min(len(ids) - 1, at + step)])
            self.show(self.cursor)

    def action_watches(self) -> None:
        self.select(self.cursor, 0)
        self._show_entry(self.cursor, 0)

    def action_leave(self) -> None:
        self.select(self.cursor)

    def action_open(self) -> None:
        self.app.open_worker(self.cursor)

    async def action_jump(self) -> None:
        link = self.entry_link()
        if link is not None:
            await self.app.jump(link)

    def flash(self, worker_id: str) -> None:
        """Let a worker's block flash for FLASH seconds, after a jump to it."""
        self.flashing.add(worker_id)
        self.refresh()

        def done() -> None:
            self.flashing.discard(worker_id)
            self.refresh()
        self.set_timer(FLASH, done)

    # the mouse

    async def on_click(self, event: events.Click) -> None:
        found = self._at(round(self.scroll_offset.y) + event.y)
        if found is None:
            return
        row, local = found
        kind = row.kinds[local]
        if row.kind == "title":
            if row.group.old:
                await self.app.run_action("old")
            return
        if row.kind != "worker" or kind == "margin":
            return
        if isinstance(kind, tuple) and kind[0] == "entry" and event.x >= ENTRY_X:
            await self.app.jump(self._links(row.key)[kind[1]])
        elif isinstance(kind, tuple) and kind[0] == "more" and event.x >= ENTRY_X:
            self._page(row.key, kind[1])
        else:
            self.select(row.key)
            self.app.open_worker(row.key)

    def _page(self, worker_id: str, which: int) -> None:
        """A click on a more line: the next entries, and the first ones again at the end."""
        worker = self.by_key[worker_id].worker
        last = len(worker.watching if which == 0 else worker.watched_by) - WATCH_SHOWN
        top = self._top(worker_id, which)
        self._set_top(worker_id, which, 0 if top >= last else min(last, top + WATCH_SHOWN))

    def _on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        if not self._wheel(event, 1):
            super()._on_mouse_scroll_down(event)

    def _on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        if not self._wheel(event, -1):
            super()._on_mouse_scroll_up(event)

    def _wheel(self, event: events.MouseEvent, step: int) -> bool:
        """The wheel over a watch line's entries scrolls them one at a time, and the list once they can scroll no
        further that way."""
        found = self._at(round(self.scroll_offset.y) + event.y)
        if found is None or event.x < ENTRY_X:
            return False
        row, local = found
        kind = row.kinds[local]
        if row.kind != "worker" or not (isinstance(kind, tuple) and kind[0] == "entry"):
            return False
        which = 0 if kind[1] < len(row.worker.watching) else 1
        count = len(row.worker.watching if which == 0 else row.worker.watched_by)
        target = self._top(row.key, which) + step
        if not 0 <= target <= count - WATCH_SHOWN:
            return False
        self._set_top(row.key, which, target)
        event.prevent_default()
        event.stop()
        return True

    # for tests: what the list shows

    def drawn(self, worker_id: str) -> list[tuple[object, str]]:
        """A worker's lines as drawn, with what each one is, without the empty line above them."""
        row = self.by_key[worker_id]
        if row.stale:
            self._render(row)
        return [(kind, strip.text.rstrip()) for kind, strip in zip(row.kinds, row.strips) if kind != "margin"]

    def titles(self) -> list[str]:
        return [row.note for row in self.rows if row.kind == "title"]

    def place(self, worker_id: str, kind) -> tuple[int, int]:
        """Where a line of a worker is in sight, for a click: (x of its entry, y)."""
        row = self.by_key[worker_id]
        return ENTRY_X, row.start + row.kinds.index(kind) - round(self.scroll_offset.y)


class BoardApp(App):
    """The list. It only shows: changes go through the vahtovik agent and vahtovik's commands."""

    TITLE = "vahtovik"
    ENABLE_COMMAND_PALETTE = False
    CSS = """
    LimitsLine { height: auto; padding: 0 1; }
    LimitsLine:focus { background: $boost; }
    #health { height: auto; padding: 0 1; display: none; text-align: right; }
    #health.shown { display: block; }
    #accounts { height: auto; padding: 0 1 0 3; display: none; }
    #accounts.shown { display: block; }
    #filter { height: 1; padding: 0 1; }
    #filter > .label { width: 6; color: $text-muted; }
    #filter > .part { width: auto; margin-right: 3; }
    #filter > .part:focus { background: $boost; }
    #filter-clear { display: none; }
    #filter-clear.shown { display: block; }
    #count { width: 1fr; text-align: right; color: $text-muted; }
    #chooser { height: auto; display: none; }
    #chooser.shown { display: block; }
    #choices { width: auto; min-width: 30; max-width: 60; height: auto; max-height: 14; }
    #choices-hint { color: $text-muted; padding: 0 1; }
    #searchbar { height: 1; padding: 0 1; display: none; }
    #searchbar.shown { display: block; }
    #search-prompt { width: 1; }
    #search-input { width: 1fr; height: 1; padding: 0; border: none; background: transparent; }
    #search-input.done { display: none; }
    #search-shown { width: 1fr; display: none; }
    #search-shown.shown { display: block; }
    #search-message { width: auto; padding: 0 0 0 2; }
    #list { height: 1fr; }
    """
    BINDINGS = [
        Binding("q", "quit", "quit"),
        Binding("a", "accounts", "each account"),
        Binding("f", "old", "old finished"),
        Binding("r", "choose('roles')", "roles"),
        Binding("s", "choose('statuses')", "statuses"),
        Binding("x", "clear_filter", "clear filter", show=False),
        Binding("slash", "search(False)", "search"),
        Binding("question_mark", "search(True)", "search up", show=False),
        Binding("n", "search_next(False)", "next match", show=False),
        Binding("N", "search_next(True)", "previous match", show=False),
        Binding("escape", "clear_search", "hide the search", show=False),
        Binding("ctrl+c", "quit", show=False, priority=True),
    ]

    def __init__(self, cfg: Config, the_board: board.Board | None = None):
        super().__init__()
        self.cfg = cfg
        self.board = the_board or board.Board(cfg)
        self.focused_id: str | None = None  # the worker with the highlight; None: the top line
        self.snapshot: board.Snapshot | None = None
        self.layout_key: tuple | None = None
        self.widths: dict[str, int] = {}
        self.reading = False
        self.error: str | None = None  # why the last read failed; None after a good one
        self.read_at: float | None = None  # time.monotonic() of the last good read
        self.read_took: float | None = None  # how many seconds it took
        self.beat = False  # the sign: it swaps at each good read
        self.top: tuple | None = None  # what the top line shows, to draw it again only when that changed
        self.old_open = False
        self.frame = 0
        self.filter = Filter()
        self.groups: tuple[board.Group, ...] = ()  # the snapshot's groups, with the workers the filter keeps
        self.choosing: str | None = None  # the filter whose list of choices is open: "roles" or "statuses"
        self.search: Search | None = None  # the last search, for n and N
        self.typing: Search | None = None  # the search being typed: its matches are marked as it is typed
        self.marked = False  # whether the last search's matches are marked; Escape on the list hides them
        self.current: tuple[str, int, int] | None = None  # the current match: (worker id, line, number in the line)
        self.origin: tuple[Widget | None, float, tuple | None, str | None] | None = None  # where the highlight
        # was when the typing began: the widget, the list's scroll, the current match, and the worker
        self.history: list[str] = []  # the searches typed, the oldest first
        self.history_at = 0

    def compose(self) -> ComposeResult:
        with Horizontal(id="searchbar"):
            yield Static("/", id="search-prompt")
            yield SearchInput(id="search-input", compact=True)
            yield Static("", id="search-shown")
            yield Static("", id="search-message")
        yield LimitsLine(limits_line(None), id="limits")
        yield Static("", id="health")
        yield Static("", id="accounts")
        with Horizontal(id="filter"):
            yield Static("show", classes="label")
            yield FilterPart("roles")
            yield FilterPart("statuses")
            yield FilterPart("clear")
            yield Static("", id="count")
        with Vertical(id="chooser"):
            yield Choices(id="choices")
            yield Static("Space or Enter: tick or untick · Escape: close", id="choices-hint")
        yield WorkerList("reading...", id="list")
        yield Footer()

    @property
    def list(self) -> WorkerList:
        return self.query_one("#list", WorkerList)

    def on_mount(self) -> None:
        self._draw_filter()
        self.query_one("#limits", LimitsLine).focus()
        self.set_interval(REFRESH, self.read)
        self.set_interval(SPIN, self.spin)
        self.read()

    def on_unmount(self) -> None:
        self.board.close()

    # reading, in a thread of its own

    def read(self) -> None:
        if self.reading:
            return
        self.reading = True
        self.run_worker(self._read, thread=True, group="read", exit_on_error=False)

    def _read(self) -> None:
        try:
            started = time.monotonic()
            snapshot = self.board.snapshot()
            took = time.monotonic() - started
            self.board.ask(snapshot)
            self.call_from_thread(self.show, snapshot, took)
        except Exception as exc:  # noqa: BLE001 - it shows at the top, and the next read tries again
            self.call_from_thread(self.show_error, f"{type(exc).__name__}: {exc}")
        finally:
            self.reading = False

    # drawing

    def show_error(self, error: str) -> None:
        self.error = error
        self._draw_limits()

    async def show(self, snapshot: board.Snapshot, took: float = 0.0) -> None:
        first = self.snapshot is None
        self.snapshot, self.error = snapshot, None
        self.read_at, self.read_took, self.beat = time.monotonic(), took, not self.beat
        self._draw_limits()
        await self._draw_list()
        if first:  # Python's collector then skips what lives as long as the list: its pauses were 35 ms, now 14
            gc.collect()
            gc.freeze()

    def health(self) -> board.Health:
        read_ago = time.monotonic() - self.read_at if self.read_at is not None else None
        return board.health(self.snapshot, read_ago, self.read_took, self.error, self.board.oldest_wait())

    def _draw_limits(self) -> None:
        """Draw the top line and the accounts' table, when what they show changed."""
        snapshot, health = self.snapshot, self.health()
        top = (snapshot, health, self.beat)
        if top == self.top:
            return
        self.top = top
        self.query_one("#limits", LimitsLine).update(limits_line(snapshot, health, self.beat))
        self.query_one("#health", Static).update(health_line(health))
        self.query_one("#health", Static).set_class(bool(health.reasons), "shown")
        self.query_one("#accounts", Static).update(
            accounts_table(snapshot.limits, snapshot.at) if snapshot else Line(""))

    async def _draw_list(self) -> None:
        snapshot = self.snapshot
        if snapshot is None:
            return
        self.groups = filtered(snapshot.groups, self.filter)
        self._draw_filter()
        key = (self.old_open, tuple((g.title, tuple((w.id, tuple(link.id for link in w.watching),
                                                     tuple(link.id for link in w.watched_by)) for w in g.workers))
                                    for g in self.groups))
        widths = column_widths(self.groups, self.old_open)
        if key != self.layout_key or widths != self.widths:
            self.layout_key, self.widths = key, widths
            self._build()
        for worker in self._shown():
            self._draw_worker(worker)

    def _build(self) -> None:
        """Put the list's groups and workers in place again. The highlight stays on the worker that had it; when
        that worker is gone from the list, it goes to the top line, unless it is outside the list, such as on the
        filter line."""
        shown = self.list
        note = None
        if not self.groups:
            hidden = self.snapshot is not None and self.snapshot.groups
            note = "No workers match the filter. x clears it." if hidden else "No workers."
        shown.set_rows(self.groups, self.old_open, note)
        if (self.focused is None or self.focused is shown) and shown.cursor not in shown.by_key:
            self.restore_focus()

    def _shown(self) -> list[board.Worker]:
        return [w for g in self.groups if self.old_open or not g.old for w in g.workers]

    def _draw_filter(self) -> None:
        """The filter line: what each filter keeps, and how many of the workers the list shows."""
        for kind in ("roles", "statuses"):
            self.query_one(f"#filter-{kind}", FilterPart).update(filter_text(kind, getattr(self.filter, kind),
                                                                             self.board.order))
        clear = self.query_one("#filter-clear", FilterPart)
        clear.update("× clear")
        clear.set_class(bool(self.filter), "shown")
        if self.snapshot is not None:
            total = sum(len(g.workers) for g in self.snapshot.groups)
            shown = sum(len(g.workers) for g in self.groups)
            self.query_one("#count", Static).update(f"{shown} of {total} worker{'' if total == 1 else 's'}")

    def _draw_worker(self, worker: board.Worker) -> None:
        if worker.id not in self.list.by_key:
            return
        description, doing = self.board.description(worker), self.board.currently(worker)
        moving = "running" in (description.progress, doing.progress)
        age = board.ago(doing.at) if doing.at else ""
        marked = self._marked()
        found = pattern(marked.text) if marked else None
        current = self.current[1:] if found and self.current and self.current[0] == worker.id else None
        shown = (worker, description, doing, age, self.frame % len(SPINNER) if moving else None, self.widths,
                 marked, current)
        widths, frame = self.widths, self.frame
        self.list.draw(worker, shown, lambda: worker_block(worker, description, doing, widths, frame, found=found,
                                                           current=current), found, current)

    def spin(self) -> None:
        """Turn the marks of the texts being written, and draw the texts that have just come."""
        self.frame += 1
        self._draw_limits()  # the sign turns orange or red when reads stop coming
        for worker in self._shown():  # each one only if what it shows changed
            self._draw_worker(worker)

    # keys and clicks

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """The list's own keys do nothing on a worker's page."""
        return not (action in LIST_ACTIONS and self.screen is not self.screen_stack[0])

    def action_accounts(self) -> None:
        self.query_one("#accounts", Static).toggle_class("shown")

    def action_move(self, step: int) -> None:
        """Move the highlight from the top line, through the filter line, to the first worker: the list moves it
        through the workers itself."""
        shown = self.list
        order = [self.query_one("#limits", LimitsLine), self.query_one("#filter-roles", FilterPart)]
        order += [shown] if shown.ids() else []
        at = 1 if isinstance(self.focused, FilterPart) else order.index(self.focused) if self.focused in order else 0
        target = order[max(0, min(len(order) - 1, at + step))]
        if target is shown and self.focused is not shown:
            shown.select(shown.ids()[0])
            shown.show(shown.cursor)
        target.focus(scroll_visible=False)

    def action_filter_step(self, step: int) -> None:
        """Move the highlight between the parts of the filter line."""
        parts = [part for part in self.query(FilterPart) if part.display]
        if self.focused in parts:
            parts[max(0, min(len(parts) - 1, parts.index(self.focused) + step))].focus()

    def action_choose(self, kind: str) -> None:
        """Open a filter's list of choices under the filter line, or close it if it is open."""
        if self.choosing == kind:
            self.action_close_choices()
            return
        self.choosing = kind
        chosen = getattr(self.filter, kind)
        offered = choices(kind, self.snapshot.groups if self.snapshot else (), chosen, self.board.order)
        width = max([len(name) for name, _ in offered] or [0])
        box = self.query_one("#choices", Choices)
        box.clear_options()
        box.add_options([Selection(Line(f"{name.ljust(width)}  ") + Line(str(count), style="dim"), name,
                                   name in chosen) for name, count in offered])
        box.border_title = kind
        box.highlighted = 0 if offered else None
        part = self.query_one(f"#filter-{kind}", FilterPart)
        chooser = self.query_one("#chooser", Vertical)
        chooser.styles.padding = (0, 0, 0, max(0, part.region.x - 1))
        chooser.add_class("shown")
        box.focus()

    def action_close_choices(self, back: bool = True) -> None:
        """Close the list of choices; `back`: the highlight goes back to its part of the filter line."""
        kind, self.choosing = self.choosing, None
        self.query_one("#chooser", Vertical).remove_class("shown")
        if kind and back:
            self.query_one(f"#filter-{kind}", FilterPart).focus()

    def on_descendant_focus(self, event: events.DescendantFocus) -> None:
        """The list of choices closes when the highlight goes elsewhere than to it or to the filter line, and the
        typing of a search ends when the highlight leaves the search bar, as after a click on a worker."""
        if self.choosing and not isinstance(event.widget, (Choices, FilterPart)):
            self.action_close_choices(back=False)
        if self.typing is not None and not isinstance(event.widget, SearchInput):
            self.action_cancel_search(back=False)

    async def on_selection_list_selected_changed(self, event: SelectionList.SelectedChanged) -> None:
        if self.choosing:
            self.filter = replace(self.filter, **{self.choosing: frozenset(event.selection_list.selected)})
            await self._draw_list()

    async def action_clear_filter(self) -> None:
        if self.choosing:
            self.action_close_choices()
        self.filter = Filter()
        await self._draw_list()
        if isinstance(self.focused, FilterPart) and not self.focused.display:
            self.query_one("#filter-roles", FilterPart).focus()

    # searching, as in Vim

    def action_search(self, up: bool) -> None:
        """Open the search bar at the top, as Vim's `/`, or `?` to search up the list."""
        if self.typing is not None:
            return
        self.origin = (self.focused, self.list.scroll_y, self.current, self.list.cursor)
        self.typing = Search("", up)
        self.history_at = len(self.history)
        box = self.query_one("#search-input", SearchInput)
        box.value = ""
        self._show_bar(editing=True)
        box.focus()

    async def on_input_changed(self, event: Input.Changed) -> None:
        """Mark the matches as the pattern is typed, and show the first one from where the highlight is, without
        moving the highlight, as Vim's `incsearch` does."""
        if event.input.id != "search-input" or self.typing is None:
            return
        self.typing = Search(event.value, self.typing.up)
        found = self._all_matches(self.typing) if event.value else []
        if found:
            await self._land(found[self._from_origin(found, self.typing.up)[0]], focus=False)
            return
        self.current = None
        self._redraw()
        if self.origin:
            self.list.scroll_to(y=self.origin[1], animate=False)

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        """Enter: go to the first match from where the highlight was, as Vim does; an empty pattern searches again
        for the last one."""
        if event.input.id != "search-input" or self.typing is None:
            return
        up = self.typing.up
        text = event.value or (self.search.text if self.search else "")
        if event.value:
            self.history = [old for old in self.history if old != event.value] + [event.value]
        found = self._all_matches(Search(text, up)) if text else []
        index, wrapped = self._from_origin(found, up) if found else (0, False)
        self._end_typing()
        if not text:
            self._show_bar(False, "E35: No previous regular expression", error=True)
            return
        self.search, self.marked = Search(text, up), True
        if not found:
            self.current = None
            self._redraw()
            self._show_bar(False, f"E486: Pattern not found: {text}", error=True)
            return
        await self._land(found[index], focus=True)
        self._show_bar(False, where(index, len(found), wrapped, up))

    def action_cancel_search(self, back: bool = True) -> None:
        """Escape in the search bar: give the typing up, and go back to where the highlight was, with `back`."""
        if self.typing is None:
            return
        previous = self.origin[2] if self.origin else None
        self._end_typing(back)
        self.current = previous
        self._redraw()
        if self.search and self.marked:
            self._show_bar(False)
        else:
            self.query_one("#searchbar").remove_class("shown")

    async def action_search_next(self, reverse: bool) -> None:
        """`n`: the next match of the last search, in its direction; `N`, the other way. At an end it goes on at
        the other end, and says so."""
        if self.search is None:
            self._show_bar(False, "E35: No previous regular expression", error=True)
            return
        up = self.search.up != reverse
        self.marked = True
        found = self._all_matches(self.search)
        if not found:
            self.current = None
            self._redraw()
            self._show_bar(False, f"E486: Pattern not found: {self.search.text}", error=True)
            return
        index, wrapped = self._step(found, up)
        await self._land(found[index], focus=True)
        self._show_bar(False, where(index, len(found), wrapped, up))

    def action_clear_search(self) -> None:
        """Escape on the list: hide the search bar and the marks, as Vim's `:nohlsearch`; `n` shows them again."""
        if not self.marked:
            return
        self.marked, self.current = False, None
        self.query_one("#searchbar").remove_class("shown")
        self._redraw()

    def action_search_history(self, step: int) -> None:
        """The up and down arrows in the search bar: the searches typed before."""
        if not self.history:
            return
        self.history_at = max(0, min(len(self.history), self.history_at + step))
        box = self.query_one("#search-input", SearchInput)
        box.value = self.history[self.history_at] if self.history_at < len(self.history) else ""
        box.cursor_position = len(box.value)

    def _end_typing(self, back: bool = True) -> None:
        """Close the typing; with `back`, give the highlight back to where it was when the typing began."""
        origin, self.typing, self.origin = self.origin, None, None
        self.query_one("#search-input", SearchInput).add_class("done")
        if not back:
            return
        if origin and origin[0] is not None and origin[0].is_attached:
            if origin[0] is self.list and origin[3] in self.list.by_key:
                self.list.select(origin[3])
            origin[0].focus(scroll_visible=False)
            self.list.scroll_to(y=origin[1], animate=False)
        else:
            self.restore_focus()

    def _show_bar(self, editing: bool, message: str = "", error: bool = False) -> None:
        """The search bar: the pattern being typed, or the last search; and on the right how many matches there
        are and which one is current, or why there is none."""
        search = self.typing if editing else self.search
        self.query_one("#searchbar").add_class("shown")
        self.query_one("#search-prompt", Static).update("?" if search and search.up else "/")
        self.query_one("#search-input", SearchInput).set_class(not editing, "done")
        shown = self.query_one("#search-shown", Static)
        shown.update(Line(search.text if search and not editing else ""))
        shown.set_class(not editing, "shown")
        self.query_one("#search-message", Static).update(Line(message, style=ERROR if error else "dim"))

    def _marked(self) -> Search | None:
        """The search whose matches are marked: the one being typed, or else the last one, unless hidden."""
        if self.typing is not None:
            return self.typing if self.typing.text else None
        return self.search if self.marked else None

    def _searched(self) -> list[board.Worker]:
        """The workers a search goes through, in the list's order: those the filter keeps, the folded ones too."""
        return [w for g in self.groups for w in g.workers]

    def _texts(self, worker: board.Worker) -> list[str]:
        """The text of a worker's lines as the list draws them: its three lines, then its watch lines' entries."""
        lines = worker_lines(worker, self.board.description(worker), self.board.currently(worker), self.widths)
        width = links_width(worker)
        return [line.plain for line in lines] + [link_line(link, width).plain
                                                 for link in (*worker.watching, *worker.watched_by)]

    def _all_matches(self, search: Search) -> list[tuple[int, int, int, str]]:
        """Every match of a search, in the list's order: (the worker's place, line, number in the line, worker
        id). The number in the line, not the column, names a match: the columns of the name line move when the
        old finished workers unfold."""
        found, result = pattern(search.text), []
        for place, worker in enumerate(self._searched()):
            for line, text in enumerate(self._texts(worker)):
                result += [(place, line, number, worker.id) for number in range(len(matches(found, text)))]
        return result

    def _origin_place(self) -> int | None:
        """The place in the list of the worker that had the highlight when the search began, or has it now; None
        when the highlight is above the workers."""
        widget, worker_id = (self.origin[0], self.origin[3]) if self.origin else (self.focused, self.list.cursor)
        ids = [w.id for w in self._searched()]
        return ids.index(worker_id) if widget is self.list and worker_id in ids else None

    def _from_origin(self, found: list[tuple[int, int, int, str]], up: bool) -> tuple[int, bool]:
        """The first match from where the highlight is, down or up the list, and whether it went past an end. Down
        from a worker, its own matches come first; up, those of the workers above it."""
        place = self._origin_place()
        if not up:
            after = [n for n, match in enumerate(found) if place is None or match[0] >= place]
            return (after[0], False) if after else (0, True)
        before = [n for n, match in enumerate(found) if place is not None and match[0] < place]
        return (before[-1], False) if before else (len(found) - 1, True)

    def _step(self, found: list[tuple[int, int, int, str]], up: bool) -> tuple[int, bool]:
        """The match after the current one, down or up the list, and whether it went past an end."""
        ids = [w.id for w in self._searched()]
        if self.current is None or self.current[0] not in ids:
            return self._from_origin(found, up)
        key = (ids.index(self.current[0]), *self.current[1:])
        if not up:
            after = [n for n, match in enumerate(found) if match[:3] > key]
            return (after[0], False) if after else (0, True)
        before = [n for n, match in enumerate(found) if match[:3] < key]
        return (before[-1], False) if before else (len(found) - 1, True)

    async def _land(self, match: tuple[int, int, int, str], focus: bool) -> None:
        """Make a match the current one, and show it: with `focus`, its worker gets the highlight, and the old
        finished workers unfold if it is one of them; without, the list only scrolls to it."""
        _place, line, number, worker_id = match
        self.current = (worker_id, line, number)
        group = next((g for g in self.groups if any(w.id == worker_id for w in g.workers)), None)
        if focus and group is not None and group.old and not self.old_open:
            self.old_open = True
            await self._draw_list()
        self._redraw()
        shown = self.list
        if worker_id not in shown.by_key:
            return
        if focus:
            shown.select(worker_id)
            shown.focus(scroll_visible=False)
        shown.reveal(worker_id, line)

    def _redraw(self) -> None:
        for worker in self._shown():
            self._draw_worker(worker)

    def restore_focus(self) -> None:
        """Give the highlight back to the worker that had it, or to the top line."""
        if self.screen is not self.screen_stack[0]:
            return
        shown = self.list
        if self.focused_id in shown.by_key:
            if shown.cursor != self.focused_id:
                shown.select(self.focused_id)
            shown.focus(scroll_visible=False)
            shown.show(self.focused_id)
        else:
            self.query_one("#limits", LimitsLine).focus()

    async def jump(self, link: board.Link) -> None:
        """Go to a worker in the list, from a watch line: unfold the old finished workers if it is one of them,
        scroll to it, give it the highlight, and let its block flash for FLASH seconds."""
        group = next((g for g in self.groups if any(w.id == link.id for w in g.workers)), None)
        if group is None:
            listed = self.snapshot and any(w.id == link.id for g in self.snapshot.groups for w in g.workers)
            self.notify(f"{link.name} is hidden by the filter: x clears it" if listed
                        else f"{link.name} is not in this list", severity="warning")
            return
        if group.old and not self.old_open:
            self.old_open = True
            await self._draw_list()
        shown = self.list
        if link.id not in shown.by_key:
            return
        shown.select(link.id)
        shown.focus(scroll_visible=False)
        shown.show(link.id, center=True)
        shown.flash(link.id)

    def open_worker(self, worker_id: str) -> None:
        from .board_page import WorkerScreen  # it draws with this module's functions

        self.focused_id = worker_id
        self.push_screen(WorkerScreen(self.board, worker_id))

    async def action_old(self) -> None:
        self.old_open = not self.old_open
        await self._draw_list()


def run(cfg: Config) -> None:
    """Show the list until the person quits it."""
    BoardApp(cfg).run()
