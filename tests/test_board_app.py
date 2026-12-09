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
            assert "opus · xhigh" in later and "Later one" in later and "Doing now: check the release" in later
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
            assert "Busy one" in block and "Doing now: Building." in block  # the title and the last step, until then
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
