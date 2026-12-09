"""Short texts about workers that a cheap AI session writes in the background, for the web page (gui.py) and the
terminal list (board.py): the short summary of a long Summary, a worker's description, what it is doing now.

Each kind keeps its newest text of each worker in data/gui/<kind>/<worker id>.json, with the key of the input it
was written of, so starting the page or the list again writes none again. Asking never waits: it gives the text
there is, and starts a session in a pool of threads when the input changed. The sessions run with the stage
`digest`'s settings, on a Claude account like vahtovik's other sessions, and record their account and cost."""

from __future__ import annotations

import heapq
import itertools
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta

from . import account_moves, accounts
from .claude_session import Claude, SessionSpec
from .config import Config
from .state import State
from .util import duration, write_atomic

log = logging.getLogger(__name__)

RETRY = timedelta(minutes=10)  # after a session that failed
WAIT = timedelta(minutes=2)  # after no Claude account could take it
SHOWN = 600  # a longer answer is cut

Written = tuple[str | None, str | None, timedelta]  # (the text, None, _) or (None, why not, when to try again)


@dataclass
class Summary:
    """A text that an AI session wrote about a worker."""
    of: str  # the key of the input it was written of
    text: str
    at: float  # time.time() when it was written


class Pool:
    """Threads that run jobs, the lowest priority first, at most `size` at once. They start with the first jobs."""

    def __init__(self, size: int, name: str):
        self.size, self.name = size, name
        self.jobs: list[tuple[float, int, Callable[[], None]]] = []
        self.order = itertools.count()  # jobs of the same priority in the order they came
        self.threads: list[threading.Thread] = []
        self.ready = threading.Condition()
        self.closed = False

    def submit(self, job: Callable[[], None], priority: float = 0.0) -> None:
        with self.ready:
            if self.closed:
                return
            heapq.heappush(self.jobs, (priority, next(self.order), job))
            if len(self.threads) < self.size:
                thread = threading.Thread(target=self._work, name=f"{self.name}-{len(self.threads)}", daemon=True)
                self.threads.append(thread)
                thread.start()
            self.ready.notify()

    def _work(self) -> None:
        while True:
            with self.ready:
                while not self.jobs and not self.closed:
                    self.ready.wait()
                if not self.jobs:
                    return
                _priority, _number, job = heapq.heappop(self.jobs)
            job()

    def shutdown(self, wait: bool = True, cancel_futures: bool = False) -> None:
        """Take no more jobs; `cancel_futures` drops the ones that wait, and `wait` waits for the others."""
        with self.ready:
            self.closed = True
            if cancel_futures:
                self.jobs.clear()
            self.ready.notify_all()
            threads = list(self.threads)
        for thread in threads if wait else []:
            thread.join()


class Summaries:
    """The texts of one kind, one per worker, kept in data/gui/<kind>/<worker id>.json."""

    def __init__(self, cfg: Config, kind: str, pool: Pool):
        self.cfg, self.kind, self.pool = cfg, kind, pool
        self.folder = cfg.data_dir / "gui" / kind
        self.last: dict[str, Summary | None] = {}  # worker id -> its newest text; loaded from its file at first use
        self.running: set[str] = set()  # waiting for their turn in the pool, or being written
        self.started: set[str] = set()  # being written now
        self.queued_at: dict[str, float] = {}  # worker id -> time.monotonic() when its text was queued
        self.failed: dict[str, tuple[float, str]] = {}  # worker id -> (time.monotonic() to try again after, why)
        self.lock = threading.Lock()
        self.closed = False

    def get(self, worker: str) -> Summary | None:
        with self.lock:
            return self._summary(worker)

    def ask(self, worker: str, of: str, write: Callable[[], Written], again: timedelta = timedelta(0),
            priority: float = 0.0) -> bool:
        """Start writing the worker's text of the input `of` (its key) in the background, unless it has one of it,
        one is on its way, the last one failed and its time to try again has not come, or the last one was written
        less than `again` ago. Returns whether it started."""
        with self.lock:
            summary = self._summary(worker)
            failure = self.failed.get(worker)
            start = (not self.closed and worker not in self.running
                     and not (summary is not None and summary.of == of)
                     and not (failure and time.monotonic() < failure[0])
                     and not (summary and time.time() - summary.at < again.total_seconds()))
            if start:
                self.running.add(worker)
                self.queued_at[worker] = time.monotonic()
                self.failed.pop(worker, None)
        if start:
            self.pool.submit(lambda: self._run(worker, of, write), priority)
        return start

    def progress(self, worker: str) -> tuple[str, str | None]:
        """Where the worker's next text stands: "running" (being written), "queued", "failed" with why, or ""."""
        with self.lock:
            if worker in self.started:
                return "running", None
            if worker in self.running:
                return "queued", None
            failure = self.failed.get(worker)
            return ("failed", failure[1]) if failure else ("", None)

    def oldest_wait(self) -> float | None:
        """How many seconds the text that has waited longest in the queue has waited; None when none waits."""
        with self.lock:
            if self.closed or not self.queued_at:
                return None
            return time.monotonic() - min(self.queued_at.values())

    def _summary(self, worker: str) -> Summary | None:
        if worker not in self.last:
            try:
                data = json.loads((self.folder / f"{worker}.json").read_text())
                self.last[worker] = Summary(str(data["of"]), str(data["text"]), float(data["at"]))
            except (OSError, ValueError, KeyError, TypeError):
                self.last[worker] = None
        return self.last[worker]

    def _run(self, worker: str, of: str, write: Callable[[], Written]) -> None:
        with self.lock:
            self.started.add(worker)
            self.queued_at.pop(worker, None)
        try:
            text, error, retry = write()
        except Exception as exc:  # noqa: BLE001 - it shows, and is tried again later
            text, error, retry = None, f"{type(exc).__name__}: {exc}", RETRY
        summary = Summary(of, text, time.time()) if text else None
        if summary is not None:
            try:
                self.folder.mkdir(parents=True, exist_ok=True)
                write_atomic(self.folder / f"{worker}.json", json.dumps(summary.__dict__))
            except OSError as exc:
                log.warning("Could not keep the %s of worker %s: %s", self.kind, worker, exc)
        with self.lock:
            self.running.discard(worker)
            self.started.discard(worker)
            if summary is not None:
                self.last[worker] = summary
            else:
                self.failed[worker] = (time.monotonic() + retry.total_seconds(), error or "no answer")

    def close(self) -> None:
        """Start no more sessions, and drop the ones that wait for their turn, which would still run, and cost,
        after Ctrl-C. The ones that run end by themselves: Ctrl-C reaches their `claude` too."""
        with self.lock:
            self.closed = True
        self.pool.shutdown(wait=False, cancel_futures=True)

    def wait(self) -> None:
        """Until no text of this kind is on its way (for tests)."""
        while True:
            with self.lock:
                if not self.running:
                    return
            time.sleep(0.02)


def write(cfg: Config, facts: dict, system: str, prompt: str, what: str, lines: bool = False,
          shown: int = SHOWN) -> Written:
    """Ask an AI session, with the stage `digest`'s settings, for a short text about a worker. `facts` has the
    worker's id, label, name and role; `what` names the text in the journal, such as "the web page's short
    summary". The answer becomes one line, unless `lines` (for Markdown), and is cut at `shown` characters. It runs
    on a Claude account like vahtovik's other sessions, without the reserve, and its cost counts in
    `vahtovik status`."""
    state = State(cfg.db_path)
    try:
        settings = cfg.stage("digest")
        waits = accounts.waits(cfg, state, False, settings.model)
        if waits:
            return None, f"waits for a Claude account: {waits}", WAIT
        account = accounts.pick(cfg, state, False, settings.model) if cfg.claude.auth == "subscription" else None
        workdir = cfg.data_dir / "gui"
        workdir.mkdir(parents=True, exist_ok=True)
        spec = SessionSpec(stage="digest", workdir=workdir, settings=settings, system_prompt=system,
                           mode="throwaway", scope=f"{facts['role']}/{facts['name']}", account=account, plain=True,
                           env={"DISABLE_PROMPT_CACHING": "1"},  # it is asked once: a cache write costs more
                           prompt=prompt)
        result = account_moves.run_session(cfg, state, Claude(cfg), spec, cfg.runs_dir("gui"))
        state.log_session(None, "digest", facts["role"], facts["name"], result)
    finally:
        state.close()
    raw = result.text or ""
    text = "\n".join(line.rstrip() for line in raw.strip().splitlines()) if lines else " ".join(raw.split()).strip('"')
    if not result.ok or not text:
        log.warning("%s: Could not write %s: %s", facts["label"], what, result.error or "no answer")
        return None, result.error or "no answer", RETRY
    log.info("%s: Wrote %s in %s, $%.4f", facts["label"], what, duration(result.duration_s), result.cost_usd)
    return text[:shown], None, RETRY
