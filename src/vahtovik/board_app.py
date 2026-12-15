"""The terminal list of the workers, drawn with Textual: `vahtovik board`. board.py gives what it shows.

The interface's own thread only draws. A thread of its own reads a snapshot every REFRESH seconds and asks for
the AI texts it needs, which a pool of threads writes (board.Board). A timer every SPIN seconds turns the marks of
the texts being written and shows the texts that have come: a worker's block is drawn again only when what it
shows changed, and the list is built again only when a worker moved, came or went. The sign on the top line swaps
at each good read, green while all is well (board.health), so a list that stopped shows a still sign."""

from __future__ import annotations

import colorsys
import time
from datetime import datetime, timezone

from rich.console import Group as Lines
from rich.console import RenderableType
from rich.table import Table
from rich.text import Text as Line
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Footer, Static

from . import board
from .config import Config

REFRESH = 2.0  # seconds between two reads of the database
SPIN = 0.15  # seconds between two frames of the marks
SPINNER = "|/-\\"
WHY_SHOWN = 80  # characters of why a text could not be written
WIDTHS = {"name": 40, "role": 24, "when": 14}  # the most the columns of the name line take
WATCH_SHOWN = 2  # entries of a watch line shown at once: the box scrolls to the others
FLASH = 1.5  # seconds a worker's block flashes after a jump to it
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
                 frame: int, now: float | None = None) -> RenderableType:
    """A worker's three lines: its name line, its description, and what it is doing now."""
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
    rows = Table.grid(expand=True)
    rows.add_column(width=2, no_wrap=True)
    rows.add_column(ratio=1)
    rows.add_row(mark(description, frame), about)
    rows.add_row(mark(doing, frame), now_line)
    return Lines(head, rows)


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


def more_text(count: int, top: int) -> str:
    """The line under a watch line's entries: how many are out of sight above and below; "" when none are."""
    below = max(0, count - WATCH_SHOWN - top)
    parts = ([f"{top} above ↑"] if top > 0 else []) + ([f"{below} more ↓"] if below else [])
    return "… " + ", ".join(parts) if parts else ""


def column_widths(snapshot: board.Snapshot, old_shown: bool) -> dict[str, int]:
    """The widths of the name line's columns: the longest of the workers shown, at most WIDTHS."""
    shown = [w for g in snapshot.groups if old_shown or not g.old for w in g.workers]
    return {column: min(most, max([len(getattr(w, column)) for w in shown] or [0]))
            for column, most in WIDTHS.items()}


MOVES = [Binding("down", "app.move(1)", "next", show=False), Binding("up", "app.move(-1)", "previous", show=False)]


class LimitsLine(Static):
    """The top line. It has the highlight when the list opens: Enter, like `a` or a click, unfolds the accounts."""
    can_focus = True
    BINDINGS = [Binding("enter", "app.accounts", "each account", show=False), *MOVES]

    def on_click(self) -> None:
        self.app.action_accounts()

    def on_focus(self) -> None:
        self.app.focused_id = None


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

    def __init__(self, link: board.Link):
        super().__init__("", classes="entry")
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

    def __init__(self, label: str, links: tuple[board.Link, ...]):
        super().__init__(classes="watchline")
        self.label, self.links = label, links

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
                    yield WatchEntry(link)
            if len(self.links) > WATCH_SHOWN:
                yield MoreLine(more_text(len(self.links), 0), classes="more")

    def draw(self, links: tuple[board.Link, ...], width: int) -> None:
        """Draw the entries again, as their workers' statuses change: the same workers, as the list is built again
        when the watches change."""
        self.links = links
        for entry, link in zip(self.query(WatchEntry), links):
            entry.link = link
            entry.update(link_line(link, width))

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
        yield WatchLine("watching:", self.worker.watching)
        yield WatchLine("watched by:", self.worker.watched_by)

    def draw(self, worker: board.Worker, lines: RenderableType) -> bool:
        """Draw the block; False while its parts are not there yet, as the timer may come between its mounting
        and its composing."""
        found, watch_lines = self.query(".lines"), self.query(WatchLine)
        if not found or len(watch_lines) != 2:
            return False
        self.worker = worker
        found.first(Static).update(lines)
        width = min(WIDTHS["name"], max([len(link.name) for link in (*worker.watching, *worker.watched_by)] or [0]))
        watch_lines[0].draw(worker.watching, width)
        watch_lines[1].draw(worker.watched_by, width)
        return True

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

    def compose(self) -> ComposeResult:
        yield LimitsLine(limits_line(None), id="limits")
        yield Static("", id="health")
        yield Static("", id="accounts")
        with VerticalScroll(id="list"):
            yield Static("reading...", id="empty")
        yield Footer()

    def on_mount(self) -> None:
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
        key = (self.old_open, tuple((g.title, tuple((w.id, tuple(link.id for link in w.watching),
                                                     tuple(link.id for link in w.watched_by)) for w in g.workers))
                                    for g in snapshot.groups))
        widths = column_widths(snapshot, self.old_open)
        if key != self.layout_key or widths != self.widths:
            self.layout_key, self.widths = key, widths
            await self._build(snapshot)
        for worker in self._shown():
            self._draw_worker(worker)

    async def _build(self, snapshot: board.Snapshot) -> None:
        """Build the list again: its group titles and a block for each worker shown."""
        container = self.query_one("#list", VerticalScroll)
        widgets: list[Static] = []
        self.blocks = {}
        for group in snapshot.groups:
            widgets.append(GroupTitle(group.title, len(group.workers), group.old, self.old_open))
            if group.old and not self.old_open:
                continue
            for worker in group.workers:
                self.blocks[worker.id] = WorkerBlock(worker)
                widgets.append(self.blocks[worker.id])
        if not widgets:
            widgets.append(Static("No workers.", id="empty"))
        await container.remove_children()
        await container.mount_all(widgets)
        self.restore_focus()

    def _shown(self) -> list[board.Worker]:
        if self.snapshot is None:
            return []
        return [w for g in self.snapshot.groups if self.old_open or not g.old for w in g.workers]

    def _draw_worker(self, worker: board.Worker) -> None:
        block = self.blocks.get(worker.id)
        if block is None:
            return
        description, doing = self.board.description(worker), self.board.currently(worker)
        moving = "running" in (description.progress, doing.progress)
        age = board.ago(doing.at) if doing.at else ""
        shown = (worker, description, doing, age, self.frame % len(SPINNER) if moving else None, self.widths)
        if shown != block.shown and block.draw(worker, worker_block(worker, description, doing, self.widths,
                                                                     self.frame)):
            block.shown = shown

    def spin(self) -> None:
        """Turn the marks of the texts being written, and draw the texts that have just come."""
        self.frame += 1
        self._draw_limits()  # the sign turns orange or red when reads stop coming
        for worker in self._shown():  # each one only if what it shows changed
            self._draw_worker(worker)

    # keys and clicks

    def action_accounts(self) -> None:
        self.query_one("#accounts", Static).toggle_class("shown")

    def action_move(self, step: int) -> None:
        """Move the highlight from the top line through the workers, in the order the list shows them."""
        order = [self.query_one("#limits", LimitsLine), *self.blocks.values()]
        at = order.index(self.focused) if self.focused in order else 0
        order[max(0, min(len(order) - 1, at + step))].focus()

    def restore_focus(self) -> None:
        """Give the highlight back to the worker that had it, or to the top line."""
        if self.screen is not self.screen_stack[0]:
            return
        target = self.blocks.get(self.focused_id) if self.focused_id else None
        (target or self.query_one("#limits", LimitsLine)).focus()

    async def jump(self, link: board.Link) -> None:
        """Go to a worker in the list, from a watch line: unfold the old finished workers if it is one of them,
        scroll to it, give it the highlight, and let its block flash for FLASH seconds."""
        groups = self.snapshot.groups if self.snapshot else ()
        group = next((g for g in groups if any(w.id == link.id for w in g.workers)), None)
        if group is None:
            self.notify(f"{link.name} is not in this list", severity="warning")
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
