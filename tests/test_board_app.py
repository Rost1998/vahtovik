import asyncio
import io
import threading

from rich.console import Console
from test_board import _conversation, _step
from test_gui import FIVE_HOUR, WEEKLY, _usage, _workers

from vahtovik import board, board_app, summaries, workers


def _text(renderable, width: int = 120) -> str:
    console = Console(file=io.StringIO(), width=width, record=True, color_system=None)
    console.print(renderable)
    return console.export_text()


def _blocks(app) -> dict[str, str]:
    """The text of each worker block shown, by worker key."""
    return {block.worker_id: _text(block.content) for block in app.query(board_app.WorkerBlock)}


def _groups(app) -> list[str]:
    return [_text(title.content).strip() for title in app.query(board_app.GroupTitle)]


async def _until(pilot, check, seconds: float = 5) -> None:
    for _ in range(int(seconds / 0.05)):
        if check():
            return
        await pilot.pause(0.05)
    raise AssertionError("timed out")


def test_the_list_shows_groups_workers_and_limits_and_takes_keys(project, monkeypatch):
    cfg, state, _claude = project.load()
    made = _workers(cfg, state)
    _usage(state, "main", (*FIVE_HOUR, 25, None), (*WEEKLY, 40, None))
    monkeypatch.setattr(summaries, "write", lambda *a: (None, "no AI in this test", summaries.RETRY))

    async def run():
        app = board_app.BoardApp(cfg)
        async with app.run_test(size=(140, 60)) as pilot:
            await _until(pilot, lambda: app.blocks)
            assert _groups(app) == ["▌ needs a person · 1", "▌ running · background · 3", "▌ scheduled · 1",
                                    "▌ finished · 1", f"▸ {board.OLD} · 1   f: unfold"]
            blocks = _blocks(app)
            assert made["old"]["id"] not in blocks
            later = blocks[made["later"]["id"]]
            assert workers.name(made["later"]) in later and "│ r1" in later and "│ in 1h" in later
            assert "opus · xhigh" in later and "Later one" in later and "Currently: check the release" in later
            limits = _text(app.query_one("#limits").content)
            assert "used  25/100% 5-hour · 40/100% weekly" in limits
            assert not app.query_one("#accounts").has_class("shown")
            await pilot.press("a")
            assert app.query_one("#accounts").has_class("shown")
            assert "main" in _text(app.query_one("#accounts").content)
            await pilot.press("f")
            await _until(pilot, lambda: made["old"]["id"] in app.blocks)
            assert _groups(app)[-1] == f"▾ {board.OLD} · 1   f: fold"
            await pilot.click("#limits")  # the mouse does the same
            assert not app.query_one("#accounts").has_class("shown")
            await pilot.click(".group.old")
            await _until(pilot, lambda: made["old"]["id"] not in app.blocks)
            await pilot.press("q")
        assert app.return_code == 0

    asyncio.run(run())


def test_the_accounts_table_says_when_each_limit_resets():
    from datetime import datetime, timedelta, timezone

    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    limits = board.Limits(
        (board.Limit("5-hour", 25, 200, now + timedelta(hours=1, minutes=12)), board.Limit("weekly", 40, 200)),
        (board.Account("main", (("5-hour", 10), ("weekly", 30)), "",
                       (("5-hour", now + timedelta(hours=1, minutes=12)), ("weekly", now + timedelta(days=2, hours=3)))),
         board.Account("old", None, "muted"),
         board.Account("spare", (("5-hour", 15), ("weekly", 10)), "", (("5-hour", now - timedelta(minutes=5)),))))
    rows = {line.split()[0]: line for line in _text(board_app.accounts_table(limits, now)).splitlines() if line.strip()}
    assert "25/200% (in 1h 12m)" in rows["all"] and "40/200% " in rows["all"] + " "
    assert "10% (in 1h 12m)" in rows["main"] and "30% (in 2d 3h)" in rows["main"]
    assert "15%  " in rows["spare"] and "(in" not in rows["spare"]  # a reset that passed: no brackets
    assert "muted, not counted" in rows["old"]


def test_a_text_being_written_turns_and_shows_once_it_comes(project, monkeypatch):
    cfg, state, _claude = project.load()
    row = workers.create(cfg, state, "r1", "busy", "Busy one", "person")
    state.prompt_submitted(row["id"])
    _conversation(cfg, state, row, _step("Building."))
    gate = threading.Event()

    def write(cfg, facts, system, prompt, what):
        gate.wait(5)
        return ("Releases kmod-lve 2.1.14." if "description" in what else "Builds the el9 packages."), None, \
            summaries.RETRY

    monkeypatch.setattr(summaries, "write", write)

    async def run():
        app = board_app.BoardApp(cfg)
        async with app.run_test(size=(140, 30)) as pilot:
            await _until(pilot, lambda: app.blocks)
            await _until(pilot, lambda: any(c in _blocks(app)[row["id"]].splitlines()[1][:3] for c in "|/-\\"))
            block = _blocks(app)[row["id"]]
            assert "Busy one" in block and "Currently: Building." in block  # the title and the last step, until then
            gate.set()
            await _until(pilot, lambda: "Builds the el9 packages." in _blocks(app)[row["id"]])
            await _until(pilot, lambda: "Releases kmod-lve 2.1.14." in _blocks(app)[row["id"]])
            block = _blocks(app)[row["id"]]
            assert " s ago" in block and not any(c in block.splitlines()[1][:3] for c in "|/-\\")
            await pilot.press("q")

    asyncio.run(run())


def test_the_sign_swaps_at_each_read_green_while_all_is_well_and_red_when_reads_fail(project, monkeypatch):
    cfg, state, _claude = project.load()
    workers.create(cfg, state, "r1", "lazy", "Lazy one", "person")
    (cfg.data_dir / board.RUN_LOCK).write_text("run 0\n")  # a run started just now
    monkeypatch.setattr(board, "_load", lambda: 0.1)
    monkeypatch.setattr(summaries, "write", lambda *a: ("Text.", None, summaries.RETRY))
    monkeypatch.setattr(board_app, "REFRESH", 0.2)

    def top(app) -> str:
        return _text(app.query_one("#limits").content, width=160)

    def why(app) -> str:
        shown = app.query_one("#health")
        return _text(shown.content, width=160).strip() if shown.has_class("shown") else ""

    async def run():
        app = board_app.BoardApp(cfg)
        async with app.run_test(size=(160, 30)) as pilot:
            await _until(pilot, lambda: "●" in top(app))
            assert "spent $0.00 in 24 hours · $0.00 in 30 days" in top(app)
            assert app.health() == board.Health(board.WELL) and why(app) == ""
            await _until(pilot, lambda: "○" in top(app))  # the next read swaps it
            real = app.board.snapshot

            def broken():
                raise OSError("disk gone")

            app.board.snapshot = broken
            await _until(pilot, lambda: why(app) == "could not read: OSError: disk gone")
            assert app.health().level == board.DOWN
            app.board.snapshot = real
            await _until(pilot, lambda: why(app) == "")
            assert app.health() == board.Health(board.WELL)
            await pilot.press("q")

    asyncio.run(run())


def test_the_keyboard_moves_through_the_list_and_opens_a_worker_page_with_a_tell_bar(project, monkeypatch):
    from textual.widgets import Collapsible, Input

    from vahtovik import board_page

    cfg, state, _claude = project.load()
    made = _workers(cfg, state)
    _usage(state, "main", (*FIVE_HOUR, 25, None))
    monkeypatch.setattr(summaries, "write", lambda *a, **k: (None, "no AI in this test", summaries.RETRY))

    async def run():
        app = board_app.BoardApp(cfg)
        async with app.run_test(size=(140, 50)) as pilot:
            await _until(pilot, lambda: app.blocks)
            assert isinstance(app.focused, board_app.LimitsLine)  # the top line has the highlight first
            await pilot.press("enter")
            assert app.query_one("#accounts").has_class("shown")
            order = list(app.blocks)
            await pilot.press("down")
            assert app.focused is app.blocks[order[0]]
            await pilot.press("down", "down", "up")
            assert app.focused is app.blocks[order[1]]
            await pilot.press("enter")
            await _until(pilot, lambda: isinstance(app.screen, board_page.WorkerScreen))
            page = app.screen
            await _until(pilot, lambda: page.page is not None and "Spawned" in _text(page.query_one("#facts").content))
            assert workers.name(state.worker(order[1])) in _text(page.query_one("#head").content)
            assert [w.id for w in page.query_one("#page").children] == [
                "facts", "artifacts-fold", "brief", "screen", "tellbar", "told", "openbar", "opened"]
            fold = page.query_one("#artifacts-fold", Collapsible)
            assert fold.has_class("empty")  # this worker has no artifacts: no fold
            state.add_artifact(order[1], "a1", "p1", "src-a", "First item", "https://example.com/a1", "poller",
                               "processed", "a1.json")
            await _until(pilot, lambda: fold.title == "Artifacts (1)" and not fold.has_class("empty"))
            assert fold.collapsed and "First item" in _text(page.query_one("#artifacts").content)
            assert page.query_one("#tell", Input).size.height == 1  # one line high
            assert isinstance(app.focused, Input)  # the Tell bar
            await pilot.press(*"Check it again.", "enter")
            await _until(pilot, lambda: "→" in _text(page.query_one("#told").content))
            assert "it gets the message in a turn at the next run" in _text(page.query_one("#told").content)
            assert page.query_one("#tell", Input).value == ""
            [message] = state.rows("SELECT text, sender FROM inbox WHERE worker = ? AND text = ?", order[1],
                                   "Check it again.")
            assert message["sender"] == "person"
            await pilot.press("escape")
            await _until(pilot, lambda: not isinstance(app.screen, board_page.WorkerScreen))
            await _until(pilot, lambda: app.focused is app.blocks.get(order[1]))
            app.blocks[made["later"]["id"]].action_open()  # what a click does
            await _until(pilot, lambda: isinstance(app.screen, board_page.WorkerScreen))
            await pilot.press("escape")
            await pilot.press("q")

    asyncio.run(run())


def test_the_screen_box_holds_the_history_and_stays_where_the_person_scrolled(project, monkeypatch):
    from textual.containers import VerticalScroll

    from vahtovik import board_page

    cfg, state, _claude = project.load()
    row = workers.create(cfg, state, "r1", "busy", "Busy one", "person")
    monkeypatch.setattr(summaries, "write", lambda *a, **k: (None, "no AI in this test", summaries.RETRY))
    screens = iter(range(1, 1000))
    monkeypatch.setattr(board_page, "SCREEN_EVERY", 0.1)

    async def run():
        app = board_app.BoardApp(cfg)
        monkeypatch.setattr(app.board, "screen", lambda worker: board.SessionView(
            True, f"\x1b[1mscreen {next(screens)}\x1b[0m", tuple(f"history {n}" for n in range(300))))
        async with app.run_test(size=(140, 50)) as pilot:
            await _until(pilot, lambda: app.blocks)
            app.open_worker(row["id"])
            await _until(pilot, lambda: isinstance(app.screen, board_page.WorkerScreen) and app.screen.view)
            page = app.screen
            box = page.query_one("#screen", VerticalScroll)
            assert "history 0" in _text(page.query_one(".piece").content)
            await _until(pilot, lambda: box.max_scroll_y > 0 and box.scroll_y >= box.max_scroll_y - 1)
            box.scroll_to(y=0, animate=False)  # the person scrolls up to read the history
            before = _text(page.query_one("#visible").content)
            await _until(pilot, lambda: _text(page.query_one("#visible").content) != before)
            assert box.scroll_y == 0  # a new screen did not move them back down
            await pilot.press("escape", "q")

    asyncio.run(run())


def test_the_history_is_drawn_in_pieces_and_only_the_pieces_that_changed_again(project, monkeypatch):
    from textual.containers import VerticalScroll

    from vahtovik import board_page

    cfg, state, _claude = project.load()
    row = workers.create(cfg, state, "r1", "busy", "Busy one", "person")
    monkeypatch.setattr(summaries, "write", lambda *a, **k: (None, "no AI in this test", summaries.RETRY))
    monkeypatch.setattr(board_page, "SCREEN_EVERY", 0.1)
    monkeypatch.setattr(board_page, "PIECE", 10)
    views = {"now": board.SessionView(True, "screen", tuple(f"history {n}" for n in range(65)), 0)}

    def firsts(page) -> list[str]:
        return [_text(piece.content).splitlines()[0] for piece in page.query(".piece")]

    async def run():
        app = board_app.BoardApp(cfg)
        monkeypatch.setattr(app.board, "screen", lambda worker: views["now"])
        async with app.run_test(size=(140, 50)) as pilot:
            await _until(pilot, lambda: app.blocks)
            app.open_worker(row["id"])
            await _until(pilot, lambda: isinstance(app.screen, board_page.WorkerScreen) and app.screen.view)
            page = app.screen
            before = dict(page.pieces)
            assert firsts(page) == [f"history {n}" for n in range(0, 65, 10)]
            views["now"] = board.SessionView(True, "screen", tuple(f"history {n}" for n in range(68)), 0)
            await _until(pilot, lambda: page.pieces[6][0].endswith("history 67"))
            assert page.pieces[6][1] is before[6][1]  # the same widget, drawn again
            assert all(page.pieces[n] == before[n] for n in range(6))  # the others were not drawn again
            box = page.query_one("#screen", VerticalScroll)
            box.scroll_to(y=15, animate=False)  # the person reads the history
            await pilot.pause()
            views["now"] = board.SessionView(True, "screen", tuple(f"history {n}" for n in range(10, 70)), 10)
            await _until(pilot, lambda: 0 not in page.pieces and box.scroll_y == 5)  # tmux dropped 10 lines
            assert firsts(page) == [f"history {n}" for n in range(10, 70, 10)]
            views["now"] = board.SessionView(True, "screen", tuple(f"new {n}" for n in range(30)), 0)  # read again
            await _until(pilot, lambda: firsts(page) == ["new 0", "new 10", "new 20"])
            await pilot.press("escape", "q")

    asyncio.run(run())


def test_the_button_hands_the_terminal_to_vahtovik_open_and_shows_the_page_again(project, monkeypatch):
    import contextlib
    import subprocess
    import sys
    import types

    from vahtovik import board_page

    cfg, state, _claude = project.load()
    row = workers.create(cfg, state, "r1", "busy", "Busy one", "person")
    monkeypatch.setattr(summaries, "write", lambda *a, **k: (None, "no AI in this test", summaries.RETRY))
    ran = []
    answers = iter([(1, "some log line\nvahtovik: r1/busy is busy; try again in a moment\n"), (0, "")])

    def run(command, cwd=None, env=None, stderr=None, text=None):
        ran.append((command, cwd, env["VAHTOVIK_HOME"], list(suspended)))  # inside suspend()
        code, err = next(answers)
        return subprocess.CompletedProcess(command, code, None, err)

    monkeypatch.setattr(board_page, "subprocess", types.SimpleNamespace(run=run, PIPE=subprocess.PIPE))
    suspended = []

    async def go():
        app = board_app.BoardApp(cfg)

        @contextlib.contextmanager
        def suspend():  # the test's terminal cannot be handed over
            suspended.append("in")
            yield
            suspended.append("out")

        monkeypatch.setattr(app, "suspend", suspend)
        async with app.run_test(size=(140, 50)) as pilot:
            await _until(pilot, lambda: app.blocks)
            app.open_worker(row["id"])
            await _until(pilot, lambda: isinstance(app.screen, board_page.WorkerScreen) and app.screen.page)
            page = app.screen
            await pilot.press("ctrl+o")
            await _until(pilot, lambda: "is busy" in _text(page.query_one("#opened").content))
            assert ran == [([sys.executable, "-m", "vahtovik", "open", row["id"]], cfg.root, str(cfg.root), ["in"])]
            assert suspended == ["in", "out"]
            await pilot.click("#open")
            await _until(pilot, lambda: "is done" in _text(page.query_one("#opened").content))
            assert isinstance(app.screen, board_page.WorkerScreen)  # the same page, as it was
            await pilot.press("escape", "q")

    asyncio.run(go())
