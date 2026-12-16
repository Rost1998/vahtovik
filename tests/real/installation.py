"""A real vahtovik installation for the tests in tests/real: real Claude Code sessions on a Claude account, all on
Haiku with low effort, in a tmux server of its own that systemd-run starts, and `vahtovik run` started as a
separate process every TIMER seconds, as the timer starts it in production.

It lives in data/real/<time>/, inside the project, which the account's Claude Code trusts. It takes the accounts of
the installation in $VAHTOVIK_REAL_ACCOUNTS (by default data/e2e, which `vahtovik account add` set up): it links
their folders and token files, so that nothing secret is copied. When the tests pass, the folder and the
conversations of its sessions are deleted; when one fails, both are kept, and the folder's path is printed."""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import yaml
from conftest import SESSION_VARS, copy_knowledge

from vahtovik import accounts
from vahtovik import config as config_mod
from vahtovik.state import State

REPO = Path(__file__).resolve().parents[2]
BUSY = Path(__file__).with_name("busy")
ACCOUNTS = Path(os.environ.get("VAHTOVIK_REAL_ACCOUNTS") or REPO / "data" / "e2e")
TIMER = 20.0  # seconds between the end of a run and the start of the next; production starts one every minute
SETTLE = 15 * 60  # the most seconds the busy installation takes to get where the tests want it
HAIKU = {"model": "haiku", "effort": "low"}

# The busy installation: the tasks of the readers that run, by key.
FINISH = "Write the word done into notes.md in your folder. Then end with `vahtovik turn finished`."
LATER = ("Write the word later into notes.md in your folder. Then end with `vahtovik turn scheduled --after 6h "
         "--reason \"checks the notes again later\"`.")
ASK = ("Write the word asking into notes.md in your folder. Then end with `vahtovik turn waiting --question "
       "\"Which file should I read next?\"`.")
LOOK = "List the files of your folder and read context.md. Then end with `vahtovik turn finished`."
READERS = {f"r{n:02}": task for n, task in enumerate([FINISH] * 6 + [LATER] * 3 + [ASK] * 3 + [LOOK] * 2, 1)}
SLOW = ("s1", "s2", "s3")
IDLE = tuple(f"idle-{n:02}" for n in range(1, 41))  # workers without a session: they make the list long


class Installation:
    def __init__(self, root: Path):
        self.root = root
        self.socket = f"vahtovik-real-{root.name}"
        self.env = {key: value for key, value in os.environ.items() if key not in SESSION_VARS}
        self.env["VAHTOVIK_HOME"] = str(root)
        self.runs: list[tuple[float, int, str]] = []  # each run: when it ended, its exit code, its output
        self.stopping = threading.Event()
        self.timer: threading.Thread | None = None

    # building

    @classmethod
    def build(cls) -> Installation:
        root = REPO / "data" / "real" / time.strftime("%Y%m%d-%H%M%S")
        root.mkdir(parents=True)
        made = cls(root)
        shutil.copytree(REPO / "skills", root / "skills")
        copy_knowledge(REPO / "knowledge", root / "knowledge")
        shutil.copytree(BUSY / "roles", root / "roles")
        (root / "pollers").mkdir()
        config = yaml.safe_load((REPO / "vahtovik.yaml").read_text())
        config["claude"].update(HAIKU, config_dir=None)
        config["claude"]["stages"] = {"monitor": HAIKU, "watchdog": {**HAIKU, "max_budget_usd": 1.0}, "input": HAIKU,
                                      "digest": {**HAIKU, "max_budget_usd": 0.10}}
        config["tmux"] = {"session": "vahtovik-real", "socket": made.socket}
        config["notices"] = ["local-log"]
        config["channels"] = {"local-log": {"skill": "file", "env": {"FILE_CHANNEL_PATH": "data/outbox.md"}}}
        (root / "vahtovik.yaml").write_text("# The installation of the tests in tests/real.\n" + yaml.safe_dump(config))
        made._link_accounts()
        return made

    def _link_accounts(self) -> None:
        source = ACCOUNTS / "data" / "accounts"
        if not source.is_dir():
            pytest.skip(f"no Claude account in {source}: add one with "
                        f"`VAHTOVIK_HOME={ACCOUNTS} uv run vahtovik account add <name>`")
        (self.root / "data" / "accounts").mkdir(parents=True)
        for folder in sorted(source.iterdir()):
            (self.root / "data" / "accounts" / folder.name).symlink_to(folder.resolve(), target_is_directory=True)
            token = ACCOUNTS / "knowledge" / "credentials" / f"claude-{folder.name}.env"
            if token.exists():
                (self.root / "knowledge" / "credentials" / token.name).symlink_to(token.resolve())

    def check(self) -> None:
        """`vahtovik check`: the tests are skipped when no Claude account works here, and fail on other problems."""
        proc = self.cli("check", check=False)
        if proc.returncode != 0:
            problems = [line for line in proc.stdout.splitlines() if line.startswith("problem:")]
            if problems and all("claude" in line for line in problems):
                pytest.skip("no Claude account works in the test installation:\n" + proc.stdout)
            raise AssertionError(f"vahtovik check failed:\n{proc.stdout}{proc.stderr}")

    # running

    def cli(self, *args: str, check: bool = True, timeout: float = 120) -> subprocess.CompletedProcess:
        """A vahtovik command, as the person runs it, in a process of its own."""
        proc = subprocess.run([sys.executable, "-m", "vahtovik", *args], cwd=self.root, env=self.env, text=True,
                              capture_output=True, timeout=timeout)
        if check and proc.returncode != 0:
            raise AssertionError(f"vahtovik {' '.join(args)} failed ({proc.returncode}):\n{proc.stdout}{proc.stderr}")
        return proc

    def start_timer(self) -> None:
        """Start `vahtovik run` again and again, as the timer does, until close()."""
        def loop():
            while not self.stopping.is_set():
                proc = self.cli("run", check=False, timeout=900)
                self.runs.append((time.time(), proc.returncode, proc.stdout + proc.stderr))
                self.stopping.wait(TIMER)
        self.timer = threading.Thread(target=loop, name="timer", daemon=True)
        self.timer.start()

    def failed_runs(self) -> list[str]:
        return [f"exit {code}:\n{output}" for _, code, output in self.runs if code != 0 or "Traceback" in output]

    def config(self):
        return config_mod.load(self.root)

    def read(self, sql: str, *args) -> list:
        state = State.reader(self.root / "data" / "vahtovik.db")
        try:
            return state.rows(sql, *args)
        finally:
            state.close()

    def workers(self) -> dict[str, dict]:
        """The active workers, by `<role>/<key>`, each with its count of unfinished turns and new messages."""
        rows = self.read(
            "SELECT w.*, (SELECT COUNT(*) FROM turns t WHERE t.worker = w.id AND t.finished_at IS NULL) AS open_turns, "
            "(SELECT COUNT(*) FROM inbox i WHERE i.worker = w.id AND i.status = 'new') AS new_messages "
            "FROM workers w WHERE w.archived_at IS NULL")
        return {f"{row['role']}/{row['key']}": dict(row) for row in rows}

    def journal_end(self, lines: int = 60) -> str:
        path = self.root / "data" / "journal.log"
        return "\n".join(path.read_text().splitlines()[-lines:]) if path.exists() else "(no journal)"

    def wait(self, condition, what: str, timeout: float = SETTLE) -> None:
        """Wait until condition() is true; fail on a failed run, a failed worker, or the time out."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            broken = self.failed_runs()
            if broken:
                raise AssertionError(f"a vahtovik run failed while waiting for {what}:\n{broken[0]}")
            gone = {ref: w["status"] for ref, w in self.workers().items() if w["status"] in ("failed", "maintenance")}
            if gone:
                raise AssertionError(f"workers {gone} while waiting for {what}; the journal's end:\n"
                                     f"{self.journal_end()}")
            if condition():
                return
            time.sleep(2)
        raise AssertionError(f"timed out waiting for {what}; the journal's end:\n{self.journal_end()}")

    # ending

    def close(self, passed: bool) -> None:
        self.stopping.set()
        if self.timer is not None:
            self.timer.join(timeout=900)
        self._stop_sessions()
        if not passed:
            print(f"\nThe real installation is kept for a look: {self.root}")
            return
        prefix = re.sub(r"[^a-zA-Z0-9]", "-", str(self.root.resolve()))
        conversations = accounts.conversations(self.config())
        for folder in conversations.glob(f"{prefix}*"):
            if folder.is_dir() and (folder.name == prefix or folder.name.startswith(prefix + "-")):
                shutil.rmtree(folder)
        shutil.rmtree(self.root)


    def _stop_sessions(self) -> None:
        """Close the tmux server, and wait until no process works in the installation any more: Claude Code goes
        on writing its conversation for a moment after its window closes, and would make the folder again."""
        subprocess.run(["tmux", "-L", self.socket, "kill-server"], capture_output=True)
        deadline, sent = time.monotonic() + 15, False
        while time.monotonic() < deadline:
            alive = _working_in(self.root)
            if not alive:
                return
            if not sent:
                for pid in alive:
                    _signal(pid, signal.SIGTERM)
                sent = True
            time.sleep(0.2)
        for pid in _working_in(self.root):
            _signal(pid, signal.SIGKILL)


def _working_in(root: Path) -> list[int]:
    """The processes whose working folder is in this folder."""
    inside, found = str(root.resolve()), []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit() and int(entry.name) != os.getpid():
            try:
                folder = os.readlink(entry / "cwd")
            except OSError:
                continue
            if folder == inside or folder.startswith(inside + "/"):
                found.append(int(entry.name))
    return found


def _signal(pid: int, number: int) -> None:
    try:
        os.kill(pid, number)
    except OSError:
        pass


def busy() -> Installation:
    """The busy installation: about 20 workers with real sessions in three roles, 40 more without a session, and
    watches between them. It returns once the readers and the lead are done with what they were given, while the
    slow workers keep running."""
    made = Installation.build()
    try:
        made.check()
        populate(made)
    except pytest.skip.Exception:
        made.close(passed=True)
        raise
    except BaseException:
        made.close(passed=False)
        raise
    return made


def populate(made: Installation) -> None:
    made.cli("worker", "spawn", "lead/lead", "--title", "Lead of the readers",
             "--message", "Start: add a Work log entry that you are ready.")
    for key, task in READERS.items():
        made.cli("worker", "spawn", f"reader/{key}", "--title", f"Reader {key}", "--message", task)
    for key in SLOW:
        made.cli("worker", "spawn", f"slow/{key}", "--title", f"Slow counter {key}", "--message", "Count from 1.")
    for key in IDLE:
        made.cli("worker", "spawn", f"reader/{key}", "--title", f"Idle reader {key}")
    made.cli("worker", "watch", "--watcher", "lead/lead", *[f"reader/r{n:02}" for n in range(1, 11)],
             *[f"reader/{key}" for key in IDLE[:10]])  # the lead's watching line scrolls
    for n in range(1, 5):
        made.cli("worker", "watch", "--watcher", f"reader/r{n:02}", f"reader/r{n + 1:02}")
    for number, key in enumerate(SLOW):
        made.cli("worker", "watch", "--watcher", f"slow/{key}", *[f"reader/{k}" for k in IDLE[10 + number * 5:][:5]])
    made.start_timer()
    made.wait(lambda: settled(made), "the readers and the lead to end their turns, and the slow workers to run")


def settled(made: Installation) -> bool:
    found = made.workers()
    done = [found["lead/lead"]] + [found[f"reader/{key}"] for key in READERS]
    return (all(w["status"] in ("finished", "scheduled", "waiting") and not w["open_turns"] and not w["new_messages"]
                for w in done)
            and all(found[f"slow/{key}"]["status"] == "running" for key in SLOW))


def keep_slow_running(made: Installation) -> None:
    """The slow workers count until 1000, but an agent may stop early: tell those that stopped to go on."""
    for key in SLOW:
        if made.workers()[f"slow/{key}"]["status"] != "running":
            made.cli("tell", f"slow/{key}", "--message", "Go on counting from the number you reached.")
    made.wait(lambda: all(made.workers()[f"slow/{key}"]["status"] == "running" for key in SLOW),
              "the slow workers to run again", timeout=300)
