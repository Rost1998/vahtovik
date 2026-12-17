"""The monitoring queue: the sources that are due wait in it, and a process of its own monitors them, so that a run
never waits for monitoring.

- A run puts the due sources into the queue (`add`), and starts the queue's process when none works (`start`). The
  process runs `vahtovik queue` in a tmux window of its own, `monitoring`: the tmux server lives outside the run's
  systemd service, so the process goes on after the run ends.
- The process (`work`) monitors up to `claude.parallel_monitoring` sources at once, each in a thread of its own.
  As soon as a source brought new artifacts, it starts the turns of the workers of the poller's roles. It takes the
  sources that later runs add, and ends when the queue holds nothing that it can start.
- Its lock keeps it to one process. A source stays in the queue until its monitoring ends, so a run never adds it
  twice, and the sources of a process that was stopped wait for the next one.
"""

from __future__ import annotations

import logging
import os
import sys
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import accounts
from . import config as config_mod
from .claude_session import Claude
from .config import Config, ConfigError, Poller, Source
from .stages import monitor, worker_turn
from .state import State
from .tmux import Tmux, TmuxError
from .util import LockBusy, duration, file_lock, plural

log = logging.getLogger(__name__)

DETACH = True  # tests turn this off: the run then works through the queue itself, as with --dry-run
LOCK = ".queue.lock"
WINDOW = "monitoring"
POLL = 2.0  # seconds between looks at the queue while sources are monitored


@dataclass
class Job:
    poller: Poller
    source: Source
    keep_schedule: bool  # monitored by `vahtovik run --stage monitor`: its schedule stays as it was

    @property
    def name(self) -> str:
        return f"{self.poller.name}/{self.source.id}"


def lock_path(cfg: Config) -> Path:
    return cfg.data_dir / LOCK


def alive(cfg: Config) -> bool:
    """Whether a process works through the queue now."""
    try:
        with file_lock(lock_path(cfg)):
            return False
    except LockBusy:
        return True


def new_id() -> str:
    """The id of a queue process, as wide as a run's id in the journal (journal.WHO_WIDTH)."""
    return datetime.now().strftime("queue-%y%m%d-%H%M%S")


def add(state: State, sources: dict[str, list[Source]], keep_schedule: bool = False) -> list[str]:
    """Put the sources, by poller name, into the queue. Returns the ones that were not in it yet, as poller/source."""
    return [f"{poller}/{source.id}" for poller, found in sources.items() for source in found
            if state.queue_add(poller, source.id, keep_schedule)]


def in_queue(state: State) -> set[tuple[str, str]]:
    """The sources in the queue now, as (poller, source id). Take it before reading the sources' schedules: the
    process records a source's monitoring before the source leaves the queue."""
    return {(row["poller"], row["source_id"]) for row in state.queued()}


def fresh(sources: dict[str, list[Source]], queued: set[tuple[str, str]]) -> dict[str, list[Source]]:
    """The sources, by poller name, that are not among the `queued` ones."""
    found = {poller: [s for s in items if (poller, s.id) not in queued] for poller, items in sources.items()}
    return {poller: items for poller, items in found.items() if items}


def waiting(cfg: Config, state: State, started_too: bool = False) -> list[Job]:
    """The sources in the queue that a process can start now: not started yet, still in the configuration, and
    with a Claude account that can take their session. `started_too`: also those that a process started, for a
    look while no process works, when they are left over from one that was stopped."""
    jobs = []
    for row in state.queued():
        poller = cfg.pollers.get(row["poller"])
        source = next((s for s in poller.sources if s.id == row["source_id"]), None) if poller else None
        if row["started_at"] and not started_too:
            continue
        if source is None:
            state.queue_done(row["poller"], row["source_id"])
            log.info("%s/%s: Dropped from the monitoring queue: it is not in the configuration any more",
                     row["poller"], row["source_id"])
            continue
        if not accounts.waits(cfg, state, model=cfg.stage("monitor", poller).model):
            jobs.append(Job(poller, source, bool(row["keep_schedule"])))
    return jobs


def describe(cfg: Config, state: State) -> str | None:
    """What the queue holds, for the journal's "Nothing due" line and `vahtovik status`: "monitors p1/src-a (2m10s)
    and has 1 source waiting: p1/src-b". None when it is empty."""
    rows = state.queued()
    if not rows:
        return None
    working, now = alive(cfg), datetime.now(timezone.utc)
    running = [r for r in rows if r["started_at"] and working]
    waits = [r for r in rows if r not in running]
    parts = [f"monitors {', '.join(f'{_name(r)} ({_since(r, now)})' for r in running)}"] if running else []
    parts += [f"has {plural(len(waits), 'source')} waiting: {', '.join(map(_name, waits))}"] if waits else []
    return " and ".join(parts) + ("" if working else ", and no process works on it now")


def _name(row) -> str:
    return f"{row['poller']}/{row['source_id']}"


def _since(row, now: datetime) -> str:
    return duration((now - datetime.fromisoformat(row["started_at"])).total_seconds())


def start(cfg: Config, tmux: Tmux) -> str | None:
    """Start the queue's process in its tmux window, unless one works already. Returns its id, or None."""
    if alive(cfg):
        return None
    queue_id = new_id()
    command = [sys.executable, "-m", "vahtovik", "queue", queue_id]
    try:  # the PATH of the run, so that the process finds `claude` and the skills' programs
        window = tmux.new_window(None, WINDOW, command, cfg.root, {"PATH": os.environ.get("PATH", "")})
    except TmuxError as exc:
        log.error("Failed starting the monitoring queue: %s; the next run tries again", exc)
        return None
    log.info("Started the monitoring queue %s in tmux window %s", queue_id, window)
    return queue_id


def detached() -> bool:
    """Whether a run starts the queue's own process, or works through the queue itself: in tests, with --dry-run,
    and without tmux."""
    return DETACH and os.environ.get("VAHTOVIK_DRY_RUN") != "1" and Tmux.installed()


def work(cfg: Config, state: State, claude: Claude, tmux: Tmux, run_id: str, turns: bool = True,
         own: bool = False) -> tuple[int, int]:
    """Monitor the sources of the queue until it holds nothing to start. `turns`: start the turns of the workers
    that got new artifacts. `own`: this is the queue's own process, which writes its first and last line. Returns
    how many new artifacts it saved and how many turns it started; (0, 0) at once if another process works through
    the queue."""
    try:
        with file_lock(lock_path(cfg)):
            state.queue_restart()  # what a stopped process was monitoring waits again
            return _work(cfg, state, claude, tmux, run_id, turns, own)
    except LockBusy:
        log.info("Skipped monitoring here: the monitoring queue works in another process, and takes the sources")
        return 0, 0


def _work(cfg: Config, state: State, claude: Claude, tmux: Tmux, run_id: str, turns: bool,
          own: bool) -> tuple[int, int]:
    raw_dir, started_at = cfg.runs_dir(run_id), time.monotonic()
    new = started = 0
    running: dict[Future, Job] = {}
    if own:
        log.info("Started the monitoring queue: %s", plural(len(state.queued()), "source"))
    with ThreadPoolExecutor(max_workers=cfg.claude.parallel_monitoring) as pool:
        while True:
            if len(running) < cfg.claude.parallel_monitoring and _unstarted(state):
                cfg = _reload(cfg)  # a run may have added a source that this process's configuration lacks
                for job in waiting(cfg, state)[:cfg.claude.parallel_monitoring - len(running)]:
                    state.queue_started(job.poller.name, job.source.id)
                    running[pool.submit(_monitor, cfg, job, run_id, raw_dir)] = job
            if not running:
                break
            done, _ = wait(running, timeout=POLL, return_when=FIRST_COMPLETED)
            for future in done:
                job = running.pop(future)
                found = _result(state, job, future)
                state.queue_done(job.poller.name, job.source.id)
                new += found
                if found and turns:
                    started += len(worker_turn.run(cfg, state, claude, tmux, run_id, job.poller.roles))
    if own:
        log.info("Finished the monitoring queue in %s: %s, %s started, $%.2f", duration(time.monotonic() - started_at),
                 plural(new, "new artifact"), plural(started, "worker turn"), state.run_cost(run_id))
    return new, started


def _unstarted(state: State) -> bool:
    return any(not row["started_at"] for row in state.queued())


def _reload(cfg: Config) -> Config:
    try:
        return config_mod.load(cfg.root)
    except ConfigError as exc:
        log.error("Failed reading the configuration again, so the monitoring queue goes on with the one it has: %s",
                  exc)
        return cfg


def _monitor(cfg: Config, job: Job, run_id: str, raw_dir: Path) -> int:
    """One source, in a thread of its own, with its own connection to the database."""
    state = State(cfg.db_path)
    try:
        found = monitor.run(cfg, state, Claude(cfg), job.poller, run_id, raw_dir, [job.source])
        if not job.keep_schedule:
            state.set_source_run(job.poller.name, job.source.id)
        return found
    finally:
        state.close()


def _result(state: State, job: Job, future: Future) -> int:
    """How many new artifacts the source brought. A failure that monitor.run did not catch counts as the source's
    monitoring, so that it does not start again before its next time."""
    try:
        return future.result()
    except Exception as exc:  # noqa: BLE001 - one source must not stop the others
        error = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
        log.error("%s: Failed monitoring: %s", job.name, error)
        state.source_failed(job.poller.name, job.source.id, error)
        if not job.keep_schedule:
            state.set_source_run(job.poller.name, job.source.id)
        return 0
