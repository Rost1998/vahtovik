"""The terminal list on a busy real installation: what it shows, and how fast it answers.

The list runs in Textual's test driver, but draws every frame in full, as in a terminal: only the writing of the
frame is dropped. A probe in the interface's own thread measures each time that thread is blocked, and when each
frame goes out: a key is answered when the first frame that shows what it did goes out. Meanwhile the timer starts
`vahtovik run` every 20 seconds, the list reads every 2 seconds, its short AI texts come, and three slow workers
keep running."""

import asyncio
import statistics
import sys
import threading
import time
from collections import Counter

import pytest
from installation import IDLE, busy, keep_slow_running
from test_board_app import _drawn
from textual import events

from vahtovik import board_app, board_page

KEY_TYPICAL = 0.050  # seconds: 95 of 100 keys are answered within this
KEY_MOST = 0.100  # and every key within this
BLOCKED_MOST = 0.100  # the interface's own thread is never blocked longer, but while a worker page opens
PAGE_SHELL = 0.100  # Enter on a worker: its page, saying "reading...", shows within this
PAGE_CONTENT = 3.0  # and its data and its screen within this
TYPING = 0.08  # seconds between two keys, as a person presses them
SIZE = (160, 50)


@pytest.fixture(scope="module")
def installation(request):
    made = busy()
    yield made
    broken = made.failed_runs()
    made.close(passed=request.session.testsfailed == 0 and not broken)
    assert not broken, f"a vahtovik run failed:\n{broken[0]}"


class Measured(board_app.BoardApp):
    """The list, drawing every frame in full as in a terminal; Textual's test driver drops what it writes."""

    @property
    def is_headless(self) -> bool:
        return False


class Sampler(threading.Thread):
    """Notes every 2 ms where the interface's own thread is, so that a report can say what blocked it."""

    def __init__(self):
        super().__init__(name="sampler", daemon=True)
        self.target = threading.get_ident()
        self.samples: list[tuple[float, tuple[str, ...]]] = []
        self.stopped = threading.Event()

    def run(self) -> None:
        while not self.stopped.is_set():
            frame = sys._current_frames().get(self.target)
            if frame is not None:
                self.samples.append((time.monotonic(), _stack(frame)))
            time.sleep(0.002)


def _stack(frame) -> tuple[str, ...]:
    """The calls of vahtovik, Textual and Rich in a frame's stack, the innermost last."""
    calls = []
    while frame is not None:
        name = frame.f_code.co_filename
        for package in ("/src/vahtovik/", "/site-packages/textual/", "/site-packages/rich/"):
            if package in name:
                where = package.rstrip("/").rsplit("/", 1)[1] + "/" + name.rsplit(package, 1)[1]
                calls.append(f"{where}:{frame.f_lineno}:{frame.f_code.co_name}")
                break
        frame = frame.f_back
    return tuple(reversed(calls))


class Probe:
    """In the interface's own thread: each time the thread was blocked, and the answers to keys."""

    def __init__(self, app: board_app.BoardApp):
        self.app = app
        self.sampler = Sampler()
        self.blocked: list[tuple[float, float]] = []  # (when it began, seconds)
        self.answers: list[tuple[str, float]] = []  # (key, seconds)
        self.expect = None  # a key's effect, until a frame that shows it goes out
        self.answered: float | None = None
        self.task: asyncio.Task | None = None
        write = app._driver.write

        def timed(data: str) -> None:
            if self.expect is not None and self.expect():
                self.answered, self.expect = time.monotonic(), None
            write(data)
        app._driver.write = timed

    def start(self) -> None:
        self.task = asyncio.get_running_loop().create_task(self._beat())
        self.sampler.start()

    async def _beat(self) -> None:
        while True:
            before = time.monotonic()
            await asyncio.sleep(0.005)
            late = time.monotonic() - before - 0.005
            if late > 0.02:
                self.blocked.append((before, late))

    async def press(self, key: str, done, char: str | None = None, limit: float = 5.0) -> float:
        """Press a key; the seconds until the first frame went out that shows done() true."""
        await asyncio.sleep(TYPING)
        self.answered, self.expect = None, done
        started = time.monotonic()
        event = events.Key(key, char if char is not None else (key if len(key) == 1 else None))
        event.set_sender(self.app)
        self.app._driver.send_message(event)
        while self.answered is None:
            if time.monotonic() - started > limit:
                self.expect = None
                raise AssertionError(f"no frame showed what {key!r} did within {limit} seconds")
            await asyncio.sleep(0.001)
        took = self.answered - started
        self.answers.append((key, took))
        return took

    def report(self, title: str, skip: list[tuple[float, float]] = ()) -> tuple[list[float], list[tuple[float, float]]]:
        """Print what was measured; return the answers' seconds and the blocks outside the spans in `skip`."""
        times = sorted(took for _, took in self.answers)
        blocked = [(at, late) for at, late in self.blocked if not any(start <= at <= end for start, end in skip)]
        if times:
            _say(f"\n{title}: {len(times)} keys, median {statistics.median(times) * 1000:.0f} ms, "
                  f"95% within {_p95(times) * 1000:.0f} ms, slowest {times[-1] * 1000:.0f} ms")
            slowest = sorted(self.answers, key=lambda answer: -answer[1])[:5]
            _say("  slowest keys: " + ", ".join(f"{key} {took * 1000:.0f} ms" for key, took in slowest))
        longest = sorted((late for _, late in blocked), reverse=True)[:5]
        _say(f"  the interface's thread blocked {len(blocked)} times over 20 ms; longest: "
              + (", ".join(f"{late * 1000:.0f} ms" for late in longest) or "none"))
        self.sampler.stopped.set()
        where = Counter()
        for at, late in blocked:
            if late > 0.04:
                where.update(stack[-8:] and " <- ".join(reversed(stack[-8:]))
                             for when, stack in self.sampler.samples if at <= when <= at + late + 0.005)
        for stack, count in where.most_common(6):
            _say(f"  blocked in ({count * 2} ms): {stack}")
        return times, blocked


def _say(text: str) -> None:
    """Print past Textual, which takes what is printed while the list runs."""
    print(text, file=sys.__stdout__, flush=True)


def _p95(times: list[float]) -> float:
    return times[min(len(times) - 1, int(len(times) * 0.95))]


def _check_speed(times: list[float], blocked: list[tuple[float, float]]) -> None:
    assert _p95(times) <= KEY_TYPICAL, f"95% of keys within {_p95(times) * 1000:.0f} ms, over {KEY_TYPICAL * 1000:.0f}"
    assert times[-1] <= KEY_MOST, f"the slowest key took {times[-1] * 1000:.0f} ms, over {KEY_MOST * 1000:.0f}"
    longest = max((late for _, late in blocked), default=0)
    assert longest <= BLOCKED_MOST, f"the interface's thread was blocked {longest * 1000:.0f} ms"


async def _ready(pilot, app, seconds: float = 30) -> None:
    for _ in range(int(seconds / 0.1)):
        if _drawn(app):
            return
        await pilot.pause(0.1)
    raise AssertionError("the list was not drawn")


def _blank_entries(app) -> list[str]:
    """The watch entries in sight that do not show their worker's name."""
    shown, blank = app.list, []
    for worker_id in shown.ids():
        links = shown._links(worker_id)
        for kind, text in shown.drawn(worker_id):
            if isinstance(kind, tuple) and kind[0] == "entry" and links[kind[1]].name not in text:
                blank.append(f"{shown.by_key[worker_id].worker.name} -> {links[kind[1]].name}")
    return blank


def _place(app) -> tuple:
    """Where the highlight is: the widget, and in the list, the worker and the entry."""
    return app.focused, app.list.cursor, app.list.entry


def test_watch_lines_show_every_entry(installation):
    """Each new watch makes the list be built again, as when the person saw blank watch lines."""
    async def run():
        app = Measured(installation.config())
        async with app.run_test(size=SIZE) as pilot:
            await _ready(pilot, app)
            assert not _blank_entries(app)
            for number in range(4):
                built = app.layout_key
                installation.cli("worker", "watch", "--watcher", f"reader/{IDLE[30 + number]}",
                                 f"reader/{IDLE[31 + number]}")
                for _ in range(100):
                    if app.layout_key != built and _drawn(app):
                        break
                    await pilot.pause(0.1)
                else:
                    raise AssertionError("the list was not built again after a new watch")
                await pilot.pause(1.0)
                assert not _blank_entries(app), f"after watch {number + 1}"
            await pilot.press("q")

    asyncio.run(run())


def test_keys_and_highlight_do_not_lag(installation):
    keep_slow_running(installation)

    async def run():
        app = Measured(installation.config())
        async with app.run_test(size=SIZE) as pilot:
            probe = Probe(app)
            await _ready(pilot, app)
            probe.start()
            for _ in range(3):  # long enough for several reads, AI texts and runs
                await _through_the_list(app, probe)
                await _through_watch_lines(app, probe)
                await _filters(app, probe)
                await _search(app, probe)
            times, blocked = probe.report("keys on the list")
            await pilot.press("q")
        _check_speed(times, blocked)

    asyncio.run(run())


async def _through_the_list(app, probe: Probe) -> None:
    """From the top line, down through every worker, then up again."""
    app.query_one("#limits").focus()
    for _ in range(len(app.list.ids()) + 1):
        before = _place(app)
        await probe.press("down", lambda before=before: _place(app) != before)
    for _ in range(len(app.list.ids())):
        before = _place(app)
        await probe.press("up", lambda before=before: _place(app) != before)


async def _through_watch_lines(app, probe: Probe) -> None:
    """Into the lead's watch lines, which scroll, down through them, and back."""
    shown = app.list
    lead = next(worker_id for worker_id in shown.ids() if shown.by_key[worker_id].worker.role == "lead")
    shown.select(lead)
    shown.focus()
    await asyncio.sleep(0.2)
    await probe.press("right", lambda: shown.entry == 0)
    for _ in range(12):
        before = _place(app)
        await probe.press("down", lambda before=before: _place(app) != before)
    await probe.press("left", lambda: shown.entry is None and shown.cursor == lead)


async def _filters(app, probe: Probe) -> None:
    for key, kind in (("r", "roles"), ("s", "statuses")):
        app.query_one("#limits").focus()
        await probe.press(key, lambda kind=kind: app.choosing == kind)
        await probe.press("down", lambda: app.query_one("#choices").highlighted == 1)
        await probe.press("escape", lambda: app.choosing is None)


async def _search(app, probe: Probe) -> None:
    app.query_one("#limits").focus()
    await probe.press("slash", lambda: isinstance(app.focused, board_app.SearchInput), char="/")
    typed = ""
    for char in "reader":
        typed += char
        await probe.press(char, lambda text=typed: app.typing is not None and app.typing.text == text)
    await probe.press("enter", lambda: app.typing is None and app.current is not None, char="\r")
    for key in ("n", "n", "n", "n", "N", "N"):
        before = app.current
        await probe.press(key, lambda before=before: app.current != before)
    await probe.press("escape", lambda: not app.marked)


def test_worker_page_shows_reading_then_comes(installation):
    keep_slow_running(installation)
    workers = installation.workers()
    chosen = {"a running worker": workers["slow/s1"]["id"], "the lead": workers["lead/lead"]["id"],
              "a finished reader": workers["reader/r01"]["id"]}

    async def run():
        app = Measured(installation.config())
        opening: list[tuple[float, float]] = []
        async with app.run_test(size=SIZE) as pilot:
            probe = Probe(app)
            await _ready(pilot, app)
            probe.start()
            for what, worker_id in chosen.items():
                app.list.select(worker_id)
                app.list.focus()
                await pilot.pause(0.3)
                started = time.monotonic()
                shell = await probe.press("enter", lambda: _page(app) is not None, char="\r")
                page = _page(app)
                for _ in range(int(PAGE_CONTENT * 2 / 0.01)):
                    if page.page is not None and page.view is not None:
                        break
                    await asyncio.sleep(0.01)
                came = time.monotonic() - started
                opening.append((started, time.monotonic() + 0.5))
                _say(f"\n{what}: its page showed in {shell * 1000:.0f} ms, its data and screen in {came:.2f} s")
                assert shell <= PAGE_SHELL, f"{what}: its page took {shell * 1000:.0f} ms to show"
                assert came <= PAGE_CONTENT, f"{what}: its data and screen took {came:.2f} s"
                await asyncio.sleep(1.0)
                typed = ""
                for char in "hello":  # into the Tell bar; it is never sent
                    typed += char
                    await probe.press(char, lambda text=typed: page.query_one("#tell").value == text)
                await probe.press("escape", lambda: app.screen is app.screen_stack[0])
            times, blocked = probe.report("keys on worker pages", skip=opening)
            await pilot.press("q")
        _check_speed(sorted(took for key, took in probe.answers if key != "enter"), blocked)

    asyncio.run(run())


def _page(app) -> board_page.WorkerScreen | None:
    return app.screen if isinstance(app.screen, board_page.WorkerScreen) else None

