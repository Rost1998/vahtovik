"""A worker's page in the terminal list (`vahtovik board`): a click or Enter on a worker opens it, Escape goes back.

Top to bottom: the worker's three lines from the list; all that vahtovik knows about it; its artifacts, folded; the
brief, an AI text of what the worker has now and how it got there; its session's screen, read-only, with the history
above it to scroll back to; the Tell bar, which passes a message as `vahtovik tell` does; and a button that opens
the worker's own window as `vahtovik open` does, until the person detaches from it.

As in the list, the interface's own thread only draws: the page's data is read every PAGE_EVERY seconds and the
screen every SCREEN_EVERY seconds, each in a thread of its own, and drawn only when it changed. The screen's
history and its visible part are drawn apart, as the visible part changes every second while the history changes
only when lines scroll off; and the history is drawn in pieces of PIECE lines, so that new lines draw only the last
piece again, however long the history is."""

from __future__ import annotations

import os
import subprocess
import sys

from rich.console import Group as Lines
from rich.console import RenderableType
from rich.markdown import Markdown
from rich.table import Table
from rich.text import Text as Line
from textual.app import ComposeResult, SuspendNotSupported
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.screen import Screen
from textual.widgets import Button, Collapsible, Footer, Input, Static

from . import board, operations
from .board_app import SPINNER, worker_block
from .state import State
from .tmux import Tmux

PAGE_EVERY = 2.0  # seconds between two reads of the page's data
SCREEN_EVERY = 1.0  # seconds between two reads of the worker's screen
PIECE = 500  # lines of the screen's history drawn as one piece: new lines draw only the last piece again
GREEN, RED = "#3fb950", "bold #e5534b"


def open_note() -> str:
    """What the button next to the note does, and how to come back from the window it opens."""
    detach = ("the prefix twice, then d: Ctrl-b Ctrl-b d with tmux's own keys" if os.environ.get("TMUX")
              else "the prefix, then d: Ctrl-b d with tmux's own keys")
    return (f"its tmux window, as `vahtovik open` shows it; to come back here, detach: {detach}. Without a "
            "running session it starts one, which costs what a turn costs")


def pieces(lines: tuple[str, ...], start: int) -> dict[int, str]:
    """The history in pieces of PIECE lines, by number: the line numbered n is in piece n // PIECE."""
    if not lines:
        return {}
    return {number: "\n".join(lines[max(0, number * PIECE - start):(number + 1) * PIECE - start])
            for number in range(start // PIECE, (start + len(lines) - 1) // PIECE + 1)}


def facts_table(page: board.Page) -> RenderableType:
    """All that vahtovik knows about the worker."""
    facts = Table.grid(padding=(0, 2))
    facts.add_column(style="dim", no_wrap=True)
    facts.add_column(ratio=1)
    for fact in page.facts:
        facts.add_row(fact.label, fact.text)
    return facts


def artifacts_table(page: board.Page) -> RenderableType:
    """The worker's artifacts, the newest first."""
    artifacts = Table.grid(padding=(0, 2))
    artifacts.add_column(style="dim", no_wrap=True)
    artifacts.add_column(ratio=1)
    artifacts.add_column(style="dim", no_wrap=True)
    for artifact in page.artifacts:
        title = Line(artifact.title)
        if artifact.url:
            title.append(f"  {artifact.url}", style="dim")
        artifacts.add_row(artifact.status, title, artifact.seen)
    return artifacts


def brief_block(text: board.Text, frame: int) -> RenderableType:
    """The brief, with how old it is; or that it is being written, waits for its turn, or could not be written."""
    note = {"running": f"{SPINNER[frame % len(SPINNER)]} writing the brief...", "queued": "· the brief waits for its turn",
            "failed": f"no brief: {text.why}"}.get(text.progress, "")
    if text.at:
        note = f"written {board.ago(text.at)}" + (f" · {note}" if note else "")
    parts: list[RenderableType] = [Line(note, style="dim")] if note else []
    if text.text:
        parts.insert(0, Markdown(text.text))
    elif not note:
        parts.append(Line("no brief yet", style="dim"))
    return Lines(*parts)


class WorkerScreen(Screen):
    """The page of one worker."""

    BINDINGS = [Binding("escape", "back", "back to the list"), Binding("ctrl+o", "open_window", "open its window")]
    CSS = """
    #head { height: auto; padding: 0 1 1 1; border-bottom: solid $panel-lighten-2; }
    #page { height: 1fr; padding: 0 1; }
    #facts { height: auto; margin-top: 1; }
    #artifacts-fold { margin-top: 1; padding: 0; border-top: none; background: transparent; }
    #artifacts-fold.empty { display: none; }
    #artifacts-fold > Contents { padding: 0 0 0 2; }
    #artifacts { height: auto; }
    #brief { height: auto; margin-top: 1; padding: 0 1; border: round $accent 50%; background: $boost; }
    #screen { height: 20; margin-top: 1; border: round $panel-lighten-2; overflow-x: auto; }
    #screen > Static { width: auto; }
    #tellbar { height: auto; margin-top: 1; }
    #tell-label { width: auto; padding: 0 1 0 0; text-style: bold; }
    #tell { width: 1fr; padding: 0 1; background: $boost; }
    #told { height: auto; padding: 0 1; }
    #openbar { height: auto; }
    #open-note { width: 1fr; padding: 0 0 0 2; color: $text-muted; }
    #opened { height: auto; padding: 0 1; }
    """

    def __init__(self, the_board: board.Board, worker_id: str):
        super().__init__()
        self.board, self.worker_id = the_board, worker_id
        self.page: board.Page | None = None
        self.view: board.SessionView | None = None
        self.reading = {"page": False, "screen": False}
        self.shown: dict[str, object] = {}  # what each part shows, to draw it again only when that changed
        self.parsed: dict[int, tuple[str, Line]] = {}  # the history's pieces, read in the screen's thread
        self.pieces: dict[int, tuple[str, Static]] = {}  # the history's pieces drawn: number -> (text, widget)

    def compose(self) -> ComposeResult:
        yield Static("reading...", id="head")
        with VerticalScroll(id="page"):
            yield Static("", id="facts")
            with Collapsible(title="Artifacts", collapsed=True, id="artifacts-fold", classes="empty"):
                yield Static("", id="artifacts")
            yield Static("", id="brief")
            with VerticalScroll(id="screen"):
                yield Static("", id="visible")
            with Horizontal(id="tellbar"):
                yield Static("Tell:", id="tell-label")
                yield Input(placeholder="a message, then Enter: it goes as `vahtovik tell` sends it", id="tell",
                            compact=True)
            yield Static("", id="told")
            with Horizontal(id="openbar"):
                yield Button("Open its window", id="open", variant="primary", compact=True)
                yield Static(open_note(), id="open-note")
            yield Static("", id="opened")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#brief").border_title = "Brief"
        self.query_one("#screen").border_title = "its screen, read-only"
        self.query_one("#tell", Input).focus()
        self.set_interval(PAGE_EVERY, self.read_page)
        self.set_interval(SCREEN_EVERY, self.read_screen)
        self.set_interval(0.15, self.spin)
        self.read_page()

    # reading, in threads of their own

    def read_page(self) -> None:
        if not self.reading["page"]:
            self.reading["page"] = True
            self.run_worker(self._read_page, thread=True, group="page", exit_on_error=False)

    def _read_page(self) -> None:
        try:
            page = self.board.page(self.worker_id)
            if page is not None:
                self.board.ask_brief(page.worker)
            self.app.call_from_thread(self.show_page, page)
        finally:
            self.reading["page"] = False

    def read_screen(self) -> None:
        if self.page is not None and not self.reading["screen"]:
            self.reading["screen"] = True
            self.run_worker(self._read_screen, thread=True, group="screen", exit_on_error=False)

    def _read_screen(self) -> None:
        try:
            view = self.board.screen(self.page.worker)
            if view == self.view:
                return
            known = self.parsed
            self.parsed = {number: known[number] if number in known and known[number][0] == text
                           else (text, Line.from_ansi(text, no_wrap=True))
                           for number, text in pieces(view.history, view.start).items()}
            text = Line.from_ansi(view.text, no_wrap=True) if view.live else Line(
                view.text or "(no conversation yet)", style="dim", no_wrap=True)
            self.app.call_from_thread(self.show_screen, view, self.parsed, text)
        finally:
            self.reading["screen"] = False

    # drawing

    def show_page(self, page: board.Page | None) -> None:
        if page is None:
            self.query_one("#head", Static).update(Line("This worker is gone.", style="bold"))
            return
        first = self.page is None
        self.page = page
        self._draw("facts", page.facts, lambda: facts_table(page))
        if self.shown.get("artifacts") != page.artifacts:
            fold = self.query_one("#artifacts-fold", Collapsible)
            fold.title = f"Artifacts ({len(page.artifacts)})"
            fold.set_class(not page.artifacts, "empty")
        self._draw("artifacts", page.artifacts, lambda: artifacts_table(page))
        self.spin()
        if first:
            self.read_screen()

    def show_screen(self, view: board.SessionView, parsed: dict[int, tuple[str, Line]], text: Line) -> None:
        box = self.query_one("#screen", VerticalScroll)
        at_end = self.view is None or box.scroll_y >= box.max_scroll_y - 1
        if self.view is None or view.live != self.view.live:
            box.border_title = ("its screen, read-only · scroll up for its history" if view.live
                                else "no open window: its session does not run now · the end of its conversation")
        self._draw_history(box, parsed, at_end)
        self.query_one("#visible", Static).update(text)
        self.view = view
        if at_end:  # unless the person scrolls away before it is drawn
            planned = box.scroll_y
            self.call_after_refresh(lambda: box.scroll_y == planned and box.scroll_end(animate=False,
                                                                                         immediate=True))

    def _draw_history(self, box: VerticalScroll, parsed: dict[int, tuple[str, Line]], at_end: bool) -> None:
        """Draw the pieces of the history that changed, add the new ones, and take away the ones that tmux
        dropped; when those were above the place the person scrolled to, keep that place."""
        gone = [number for number in self.pieces if number not in parsed]
        first = min(parsed, default=None)
        above = sum(self.pieces[number][0].count("\n") + 1 for number in gone if first is not None and number < first)
        for number in gone:
            self.pieces.pop(number)[1].remove()
        for number in sorted(parsed):
            text, line = parsed[number]
            shown = self.pieces.get(number)
            if shown is None:
                later = [other for other in self.pieces if other > number]
                widget = Static(line, classes="piece")
                box.mount(widget, before=self.pieces[min(later)][1] if later else self.query_one("#visible"))
                self.pieces[number] = (text, widget)
            elif shown[0] != text:
                shown[1].update(line)
                self.pieces[number] = (text, shown[1])
        if above and not at_end:
            self.call_after_refresh(lambda: box.scroll_to(y=max(0, box.scroll_y - above), animate=False))

    def spin(self) -> None:
        """The head and the brief, with their marks turning while their AI texts are being written."""
        if self.page is None:
            return
        worker, frame = self.page.worker, self.app.frame
        description, currently = self.board.description(worker), self.board.currently(worker)
        moving = "running" in (description.progress, currently.progress)
        widths = {"name": len(worker.name), "role": len(worker.role), "when": len(worker.when)}
        age = board.ago(currently.at) if currently.at else ""
        self._draw("head", (worker, description, currently, age, frame if moving else None),
                   lambda: worker_block(worker, description, currently, widths, frame))
        brief = self.board.brief(worker)
        self._draw("brief", (brief, board.ago(brief.at) if brief.at else "",
                             frame if brief.progress == "running" else None),
                   lambda: brief_block(brief, frame))

    def _draw(self, part: str, what: object, render) -> None:
        if self.shown.get(part) != what:
            self.shown[part] = what
            self.query_one(f"#{part}", Static).update(render())

    # telling

    def on_input_submitted(self, event: Input.Submitted) -> None:
        message = event.value.strip()
        if not message:
            return
        event.input.disabled = True
        self.query_one("#told", Static).update(Line("sending...", style="dim"))
        self.run_worker(lambda: self._tell(message), thread=True, group="tell", exit_on_error=False)

    def _tell(self, message: str) -> None:
        cfg = self.board.cfg
        try:
            state = State(cfg.db_path)
            try:
                lines, ok = operations.tell(cfg, state, Tmux(cfg), [self.worker_id], message), True
            finally:
                state.close()
        except Exception as exc:  # noqa: BLE001 - it shows under the bar
            lines, ok = [f"could not tell: {exc}"], False
        self.app.call_from_thread(self.told, lines, ok)

    def told(self, lines: list[str], ok: bool) -> None:
        shown = Line()
        for line in lines:
            shown.append(f"→ {line.split(': ', 1)[-1]}\n", style=GREEN if ok else RED)
        self.query_one("#told", Static).update(shown)
        tell = self.query_one("#tell", Input)
        tell.disabled = False
        if ok:
            tell.value = ""
        tell.focus()

    # opening its window

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "open":
            self.action_open_window()

    def action_open_window(self) -> None:
        """Hand the terminal to `vahtovik open` until the person detaches from the worker's window, then show this
        page again as it was."""
        cfg = self.board.cfg
        command = [sys.executable, "-m", "vahtovik", "open", self.worker_id]
        try:
            with self.app.suspend():
                done = subprocess.run(command, cwd=cfg.root, env={**os.environ, "VAHTOVIK_HOME": str(cfg.root)},
                                      stderr=subprocess.PIPE, text=True)
        except SuspendNotSupported:
            self._opened(f"this terminal cannot be handed over: run `vahtovik open {self.worker_id}` in another one",
                         False)
            return
        except OSError as exc:
            self._opened(f"could not run `vahtovik open`: {exc}", False)
            return
        why = [line for line in (done.stderr or "").splitlines() if line.strip()]
        if done.returncode:
            self._opened(why[-1] if why else f"`vahtovik open` failed with exit code {done.returncode}", False)
        else:
            self._opened("`vahtovik open` is done: the session goes on in its window", True)

    def _opened(self, text: str, ok: bool) -> None:
        self.query_one("#opened", Static).update(Line(f"→ {text}", style=GREEN if ok else RED))

    def action_back(self) -> None:
        self.app.pop_screen()
        self.app.call_later(self.app.restore_focus)
