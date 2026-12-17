"""Worker sessions run as interactive Claude Code in tmux windows, so a person can watch and join them.

Each window runs `vahtovik window <spec file>`, which holds the worker's lock while `claude` runs in it.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import journal, workers
from .claude_session import Claude, SessionSpec
from .config import Config
from .state import State
from .tmux import Tmux
from .util import LockBusy, file_lock

log = logging.getLogger(__name__)

BUSY_EXIT = 75
TERMINAL_VARS = ("TERM", "COLORTERM", "TMUX", "TMUX_PANE")  # from the window, not from whoever started it
STARTING_LOCK = ".windows.lock"
_starting = threading.local()


@contextmanager
def starting(cfg: Config) -> Iterator[None]:
    """Decide on and open worker windows alone: the run and the monitoring queue (queue.py) both start turns, and
    without this both could start one for the same worker. A code path that holds it may take it again."""
    if getattr(_starting, "depth", 0):
        _starting.depth += 1
        try:
            yield
        finally:
            _starting.depth -= 1
        return
    with file_lock(cfg.data_dir / STARTING_LOCK, wait=True):
        _starting.depth = 1
        try:
            yield
        finally:
            _starting.depth = 0


def launch(cfg: Config, state: State, tmux: Tmux, claude: Claude, spec: SessionSpec, purpose: str,
           turn_id: str | None = None) -> str:
    """Start the worker's session in a new window. Returns the window id."""
    row = state.worker(spec.worker)
    folder = cfg.data_dir / "tmp"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"window-{uuid.uuid4().hex}.json"
    data = {"worker": row["id"], "who": journal.who_from_env(spec.env), "cwd": str(spec.workdir),
            "args": claude.interactive_args(spec), "env": claude.env(spec)}
    # The environment holds the worker's credentials: only this user may read the file, and the window deletes it.
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as handle:
        json.dump(data, handle)
    state.window_started(row["id"], purpose, turn_id, spec.account, spec.settings.model)
    title = f"{row['role']}/{row['key']}"
    return tmux.new_window(row["id"], title, [sys.executable, "-m", "vahtovik", "window", str(path)], spec.workdir)


def read_spec(path: Path) -> dict:
    data = json.loads(path.read_text())
    path.unlink()
    return data


def run_window(cfg: Config, state: State, tmux: Tmux, data: dict) -> int:
    """The program of a session window: hold the worker's lock while claude runs, then record how it ended."""
    env = {**data["env"], **{k: os.environ[k] for k in TERMINAL_VARS if k in os.environ}}
    # Ctrl-C belongs to claude. A handler, unlike SIG_IGN, is not passed on to claude.
    signal.signal(signal.SIGINT, lambda *_: None)
    try:
        with workers.lock(Path(data["cwd"])):
            code = subprocess.run(data["args"], cwd=data["cwd"], env=env).returncode
            screen = tmux.capture(os.environ["TMUX_PANE"]) if os.environ.get("TMUX_PANE") else ""
    except LockBusy:
        code, screen = BUSY_EXIT, "another process is using the worker"
    state.window_ended(data["worker"], code, screen)
    return code


def exit_error(state: State, worker_id: str) -> str:
    """Why a session window closed before the agent reported its status."""
    record = state.window_record(worker_id)
    if not record or record["exit_code"] is None:
        return "the session window closed before the agent ran `vahtovik turn`"
    lines = [line.strip() for line in (record["exit_screen"] or "").splitlines() if line.strip()]
    if record["exit_code"] == BUSY_EXIT:
        return "another process was using the worker"
    if record["exit_code"] == 0:
        return "claude exited before the agent ran `vahtovik turn`"
    return f"claude exited with code {record['exit_code']}" + (f": {' / '.join(lines[-3:])}" if lines else "")


def age(state: State, worker_id: str) -> timedelta:
    record = state.window_record(worker_id)
    if not record or not record["started_at"]:
        return timedelta.max
    return datetime.now(timezone.utc) - datetime.fromisoformat(record["started_at"])
