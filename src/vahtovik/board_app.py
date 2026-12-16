"""The terminal list of the workers, drawn with Textual: `vahtovik board`. board.py gives what it shows.

The interface's own thread only draws. A thread of its own reads a snapshot every REFRESH seconds and asks for
the AI texts it needs, which a pool of threads writes (board.Board). A timer every SPIN seconds turns the marks of
the texts being written and shows the texts that have come: a worker's block is drawn again only when what it
shows changed, and the list is built again only when a worker moved, came or went. The sign on the top line swaps
at each good read, green while all is well (board.health), so a list that stopped shows a still sign."""

from __future__ import annotations

import colorsys
import functools
import re
import time
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timezone

from rich.console import Group as Lines
from rich.console import RenderableType
from rich.table import Table
from rich.text import Text as Line
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widget import Widget
from textual.widgets import Footer, Input, SelectionList, Static
from textual.widgets.selection_list import Selection

from . import board
from .config import Config

REFRESH = 2.0  # seconds between two reads of the database
SPIN = 0.15  # seconds between two frames of the marks
SPINNER = "|/-\\"
WHY_SHOWN = 80  # characters of why a text could not be written
WIDTHS = {"name": 40, "role": 24, "when": 14}  # the most the columns of the name line take
WATCH_SHOWN = 2  # entries of a watch line shown at once: the box scrolls to the others
FLASH = 1.5  # seconds a worker's block flashes after a jump to it
FILTER_SHOWN = 40  # characters of the names chosen, on a part of the filter line
STATUSES = tuple(status for _title, statuses in board.GROUPS for status in statuses)
LIST_ACTIONS = {"accounts", "old", "choose", "clear_filter", "search", "search_next", "clear_search"}  # not on a page
MATCH, CURRENT_MATCH = "#000000 on #e3c14d", "bold #000000 on #f0883e"  # yellow, and orange for the current one
ERROR = "bold #e5534b"
HEALTH_COLOURS = {board.WELL: "#3fb950", board.LATE: "#d9a21b", board.DOWN: "#e5534b"}  # green, orange, red
STATUS_STYLES = {"running": "bold #4f8ff7", "background": "bold #a66bd9", "waiting": "bold #d9a21b",
                 "maintenance": "bold #e5534b", "failed": "bold #e5534b", "finished": "bold #3fb950"}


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
    head.append(fit(worker.when, widths["when"]), style=STATUS_STYLES.get(worker.status, "dim"))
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
    line.append(link.status, style=STATUS_STYLES.get(link.status, "dim"))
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


def filter_text(kind: str, chosen: frozenset[str]) -> str:
    """A part of the filter line, such as "roles: all ▾" or "statuses: running, waiting ▾"."""
    names = ", ".join(sorted(chosen, key=lambda name: (STATUSES.index(name) if name in STATUSES else 0, name)))
    if len(names) > FILTER_SHOWN:
        names = names[:FILTER_SHOWN - 1] + "…"
    return f"{kind}: {names or 'all'} ▾"


def choices(kind: str, groups: tuple[board.Group, ...], chosen: frozenset[str]) -> list[tuple[str, int]]:
    """What a filter's list of choices offers, with how many workers of the list have each: the roles of the
    workers, and those chosen before; or all the statuses, in the order of the groups."""
    counts = Counter(w.role if kind == "roles" else w.status for g in groups for w in g.workers)
    names = sorted(set(counts) | chosen) if kind == "roles" else list(STATUSES)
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


class GroupTitle(Static):
    def __init__(self, title: str, count: int, old: bool, open_: bool):
        self.old = old
        if old:
            text = f"{'▾' if open_ else '▸'} {title} · {count}   f: {'fold' if open_ else 'unfold'}"
        else:
            text = f"▌ {title} · {count}"
        super().__init__(text, classes="group old" if old else "group")

    async def on_click(self) -> None:
        if self.old:
            await self.app.run_action("old")


class WatchEntry(Static):
    """Another worker in a watch line: Enter or a click jumps to it in the list."""
    can_focus = True
    BINDINGS = [Binding("enter", "jump", "jump to it"), Binding("up", "step(-1)", show=False),
                Binding("down", "step(1)", show=False), Binding("left", "leave", "back", show=False),
                Binding("escape", "leave", "back")]

    def __init__(self, link: board.Link, width: int):
        super().__init__(link_line(link, width), classes="entry")  # its worker from the start, before a draw
        self.link = link

    def block(self) -> WorkerBlock:
        return next(widget for widget in self.ancestors if isinstance(widget, WorkerBlock))

    def on_focus(self) -> None:
        self.app.focused_id = self.block().worker_id

    async def on_click(self, event: events.Click) -> None:
        event.stop()  # not the click on the worker, which opens its page
        await self.action_jump()

    async def action_jump(self) -> None:
        await self.app.jump(self.link)

    def action_step(self, step: int) -> None:
        self.block().step_entry(self, step)

    def action_leave(self) -> None:
        self.block().focus()


class WatchScroll(VerticalScroll):
    """A watch line's entries, WATCH_SHOWN at once. The mouse wheel scrolls them one at a time, and the list once
    they can scroll no further that way."""
    can_focus = False

    def _on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        self._wheel(event, 1)

    def _on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        self._wheel(event, -1)

    def _wheel(self, event: events.MouseEvent, step: int) -> None:
        event.prevent_default()  # not Textual's own scrolling, by several lines
        target = round(self.scroll_y) + step
        if 0 <= target <= self.max_scroll_y:
            self.scroll_to(y=target, animate=False)
            event.stop()

    def watch_scroll_y(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_y(old_value, new_value)
        if isinstance(self.parent, Vertical) and isinstance(self.parent.parent, WatchLine):
            self.parent.parent.draw_more(round(new_value))


class MoreLine(Static):
    """How many entries are out of sight. A click shows the next ones, and the first ones again at the end."""

    def on_click(self, event: events.Click) -> None:
        event.stop()
        box = self.parent.query_one(WatchScroll)
        if box.scroll_y >= box.max_scroll_y:
            box.scroll_home(animate=False)
        else:
            box.scroll_to(y=min(box.max_scroll_y, round(box.scroll_y) + WATCH_SHOWN), animate=False)


class WatchLine(Horizontal):
    """One of a worker's two watch lines: its label, the other workers, and how many of them are out of sight."""

    def __init__(self, label: str, links: tuple[board.Link, ...], width: int):
        super().__init__(classes="watchline")
        self.label, self.links, self.width = label, links, width

    def compose(self) -> ComposeResult:
        yield Static(Line(self.label, style="dim"), classes="label")
        with Vertical(classes="box"):
            if not self.links:
                yield Static(Line("—", style="dim"))
                return
            box = WatchScroll()
            box.styles.height = min(len(self.links), WATCH_SHOWN)
            with box:
                for link in self.links:
                    yield WatchEntry(link, self.width)
            if len(self.links) > WATCH_SHOWN:
                yield MoreLine(more_text(len(self.links), 0), classes="more")

    def draw(self, links: tuple[board.Link, ...], width: int, found: re.Pattern | None = None,
             current: int | None = None, current_number: int = 0) -> bool:
        """Draw the entries again, as their workers' statuses change: the same workers, as the list is built again
        when the watches change. With a search, its matches are marked; `current`: the entry with the current
        match, and `current_number` its number in the entry. False while its entries are not all there yet."""
        self.links = links
        entries = list(self.query(WatchEntry))
        if len(entries) != len(links):
            return False
        for number, (entry, link) in enumerate(zip(entries, links)):
            entry.link = link
            line = link_line(link, width)
            mark_matches(line, found, current_number if number == current else None)
            entry.update(line)
        return True

    def draw_more(self, top: int) -> None:
        for more in self.query(MoreLine):
            more.update(more_text(len(self.links), top))


class WorkerBlock(Vertical):
    """A worker in the list: its three lines and its two watch lines. The arrows move the highlight to it, Enter or
    a click opens its page, and the right arrow moves into its watch lines."""
    can_focus = True
    BINDINGS = [Binding("enter", "open", "open", show=False), Binding("right", "watches", "watches"), *MOVES]

    def __init__(self, worker: board.Worker):
        super().__init__(classes="worker")
        self.worker_id, self.worker = worker.id, worker
        self.shown: tuple | None = None  # what it shows, to redraw only when that changed

    def compose(self) -> ComposeResult:
        yield Static("", classes="lines")
        width = links_width(self.worker)
        yield WatchLine("watching:", self.worker.watching, width)
        yield WatchLine("watched by:", self.worker.watched_by, width)

    def draw(self, worker: board.Worker, lines: RenderableType, found: re.Pattern | None = None,
             current: tuple[int, int] | None = None) -> bool:
        """Draw the block, with the matches of a search marked in its watch lines; `current`: the current match,
        as (line, number in the line), the watch lines' entries counting after the three lines. False while its
        parts are not all there yet, so that the next tick draws it again: the timer may come while the list is
        built, after the block has its watch lines and before they have their entries."""
        parts, watch_lines = self.query(".lines"), self.query(WatchLine)
        if not parts or len(watch_lines) != 2:
            return False
        self.worker = worker
        parts.first(Static).update(lines)
        width = links_width(worker)
        line, number = current or (-1, 0)
        drawn = [watch_lines[0].draw(worker.watching, width, found, line - 3, number),
                 watch_lines[1].draw(worker.watched_by, width, found, line - 3 - len(worker.watching), number)]
        return all(drawn)

    def entry(self, line: int) -> WatchEntry | None:
        """The watch lines' entry that a search's line number names: the entries count after the three lines."""
        entries = list(self.query(WatchEntry))
        return entries[line - 3] if 3 <= line < 3 + len(entries) else None

    def on_focus(self) -> None:
        self.app.focused_id = self.worker_id

    def on_click(self) -> None:
        self.action_open()

    def action_open(self) -> None:
        self.app.open_worker(self.worker_id)

    def action_watches(self) -> None:
        entries = list(self.query(WatchEntry))
        if entries:
            entries[0].focus()

    def step_entry(self, entry: WatchEntry, step: int) -> None:
        entries = list(self.query(WatchEntry))
        entries[max(0, min(len(entries) - 1, entries.index(entry) + step))].focus()


class BoardApp(App):
    """The list. It only shows: changes go through the vahtovik agent and vahtovik's commands."""

    TITLE = "vahtovik"
    ENABLE_COMMAND_PALETTE = False
    CSS = """
    LimitsLine { height: auto; padding: 0 1; }
    LimitsLine:focus, .worker:focus, .worker:focus-within { background: $boost; }
    .worker.flash { background: $warning 45%; }
    .watchline { height: auto; padding: 0 0 0 2; }
    .watchline > .label { width: 13; }
    .watchline > .box { width: 1fr; height: auto; }
    WatchScroll { scrollbar-size-vertical: 0; }
    .entry { height: 1; }
    .entry:focus { background: $accent 40%; }
    .more { color: $text-muted; }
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
    .group { margin-top: 1; padding: 0 1; background: $boost; text-style: bold; }
    .group.old { color: $text-muted; }
    .worker { height: auto; padding: 0 1 0 2; margin-top: 1; }
    #empty { padding: 1 2; color: $text-muted; }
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
        self.blocks: dict[str, WorkerBlock] = {}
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
        self.origin: tuple[Widget | None, float] | None = None  # where the highlight was when the typing began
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
        with VerticalScroll(id="list"):
            yield Static("reading...", id="empty")
        yield Footer()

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
        self.snapshot, self.error = snapshot, None
        self.read_at, self.read_took, self.beat = time.monotonic(), took, not self.beat
        self._draw_limits()
        await self._draw_list()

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
            await self._build()
        for worker in self._shown():
            self._draw_worker(worker)

    async def _build(self) -> None:
        """Build the list again: its group titles and a block for each worker shown. The highlight goes back to
        the worker that had it, unless it is outside the list, such as on the filter line."""
        container = self.query_one("#list", VerticalScroll)
        outside = self.focused is not None and container not in self.focused.ancestors_with_self
        widgets: list[Static] = []
        self.blocks = {}
        for group in self.groups:
            widgets.append(GroupTitle(group.title, len(group.workers), group.old, self.old_open))
            if group.old and not self.old_open:
                continue
            for worker in group.workers:
                self.blocks[worker.id] = WorkerBlock(worker)
                widgets.append(self.blocks[worker.id])
        if not widgets:
            hidden = self.snapshot is not None and self.snapshot.groups
            widgets.append(Static("No workers match the filter. x clears it." if hidden else "No workers.",
                                  id="empty"))
        await container.remove_children()
        await container.mount_all(widgets)
        if not outside:
            self.restore_focus()

    def _shown(self) -> list[board.Worker]:
        return [w for g in self.groups if self.old_open or not g.old for w in g.workers]

    def _draw_filter(self) -> None:
        """The filter line: what each filter keeps, and how many of the workers the list shows."""
        for kind in ("roles", "statuses"):
            self.query_one(f"#filter-{kind}", FilterPart).update(filter_text(kind, getattr(self.filter, kind)))
        clear = self.query_one("#filter-clear", FilterPart)
        clear.update("× clear")
        clear.set_class(bool(self.filter), "shown")
        if self.snapshot is not None:
            total = sum(len(g.workers) for g in self.snapshot.groups)
            shown = sum(len(g.workers) for g in self.groups)
            self.query_one("#count", Static).update(f"{shown} of {total} worker{'' if total == 1 else 's'}")

    def _draw_worker(self, worker: board.Worker) -> None:
        block = self.blocks.get(worker.id)
        if block is None:
            return
        description, doing = self.board.description(worker), self.board.currently(worker)
        moving = "running" in (description.progress, doing.progress)
        age = board.ago(doing.at) if doing.at else ""
        marked = self._marked()
        found = pattern(marked.text) if marked else None
        current = self.current[1:] if found and self.current and self.current[0] == worker.id else None
        shown = (worker, description, doing, age, self.frame % len(SPINNER) if moving else None, self.widths,
                 marked, current)
        if shown != block.shown and block.draw(
                worker, worker_block(worker, description, doing, self.widths, self.frame, found=found,
                                     current=current), found, current):
            block.shown = shown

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
        """Move the highlight from the top line, through the filter line, through the workers, in the order the
        list shows them."""
        order = [self.query_one("#limits", LimitsLine), self.query_one("#filter-roles", FilterPart),
                 *self.blocks.values()]
        at = 1 if isinstance(self.focused, FilterPart) else order.index(self.focused) if self.focused in order else 0
        order[max(0, min(len(order) - 1, at + step))].focus()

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
        offered = choices(kind, self.snapshot.groups if self.snapshot else (), chosen)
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
        self.origin = (self.focused, self.query_one("#list", VerticalScroll).scroll_y, self.current)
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
            self.query_one("#list", VerticalScroll).scroll_to(y=self.origin[1], animate=False)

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
            origin[0].focus(scroll_visible=False)
            self.query_one("#list", VerticalScroll).scroll_to(y=origin[1], animate=False)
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
        widget = self.origin[0] if self.origin else self.focused
        block = next((w for w in widget.ancestors_with_self if isinstance(w, WorkerBlock)), None) if widget else None
        ids = [w.id for w in self._searched()]
        return ids.index(block.worker_id) if block and block.worker_id in ids else None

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
        block = self.blocks.get(worker_id)
        if block is None:
            return
        if focus:
            self.focused_id = worker_id
            block.focus()
        else:
            self.query_one("#list", VerticalScroll).scroll_to_widget(block, animate=False)
        entry = block.entry(line)
        if entry is not None:
            entry.scroll_visible(animate=False)

    def _redraw(self) -> None:
        for worker in self._shown():
            self._draw_worker(worker)

    def restore_focus(self) -> None:
        """Give the highlight back to the worker that had it, or to the top line."""
        if self.screen is not self.screen_stack[0]:
            return
        target = self.blocks.get(self.focused_id) if self.focused_id else None
        (target or self.query_one("#limits", LimitsLine)).focus()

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
        block = self.blocks.get(link.id)
        if block is None:
            return
        self.focused_id = link.id
        block.focus(scroll_visible=False)
        container = self.query_one("#list", VerticalScroll)
        self.call_after_refresh(lambda: container.scroll_to_center(block, animate=False))
        block.add_class("flash")
        self.set_timer(FLASH, lambda: block.remove_class("flash"))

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
