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
    """The text of the three lines of each worker shown, by worker id, as the list draws them."""
    shown = app.list
    return {worker_id: "\n".join(text for kind, text in shown.drawn(worker_id) if kind == "lines")
            for worker_id in shown.ids()}


def _drawn(app) -> bool:
    """Whether the list shows its workers, each drawn."""
    shown = app.list
    return bool(shown.ids()) and all(shown.by_key[w].shown is not None and shown.by_key[w].strips
                                     for w in shown.ids())


def _watch_lines(app, worker_id: str) -> list[str]:
    """A worker's two watch lines as they show: each label with the entries in sight, and the more line, with
    single spaces."""
    lines: dict[int, list[str]] = {0: [], 1: []}
    watching = len(app.list.by_key[worker_id].worker.watching)
    for kind, text in app.list.drawn(worker_id):
        if kind == "lines":
            continue
        which = (0 if kind[1] < watching else 1) if kind[0] == "entry" else kind[1]
        words = text.split()
        if words[:1] == ["watching:"]:
            words = words[1:]
        elif words[:2] == ["watched", "by:"]:
            words = words[2:]
        lines[which].append(" ".join(words))
    return [f"{label} " + " | ".join(lines[which]) for which, label in enumerate(("watching:", "watched by:"))]


def _groups(app) -> list[str]:
    return app.list.titles()


def _at(app) -> str | None:
    """The worker with the highlight in the list, or None when the highlight is elsewhere."""
    return app.list.cursor if app.focused is app.list else None


async def _in_sight(pilot, app, worker_id: str, kind) -> tuple[int, int]:
    """Scroll a line of a worker into sight; where it is, for the mouse: (x of a watch line's entries, y)."""
    shown = app.list
    shown.show(worker_id, shown.by_key[worker_id].kinds.index(kind))
    await pilot.pause()
    return shown.place(worker_id, kind)


async def _click(pilot, app, worker_id: str, kind) -> None:
    await pilot.click("#list", offset=await _in_sight(pilot, app, worker_id, kind))


async def _click_title(pilot, app, title: str) -> None:
    shown = app.list
    row = next(row for row in shown.rows if row.kind == "title" and row.key == title)
    shown.scroll_to(y=row.start, animate=False, immediate=True)
    await pilot.pause()
    await pilot.click("#list", offset=(3, row.start + 1 - round(shown.scroll_offset.y)))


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
            await _until(pilot, lambda: _drawn(app))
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
            await _until(pilot, lambda: made["old"]["id"] in app.list.ids())
            assert _groups(app)[-1] == f"▾ {board.OLD} · 1   f: fold"
            await pilot.click("#limits")  # the mouse does the same
            assert not app.query_one("#accounts").has_class("shown")
            await _click_title(pilot, app, board.OLD)
            await _until(pilot, lambda: made["old"]["id"] not in app.list.ids())
            await pilot.press("q")
        assert app.return_code == 0

    asyncio.run(run())


def test_the_accounts_table_says_when_each_limit_resets():
    from datetime import datetime, timedelta, timezone

    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    limits = board.Limits(
        (board.Limit("5-hour", 25, 200, now + timedelta(hours=1, minutes=12)), board.Limit("weekly", 40, 200)),
        (board.Account("main", (("5-hour", 10), ("weekly", 30)), "", (("5-hour", now + timedelta(hours=1, minutes=12)),
                                                                      ("weekly", now + timedelta(days=2, hours=3)))),
         board.Account("old", None, "muted"),
         board.Account("spare", (("5-hour", 15), ("weekly", 10)), "", (("5-hour", now - timedelta(minutes=5)),))))
    rows = {line.split()[0]: line for line in _text(board_app.accounts_table(limits, now)).splitlines() if line.strip()}
    assert "25/200% (in 1h 12m)" in rows["all"] and "40/200% " in rows["all"] + " "
    assert "10% (in 1h 12m)" in rows["main"] and "30% (in 2d 3h)" in rows["main"]
    assert "15%  " in rows["spare"] and "(in" not in rows["spare"]  # a reset that passed: no brackets
    assert "muted, not counted" in rows["old"]


def test_the_watch_lines_show_two_workers_at_once_and_jump_to_the_one_chosen(project, monkeypatch):
    from test_gui import _hours_ago
    from textual import events

    cfg, state, _claude = project.load()
    made = {key: workers.create(cfg, state, "r1", key, key.title(), "person") for key in ("lead", "a", "b", "old")}
    ids = {key: row["id"] for key, row in made.items()}
    for watched in ("a", "b", "old"):
        state.add_watch(ids["lead"], ids[watched])
    state.add_watch(ids["b"], ids["a"])
    state.set_status(ids["old"], "finished")
    state.execute("UPDATE workers SET status_at = ? WHERE id = ?", _hours_ago(48), ids["old"])
    monkeypatch.setattr(summaries, "write", lambda *a, **k: (None, "no AI in this test", summaries.RETRY))
    monkeypatch.setattr(board_app, "FLASH", 0.3)
    name = {key: workers.name(row) for key, row in made.items()}
    scrolled = f"{name['old']} finished | … 1 above ↑"

    async def run():
        app = board_app.BoardApp(cfg)
        async with app.run_test(size=(140, 60)) as pilot:
            await _until(pilot, lambda: _drawn(app) and _watch_lines(app, ids["lead"])[0].count("idle") == 2)
            assert _watch_lines(app, ids["lead"]) == [
                f"watching: {name['a']} idle | {name['b']} idle | … 1 more ↓", "watched by: —"]
            assert _watch_lines(app, ids["a"]) == [
                "watching: —", f"watched by: {name['lead']} idle | {name['b']} idle"]
            where = await _in_sight(pilot, app, ids["lead"], ("entry", 0))
            await pilot._post_mouse_events([events.MouseScrollDown], "#list", offset=where)  # one entry at a time
            await _until(pilot, lambda: _watch_lines(app, ids["lead"])[0].endswith(scrolled))
            await pilot._post_mouse_events([events.MouseScrollUp], "#list", offset=where)
            await _until(pilot, lambda: _watch_lines(app, ids["lead"])[0].endswith("… 1 more ↓"))
            app.list.select(ids["lead"])
            app.list.focus()
            await pilot.press("right")  # into the watch lines
            assert app.list.entry_link().id == ids["a"]
            await pilot.press("down", "down")  # the third one: the box scrolls
            assert app.list.entry_link().id == ids["old"]
            await _until(pilot, lambda: _watch_lines(app, ids["lead"])[0].endswith(scrolled))
            await pilot.press("left")
            assert _at(app) == ids["lead"] and app.list.entry is None
            await pilot.press("right", "down", "down", "enter")  # a jump to a folded finished worker unfolds them
            await _until(pilot, lambda: ids["old"] in app.list.ids() and _at(app) == ids["old"])
            assert app.old_open and ids["old"] in app.list.flashing and app.list.entry is None
            await _until(pilot, lambda: ids["old"] not in app.list.flashing)
            links = app.list._links(ids["a"])
            await _click(pilot, app, ids["a"], ("entry", links.index(next(l for l in links if l.id == ids["b"]))))
            await _until(pilot, lambda: _at(app) == ids["b"])  # a click jumps too, and opens no page
            assert ids["b"] in app.list.flashing and app.screen is app.screen_stack[0]
            await pilot.press("q")

    asyncio.run(run())


def test_the_watch_lines_show_their_workers_after_the_list_is_built_again(project, monkeypatch):
    """When a new watch came, the list was built again, and with 60 workers the drawing timer came before the
    watch lines had their entries: they stayed blank. The entries must show their workers after such a change, also
    those of a worker whose lines do not change after it."""
    cfg, state, _claude = project.load()
    made = {key: workers.create(cfg, state, "r1", key, key.title(), "person") for key in ("lead", "a", "b")}
    ids = {key: row["id"] for key, row in made.items()}
    state.add_watch(ids["lead"], ids["a"])
    monkeypatch.setattr(summaries, "write", lambda *a, **k: (None, "no AI in this test", summaries.RETRY))
    monkeypatch.setattr(board_app, "REFRESH", 0.2)
    name = {key: workers.name(row) for key, row in made.items()}

    async def run():
        app = board_app.BoardApp(cfg)
        async with app.run_test(size=(140, 60)) as pilot:
            await _until(pilot, lambda: _drawn(app) and "idle" in _watch_lines(app, ids["lead"])[0])
            await pilot.pause(0.5)  # the AI texts have failed: nothing that the workers show changes any more
            built = app.layout_key
            state.add_watch(ids["b"], ids["a"])
            await _until(pilot, lambda: app.layout_key != built and _drawn(app))
            await pilot.pause(0.5)
            assert _watch_lines(app, ids["lead"]) == [f"watching: {name['a']} idle", "watched by: —"]
            assert _watch_lines(app, ids["a"]) == ["watching: —", f"watched by: {name['lead']} idle | {name['b']} idle"]
            await pilot.press("q")

    asyncio.run(run())


def test_a_worker_far_from_sight_is_drawn_again_when_it_comes_in_sight(project, monkeypatch):
    """The marks of a search being typed change every worker: those far from sight are drawn once they come in
    sight, so that a key does not wait for all of them."""
    cfg, state, _claude = project.load()
    made = [workers.create(cfg, state, "r1", f"k{n:02}", f"Task {n}", "person") for n in range(30)]
    monkeypatch.setattr(summaries, "write", lambda *a, **k: (None, "no AI in this test", summaries.RETRY))

    def marked(app, worker_id: str) -> bool:
        row = app.list.by_key[worker_id]
        return any(segment.style and segment.style.bgcolor and segment.style.bgcolor.name == "#e3c14d"
                   for strip in row.strips for segment in strip)

    async def run():
        app = board_app.BoardApp(cfg)
        async with app.run_test(size=(140, 20)) as pilot:
            await _until(pilot, lambda: _drawn(app))
            await pilot.pause(0.5)
            ids = app.list.ids()
            far = ids[-1]
            await pilot.press("slash", *"task")
            # ids[0] has the current match, in another colour
            assert marked(app, ids[1]) and app.list.by_key[far].stale and not marked(app, far)
            app.list.show(far)
            await _until(pilot, lambda: marked(app, far) and not app.list.by_key[far].stale)
            await pilot.press("escape", "q")

    asyncio.run(run())


def test_the_filter_line_shows_only_the_roles_and_statuses_chosen(project, monkeypatch):
    project.role("r2")
    cfg, state, _claude = project.load()
    made = _workers(cfg, state)
    other = workers.create(cfg, state, "r2", "other", "Other one", "person")
    monkeypatch.setattr(summaries, "write", lambda *a, **k: (None, "no AI in this test", summaries.RETRY))

    def line(app) -> str:
        return " ".join(" ".join(_text(w.content).split()) for w in app.query_one("#filter").children if w.display)

    async def run():
        app = board_app.BoardApp(cfg)
        async with app.run_test(size=(140, 60)) as pilot:
            await _until(pilot, lambda: _drawn(app))
            assert line(app) == "show roles: all ▾ statuses: all ▾ 8 of 8 workers"
            await pilot.press("r")
            box = app.query_one(board_app.Choices)
            assert app.query_one("#chooser").has_class("shown") and app.focused is box
            assert [str(box.get_option_at_index(n).prompt).split() for n in range(box.option_count)] == [
                ["r1", "7"], ["r2", "1"]]
            box.highlighted = 1
            await pilot.press("space")  # ticks r2
            await _until(pilot, lambda: app.list.ids() == [other["id"]])
            assert _groups(app) == ["▌ running · background · 1"]
            assert line(app) == "show roles: r2 ▾ statuses: all ▾ × clear 1 of 8 workers"
            await pilot.press("escape")
            assert not app.query_one("#chooser").has_class("shown") and app.focused.id == "filter-roles"
            await pilot.press("s")
            box.highlighted = board_app.STATUSES.index("waiting")
            await pilot.press("enter")  # Enter ticks too: no r2 worker waits
            await _until(pilot, lambda: not app.list.ids())
            assert app.list.rows[-1].note == "No workers match the filter. x clears it."
            assert line(app) == "show roles: r2 ▾ statuses: waiting ▾ × clear 0 of 8 workers"
            await pilot.press("x")
            await _until(pilot, lambda: len(app.list.ids()) == 7)  # the old finished one stays folded
            assert line(app) == "show roles: all ▾ statuses: all ▾ 8 of 8 workers"
            assert app.focused.id == "filter-statuses"  # back from its closed list of choices
            app.filter = board_app.Filter(statuses=frozenset({"finished"}))
            await app._draw_list()
            assert _groups(app) == ["▌ finished · 1", f"▸ {board.OLD} · 1   f: unfold"]
            entry = board.Link(made["busy"]["id"], workers.name(made["busy"]), "running")
            await app.jump(entry)
            assert app.focused.id == "filter-statuses"  # hidden by the filter: the list does not move
            await pilot.press("q")

    asyncio.run(run())


def test_the_search_works_as_in_vim(project, monkeypatch):
    from textual.widgets import Input

    from vahtovik import board_page

    cfg, state, _claude = project.load()
    made = {key: workers.create(cfg, state, "r1", key, f"{key.title()} task", "person")
            for key in ("alpha", "beta", "gamma")}
    state.add_watch(made["alpha"]["id"], made["beta"]["id"])
    monkeypatch.setattr(summaries, "write", lambda *a, **k: (None, "no AI", summaries.RETRY))

    def bar(app) -> str:
        if not app.query_one("#searchbar").has_class("shown"):
            return ""
        return " ".join(" ".join(_text(w.content).split()) if not isinstance(w, Input) else w.value
                        for w in app.query_one("#searchbar").children if w.display).strip()

    def at(app) -> str:
        return _at(app) or type(app.focused).__name__

    async def run():
        app = board_app.BoardApp(cfg)
        async with app.run_test(size=(140, 60)) as pilot:
            await _until(pilot, lambda: _drawn(app))
            order = app.list.ids()
            await pilot.press("slash", *"task")  # the matches are marked as it is typed; the highlight stays
            assert isinstance(app.focused, board_app.SearchInput) and app.current == (order[0], 1, 0)
            await pilot.press("enter")
            assert at(app) == order[0] and bar(app) == "/ task [1/3]"
            await pilot.press("n")
            assert at(app) == order[1] and bar(app) == "/ task [2/3]"
            await pilot.press("n", "n")
            assert at(app) == order[0] and bar(app) == "/ task search hit BOTTOM, continuing at TOP [1/3]"
            await pilot.press("N")
            assert at(app) == order[2] and bar(app) == "/ task search hit TOP, continuing at BOTTOM [3/3]"
            await pilot.press("escape")  # as :nohlsearch
            assert bar(app) == "" and app.current is None and at(app) == order[2]
            await pilot.press("n")  # from the highlighted worker, its own match first
            assert at(app) == order[2] and bar(app) == "/ task [3/3]"
            await pilot.press("slash", *"beta", "enter")  # the beta worker's own lines, and alpha's watch line
            landed = at(app)
            assert app.current[0] == landed and landed in (made["alpha"]["id"], made["beta"]["id"])
            found = app._all_matches(board_app.Search("beta"))
            assert [(m[3], m[1]) for m in found if m[3] == made["alpha"]["id"]] == [(made["alpha"]["id"], 3)]
            await pilot.press("slash", *"BETA", "enter")  # a capital letter: the case counts
            assert bar(app) == "/ BETA E486: Pattern not found: BETA"
            await pilot.press("slash", "enter")  # an empty pattern: the last search again
            assert bar(app) == "/ BETA E486: Pattern not found: BETA"
            await pilot.press("slash", "up", "up")
            assert app.query_one("#search-input", Input).value == "beta"
            await pilot.press("escape")  # gives the typing up: the highlight goes back
            assert at(app) == landed and bar(app) == "/ BETA"
            await pilot.press("escape", "question_mark", *"task", "enter")  # up the list
            place = order.index(landed)
            assert (at(app), bar(app)) == ((order[place - 1], f"? task [{place}/3]") if place else
                                           (order[2], "? task search hit TOP, continuing at BOTTOM [3/3]"))
            app.open_worker(order[0])
            await _until(pilot, lambda: isinstance(app.screen, board_page.WorkerScreen)
                         and isinstance(app.focused, Input) and app.focused.id == "tell")
            await pilot.press("slash", "n")  # on a worker's page, typed into the Tell bar
            assert app.screen.query_one("#tell", Input).value == "/n"
            await pilot.press("escape", "q")

    asyncio.run(run())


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
            await _until(pilot, lambda: _drawn(app))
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
            await _until(pilot, lambda: _drawn(app))
            assert isinstance(app.focused, board_app.LimitsLine)  # the top line has the highlight first
            await pilot.press("enter")
            assert app.query_one("#accounts").has_class("shown")
            order = app.list.ids()
            await pilot.press("down")  # the filter line first
            assert isinstance(app.focused, board_app.FilterPart) and app.focused.kind == "roles"
            await pilot.press("right")
            assert app.focused.kind == "statuses"
            await pilot.press("down")
            assert _at(app) == order[0]
            await pilot.press("down", "down", "up")
            assert _at(app) == order[1]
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
            await _until(pilot, lambda: _at(app) == order[1])
            await _click(pilot, app, made["later"]["id"], "lines")  # a click on a worker opens its page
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
            await _until(pilot, lambda: _drawn(app))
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
            await _until(pilot, lambda: _drawn(app))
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
            await _until(pilot, lambda: _drawn(app))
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
