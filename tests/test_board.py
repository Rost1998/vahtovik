import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone

from test_gui import FABLE, FIVE_HOUR, WEEKLY, _usage, _workers

from vahtovik import accounts, board, context_file, summaries, timer, workers
from vahtovik.util import utc_iso


def _conversation(cfg, state, row, *entries: dict, session: str | None = None) -> str:
    """Give the worker a session with a conversation file of these entries. Returns the file's path."""
    session = session or f"session-{row['id']}"
    state.execute("UPDATE workers SET session_id = ? WHERE id = ?", session, row["id"])
    path = accounts.conversations(cfg) / "project" / f"{session}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in entries))
    return str(path)


def _step(text: str, at: str = "2026-12-09T10:00:00Z") -> dict:
    return {"type": "assistant", "timestamp": at, "message": {"content": [{"type": "text", "text": text}]}}


def _turn_ended(state, row) -> None:
    state.execute("INSERT INTO turns (id, worker, started_at, finished_at, ok) VALUES (?, ?, ?, ?, 1)",
                  f"t-{row['id']}", row["id"], utc_iso(), utc_iso())


def _by_name(snapshot) -> dict:
    return {w.name.split("-", 1)[1]: w for g in snapshot.groups for w in g.workers}


def test_the_groups_their_order_and_what_each_worker_does(project):
    cfg, state, _claude = project.load()
    made = _workers(cfg, state)
    state.set_status(made["fresh"]["id"], "finished")  # now: the most recently changed of its group
    state.set_summary(made["fresh"]["id"], "Released 0.14.0.")
    broken = workers.create(cfg, state, "r1", "broken", "Broken one", "person")
    state.set_status(broken["id"], "failed", "a screen that is not on the known list: a login screen")
    retry = workers.create(cfg, state, "r1", "retry", "Retry one", "person")
    state.set_status(retry["id"], "scheduled", "try 2 of 3: claude exited with code 1", variant="retrying")
    for minutes, row in enumerate([broken, made["bg"], made["busy"], made["fresh"], made["asks"], made["lazy"]]):
        state.execute("UPDATE workers SET updated_at = ? WHERE id = ?",  # the most recently changed first
                      utc_iso(datetime.now(timezone.utc) - timedelta(minutes=minutes)), row["id"])
    snapshot = board.Board(cfg).snapshot()
    assert [(g.title, [w.name.split("-", 1)[1] for w in g.workers], g.old) for g in snapshot.groups] == [
        ("needs a person", ["broken", "asks"], False),
        ("running · background", ["bg", "busy", "lazy"], False),
        ("scheduled", ["retry", "later"], False),
        ("finished", ["fresh"], False),
        (board.OLD, ["old"], True),
    ]
    found = _by_name(snapshot)
    assert found["broken"].doing == "a screen that is not on the known list: a login screen"
    assert found["asks"].doing == "waiting for a person's answer: Which chat? · When?"
    assert found["later"].doing == "check the release" and found["later"].when == "in 1h"
    assert found["retry"].doing == "try 2 of 3: claude exited with code 1" and found["retry"].when == "retrying"
    assert found["fresh"].doing == "Released 0.14.0."
    assert found["lazy"].doing == "(no turn has ended yet)" and found["lazy"].when == "idle"
    assert found["busy"].live and found["busy"].doing == "starting" and found["busy"].conversation is None
    assert found["bg"].live and found["bg"].doing == "waits for the test run"
    assert not found["old"].live and found["busy"].model == "opus · xhigh"


def test_a_live_worker_shows_the_last_step_of_its_conversation(project):
    cfg, state, _claude = project.load()
    row = workers.create(cfg, state, "r1", "busy", "Busy one", "person")
    state.prompt_submitted(row["id"])
    path = _conversation(cfg, state, row, _step("Starting the build."), {
        "type": "assistant", "timestamp": "2026-12-09T10:00:01Z", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "make"}}]}}, {"type": "mode"})
    the_board = board.Board(cfg)
    worker = _by_name(the_board.snapshot())["busy"]
    assert worker.doing == '[runs Bash] {"command": "make"}' and worker.conversation == path and worker.seen
    assert the_board.currently(worker) == board.Text('[runs Bash] {"command": "make"}', "")


def test_descriptions_are_written_once_and_once_more_after_the_first_turn(project, monkeypatch):
    cfg, state, _claude = project.load()
    made = _workers(cfg, state)
    asked = []

    def write(cfg, facts, system, prompt, what):
        asked.append((facts["name"], prompt))
        return f"Describes {facts['name']}.", None, summaries.RETRY

    monkeypatch.setattr(summaries, "write", write)
    the_board = board.Board(cfg)
    snapshot = the_board.snapshot()
    the_board.ask(snapshot)
    the_board.pool.shutdown(wait=True)
    names = {name for name, _ in asked}
    assert workers.name(made["old"]) not in names and len(names) == len(asked) == 6  # no AI for the old ones
    lazy = _by_name(snapshot)["lazy"]
    assert the_board.description(lazy).text == f"Describes {lazy.name}."
    assert "(none yet)" in dict(asked)[lazy.name]  # no Summary before its first turn ended

    asked.clear()
    the_board = board.Board(cfg)  # as after a restart: kept in files, nothing asked again
    the_board.ask(the_board.snapshot())
    the_board.pool.shutdown(wait=True)
    assert asked == []

    _turn_ended(state, made["lazy"])
    context_file.replace_section(workers.context_md(cfg, made["lazy"]), "Summary", "Works on kmod-lve 2.1.14.")
    the_board = board.Board(cfg)
    the_board.ask(the_board.snapshot())
    the_board.pool.shutdown(wait=True)
    assert [name for name, _ in asked] == [lazy.name] and "Works on kmod-lve 2.1.14." in asked[0][1]
    asked.clear()
    the_board = board.Board(cfg)
    the_board.ask(the_board.snapshot())
    the_board.pool.shutdown(wait=True)
    assert asked == []  # never a third time


def test_the_sessions_get_the_worker_and_its_conversation(project, monkeypatch):
    monkeypatch.setattr(board, "AT_ONCE", 1)  # one after the other: the description first
    cfg, state, _claude = project.load()
    row = workers.create(cfg, state, "r1", "busy", "Release kmod-lve", "person")
    state.prompt_submitted(row["id"])
    state.execute("INSERT INTO inbox (worker, sender, text, status, created_at) VALUES (?, 'person', ?, 'new', ?)",
                  row["id"], "Release kmod-lve 2.1.14 to beta.", utc_iso())
    _conversation(cfg, state, row, _step("Building the packages for el9."))
    project.queue({"mode": "print", "result": "Releases kmod-lve 2.1.14 to beta."},
                  {"mode": "print", "result": "Builds the packages for el9."})
    the_board = board.Board(cfg)
    worker = _by_name(the_board.snapshot())["busy"]
    the_board.ask(board.Snapshot(datetime.now(timezone.utc), None, (board.Group("g", (worker,)),)))
    the_board.pool.shutdown(wait=True)
    description, now = project.calls()
    assert "Answer with 1 or 2 plain sentences, 35 words" in description["args"][
        description["args"].index("--system-prompt") + 1]
    assert "Release kmod-lve 2.1.14 to beta." in description["prompt"] and "Title: Release kmod-lve" in \
        description["prompt"]
    assert '"Currently" line' in now["args"][now["args"].index("--system-prompt") + 1]
    assert "assistant: Building the packages for el9." in now["prompt"] and "status running" in now["prompt"]
    assert the_board.description(worker).text == "Releases kmod-lve 2.1.14 to beta."
    assert the_board.currently(worker).text == "Builds the packages for el9." and the_board.currently(worker).at
    assert {r["stage"] for r in state.rows("SELECT stage FROM sessions")} == {"digest"}


def test_currently_again_only_when_the_conversation_changed_and_not_too_often(project, monkeypatch):
    cfg, state, _claude = project.load()
    row = workers.create(cfg, state, "r1", "busy", "Busy one", "person")
    state.prompt_submitted(row["id"])
    path = _conversation(cfg, state, row, _step("One."))
    nows = []

    def write(cfg, facts, system, prompt, what):
        if "Currently" in system:
            nows.append(prompt)
        return "Text.", None, summaries.RETRY

    monkeypatch.setattr(summaries, "write", write)
    the_board = board.Board(cfg)

    def tick():
        the_board.ask(the_board.snapshot())
        the_board.now.wait()
        the_board.descriptions.wait()

    tick()
    tick()
    assert len(nows) == 1  # the conversation did not change
    with open(path, "a") as handle:
        handle.write(json.dumps(_step("Two.")) + "\n")
    tick()
    assert len(nows) == 1  # it changed, but the last line is younger than NOW_AGAIN
    monkeypatch.setattr(board, "NOW_AGAIN", timedelta(0))
    tick()
    assert len(nows) == 2 and "Two." in nows[-1]


def test_never_more_than_three_sessions_at_once(project, monkeypatch):
    cfg, state, _claude = project.load()
    for n in range(6):
        row = workers.create(cfg, state, "r1", f"w{n}", f"Worker {n}", "person")
        state.prompt_submitted(row["id"])
        _conversation(cfg, state, row, _step(f"Step {n}."))
    lock, gate, running, most, done = threading.Lock(), threading.Event(), [0], [0], []

    def write(cfg, facts, system, prompt, what):
        with lock:
            running[0] += 1
            most[0] = max(most[0], running[0])
        gate.wait(5)
        with lock:
            running[0] -= 1
            done.append(1)
        return "Text.", None, summaries.RETRY

    monkeypatch.setattr(summaries, "write", write)
    the_board = board.Board(cfg)
    snapshot = the_board.snapshot()
    the_board.ask(snapshot)
    deadline = time.monotonic() + 5
    while running[0] < 3 and time.monotonic() < deadline:
        time.sleep(0.01)
    progress = [the_board.description(w).progress for g in snapshot.groups for w in g.workers]
    assert progress.count("running") == 3 and progress.count("queued") == 3
    gate.set()
    the_board.pool.shutdown(wait=True)
    assert most[0] == 3 and len(done) == 12  # six descriptions and six Currently lines


def test_the_limits_count_the_accounts_that_can_take_work(project):
    for name in ("work", "spare", "old"):
        project.account(name)
    project.account("gone", token=None)
    cfg, state, _claude = project.load()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    passed = utc_iso(now - timedelta(hours=1))  # reset since the check: nothing used
    soon, later, latest = (now + timedelta(hours=hours) for hours in (1, 3, 50))
    _usage(state, "main", (*FIVE_HOUR, 90, utc_iso(later)), (*WEEKLY, 57, utc_iso(latest)), (*FABLE, 20, None))
    _usage(state, "work", (*FIVE_HOUR, 40, passed), (*WEEKLY, 20, utc_iso(later)))
    _usage(state, "spare", (*FIVE_HOUR, 25, utc_iso(soon)), (*WEEKLY, 10, None))  # muted: its reset does not count
    _usage(state, "old", (*FIVE_HOUR, 5, None), hours_ago=5)  # too old to count
    accounts.set_muted(state, "spare", True)
    limits = board.Board(cfg).snapshot().limits
    assert limits.line == (board.Limit("5-hour", 90, 200, later), board.Limit("weekly", 77, 200, later),
                           board.Limit("weekly Fable", 20, 100))
    table = {a.name: a for a in limits.accounts}
    assert list(table) == ["gone", "main", "old", "spare", "work"]
    assert table["main"].used == (("5-hour", 90), ("weekly", 57), ("weekly Fable", 20)) and table["main"].note == ""
    assert table["main"].resets == (("5-hour", later), ("weekly", latest))
    assert table["spare"].note == "muted" and table["spare"].used == (("5-hour", 25), ("weekly", 10))
    assert table["spare"].resets == (("5-hour", soon),)
    assert (table["old"].note, table["old"].used) == ("no usage numbers", None)
    assert table["gone"].note == "no token" and table["work"].used == (("5-hour", 0), ("weekly", 20))
    assert table["work"].resets == (("weekly", later),)  # the 5-hour limit has reset: its next reset is not known


def test_each_worker_has_the_workers_it_watches_and_those_that_watch_it(project):
    cfg, state, _claude = project.load()
    made = {key: workers.create(cfg, state, "r1", key, key.title(), "person") for key in ("lead", "a", "b", "gone")}
    ids = {key: row["id"] for key, row in made.items()}
    for watcher, watched in (("lead", "b"), ("lead", "a"), ("b", "a"), ("lead", "gone")):
        state.add_watch(ids[watcher], ids[watched])
    state.set_status(ids["a"], "blocked", "a question")
    state.archive_worker(ids["gone"], "done")  # its watches end with it
    shown = {w.id: w for g in board.Board(cfg).snapshot().groups for w in g.workers}
    link = {key: board.Link(ids[key], workers.name(made[key]), "idle") for key in ids}
    link["a"] = board.Link(ids["a"], workers.name(made["a"]), "blocked")
    assert (shown[ids["lead"]].watching, shown[ids["lead"]].watched_by) == ((link["b"], link["a"]), ())
    assert (shown[ids["a"]].watching, shown[ids["a"]].watched_by) == ((), (link["lead"], link["b"]))
    assert (shown[ids["b"]].watching, shown[ids["b"]].watched_by) == ((link["a"],), (link["lead"],))


def test_short_times():
    assert [board.span(s) for s in (10, 60, 2700, 3600, 8100, 86400, 97200)] == \
        ["1m", "1m", "45m", "1h", "2h 15m", "1d", "1d 3h"]
    assert [board.ago(100 - s, 100) for s in (0, 12, 125, 7300, 200000)] == \
        ["0 s ago", "12 s ago", "2 min ago", "2 h ago", "2 d ago"]


def test_the_dollars_spent_in_24_hours_and_30_days(project):
    cfg, state, _claude = project.load()
    row = workers.create(cfg, state, "r1", "busy", "Busy one", "person")
    now = datetime.now(timezone.utc)
    state.execute("INSERT INTO session_costs (session_id, worker, cost_usd) VALUES ('s1', ?, 3.5)", row["id"])
    for days, total in ((40, 2.0), (5, 3.0), (0.04, 3.5)):  # a worker session's running total
        state.execute("INSERT INTO cost_points (session_id, total_usd, at) VALUES ('s1', ?, ?)", total,
                      utc_iso(now - timedelta(days=days)))
    for stage, days, cost in (("digest", 0, 0.5), ("monitor", 10, 1.0), ("watchdog", 40, 7.0)):
        state.execute("INSERT INTO sessions (stage, started_at, cost_usd, ok) VALUES (?, ?, ?, 1)", stage,
                      utc_iso(now - timedelta(days=days)), cost)
    assert board.Board(cfg).snapshot().spent == (1.0, 3.0)  # 0.5 + 0.5; 1.5 + 0.5 + 1.0


def test_the_last_run_is_the_time_of_the_run_lock(project):
    cfg, state, _claude = project.load()
    the_board = board.Board(cfg)
    (cfg.data_dir / board.RUN_LOCK).unlink(missing_ok=True)
    assert the_board.snapshot().last_run is None
    (cfg.data_dir / board.RUN_LOCK).write_text("20261209-153151 1765290711\n")
    os.utime(cfg.data_dir / board.RUN_LOCK, (1765290711, 1765290711))
    snapshot = the_board.snapshot()
    assert snapshot.last_run == 1765290711 and snapshot.run_period == board.DEFAULT_PERIOD


def test_the_run_period_comes_from_the_timer_of_this_folder(project, monkeypatch, tmp_path):
    cfg, _state, _claude = project.load()
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    assert timer.period(cfg) is None
    folder = timer.unit_dir()
    folder.mkdir(parents=True)
    for every, expected in (("5m", timedelta(minutes=5)), ("6h", timedelta(hours=6)), ("1d", timedelta(days=1))):
        (folder / "vahtovik.service").write_text(timer.service_text(cfg, "/usr/bin/uv", "/usr/bin"))
        (folder / "vahtovik.timer").write_text(timer.timer_text(every, timer.on_calendar(timer.parse_interval(every))))
        assert timer.period(cfg) == expected
    other = tmp_path / "other"
    other.mkdir()
    (folder / "vahtovik.service").write_text(timer.service_text(
        type("Other", (), {"root": other})(), "/usr/bin/uv", "/usr/bin"))
    assert timer.period(cfg) is None  # the timer runs another installation


def test_the_health_of_the_list_and_of_vahtovik():
    def snap(last_run=1000.0, load=0.2, period=timedelta(minutes=1)):
        return board.Snapshot(datetime.now(timezone.utc), None, (), last_run=last_run, run_period=period, load=load)

    def check(snapshot=None, read_ago=1.0, took=0.05, error=None, wait=None, now=1030.0):
        found = board.health(snapshot if snapshot is not None else snap(), read_ago, took, error, wait, now)
        return found.level, list(found.reasons)

    assert check() == (board.WELL, [])
    assert check(read_ago=None) == (board.WELL, [])  # before the first read
    assert check(read_ago=7) == (board.LATE, ["no fresh data for 7 s"])
    assert check(read_ago=20) == (board.DOWN, ["no fresh data for 20 s"])
    assert check(took=1.5) == (board.LATE, ["a read took 1.5 s"])
    assert check(error="OperationalError: database is locked")[0] == board.DOWN
    assert check(now=1000 + 4 * 60) == (board.LATE, ["the last vahtovik run started 4 min ago"])
    assert check(now=1000 + 11 * 60) == (board.DOWN, ["the last vahtovik run started 11 min ago"])
    assert check(snap(period=timedelta(minutes=5)), now=1000 + 11 * 60) == (board.WELL, [])  # 2.2 periods
    assert check(snap(last_run=None)) == (board.DOWN, ["vahtovik has not run here yet"])
    assert check(snap(load=2.0)) == (board.LATE, ["the machine is busy: load 2.0 per processor"])
    assert check(snap(load=3.5))[0] == board.DOWN
    assert check(wait=75) == (board.LATE, ["AI texts wait 1 min for their turn"])
    assert check(snap(load=2.0), read_ago=20) == (board.DOWN, ["no fresh data for 20 s",
                                                               "the machine is busy: load 2.0 per processor"])


def test_a_worker_page_has_all_facts_and_artifacts(project):
    cfg, state, _claude = project.load()
    made = _workers(cfg, state)
    asks = made["asks"]
    state.add_artifact(asks["id"], "a1", "p1", "src-a", "First item", "https://example.com/a1", "poller",
                       "processed", "a1.json")
    state.add_artifact(asks["id"], "a2", "p1", "src-a", "Second item", None, "poller", "new", "a2.json")
    page = board.Board(cfg).page(asks["id"])
    assert page.worker.name == workers.name(asks) and page.worker.status == "blocked"
    facts = {f.label: f.text for f in page.facts}
    assert facts["Questions"] == "Which chat?\nWhen?" and facts["Parent"] == f"{workers.name(made['busy'])} (running)"
    assert [a.title for a in page.artifacts] == ["Second item", "First item"]  # the newest first
    assert page.artifacts[1].url == "https://example.com/a1" and page.artifacts[1].status == "processed"
    assert board.Board(cfg).page("zzzzzz") is None


def test_the_session_view_is_the_window_with_its_history_or_the_end_of_the_conversation(project, monkeypatch):
    from vahtovik.tmux import Window

    cfg, state, _claude = project.load()
    row = workers.create(cfg, state, "r1", "busy", "Busy one", "person")
    _conversation(cfg, state, row, _step("Building."), _step("Tested."))
    the_board = board.Board(cfg)
    worker = the_board.page(row["id"]).worker
    view = the_board.screen(worker)
    assert not view.live and view.text.splitlines()[-1].endswith("assistant: Tested.")
    pane = _Pane(limit=100)
    pane.scroll(*(f"line {n}" for n in range(5)))
    monkeypatch.setattr(the_board.tmux, "window", lambda worker_id: Window("@7", worker_id, 0))
    monkeypatch.setattr(the_board.tmux, "history", pane.history)
    monkeypatch.setattr(the_board.tmux, "capture", pane.capture)
    view = the_board.screen(worker)
    assert (view.live, view.text, _plain(view), view.start) == (
        True, "\x1b[1m> \x1b[0mready", [f"line {n}" for n in range(5)], 0)
    assert pane.reads == [("-", -1), (None, None)]  # all of the history, then the screen


def _plain(view: board.SessionView) -> list[str]:
    return [board.plain(line) for line in view.history]


class _Pane:
    """A tmux window: what scrolls off above its screen, kept and dropped as tmux does it."""

    def __init__(self, limit: int):
        self.lines: list[str] = []
        self.limit = limit
        self.reads: list[tuple] = []
        self.during: list[str] = []  # lines that scroll off while the next read of the history runs

    def scroll(self, *lines: str) -> None:
        for line in lines:
            if len(self.lines) >= self.limit:
                del self.lines[:self.limit // 10]  # tmux drops its oldest tenth at once
            self.lines.append(line)

    def history(self, target):
        return len(self.lines), self.limit

    def capture(self, target, colours=False, start=None, end=None):
        self.reads.append((start, end))
        if start is None:
            return "\x1b[1m> \x1b[0mready\n\n\n"
        self.scroll(*self.during)
        self.during = []
        lines = self.lines if start == "-" else self.lines[start:]
        # tmux writes the colour codes anew at the start of each capture
        return "".join(("\x1b[0m" if n == 0 else "") + line + "\n" for n, line in enumerate(lines))


def test_the_history_reads_only_the_lines_that_scrolled_off_since_the_last_read(project, monkeypatch):
    from vahtovik.tmux import Window

    cfg, state, _claude = project.load()
    row = workers.create(cfg, state, "r1", "busy", "Busy one", "person")
    the_board = board.Board(cfg)
    worker = the_board.page(row["id"]).worker
    pane = _Pane(limit=100)
    monkeypatch.setattr(the_board.tmux, "window", lambda worker_id: Window("@7", worker_id, 0))
    monkeypatch.setattr(the_board.tmux, "history", pane.history)
    monkeypatch.setattr(the_board.tmux, "capture", pane.capture)
    count = iter(range(1000))

    def read(*new: str) -> board.SessionView:
        pane.scroll(*new)
        pane.reads.clear()
        return the_board.screen(worker)

    def lines(how_many: int) -> list[str]:
        return [f"line {next(count)}" for _ in range(how_many)]

    view = read(*lines(50))
    assert _plain(view) == pane.lines and view.start == 0 and pane.reads[0] == ("-", -1)
    view = read(*lines(7))  # 7 new ones, 3 to join onto, and 9 for lines that scroll off meanwhile
    assert _plain(view) == pane.lines and pane.reads[0] == (-19, -1)
    assert _plain(read()) == pane.lines and pane.reads == [(None, None)]  # nothing new: only the screen
    pane.during = lines(4)
    view = read(*lines(2))  # 4 more scroll off between the read of the size and the read of the lines
    assert _plain(view) == pane.lines and len(pane.lines) == 63 and pane.reads[0] == (-14, -1)
    view = read(*lines(39))  # the history fills up, and tmux drops its oldest 10 lines
    assert _plain(view) == pane.lines and view.start == 10
    assert pane.reads[:2] == [(-41, -1), (-51, -1)]  # first as if nothing was dropped, then as if a tenth was
    view = read(*lines(3))
    assert _plain(view) == pane.lines and view.start == 10 and pane.reads[0] == (-15, -1)
    pane.lines[-1] = "line cleared and written again"  # the lines read before are not there any more
    view = read(*lines(2))
    assert _plain(view) == pane.lines and view.start == 0 and ("-", -1) in pane.reads
    pane.lines.clear()  # the history was cleared
    view = read(*lines(1))
    assert _plain(view) == pane.lines and pane.reads[0] == ("-", -1)


def test_the_files_that_context_md_names_inside_the_worker_folder(tmp_path):
    folder = tmp_path / "w"
    (folder / "notes").mkdir(parents=True)
    (folder / "notes" / "report.md").write_text("Report.")
    (folder / "artifacts").mkdir()
    (folder / "artifacts" / "a1.json").write_text("{}")
    (folder / "context.md").write_text("x")
    (tmp_path / "secret.txt").write_text("no")
    text = (f"See notes/report.md, then `artifacts/a1.json` and {folder}/notes/report.md again. Not ../secret.txt, "
            "/etc/passwd, missing.md or context.md.")
    assert board.referred_files(folder, text) == [folder / "notes" / "report.md", folder / "artifacts" / "a1.json"]


def test_a_long_context_md_keeps_its_top_sections_and_the_end_of_its_work_log(monkeypatch):
    monkeypatch.setattr(board, "BRIEF_CONTEXT", 400)
    text = "# T\n## Summary\nThe state.\n## Work log\n" + "".join(f"### entry {n}\nDid {n}.\n" for n in range(100))
    fitted = board.fit_context(text)
    assert len(fitted) <= 400 and fitted.startswith("# T\n## Summary\nThe state.\n## Work log\n(the older")
    assert fitted.endswith("### entry 99\nDid 99.\n")


def test_a_brief_from_context_md_and_its_files_again_only_when_they_change(project, monkeypatch):
    cfg, state, _claude = project.load()
    row = workers.create(cfg, state, "r1", "busy", "Busy one", "person")
    folder = workers.folder(cfg, row)
    (folder / "notes.md").write_text("Release notes of 2.1.14.")
    context_file.replace_section(workers.context_md(cfg, row), "Summary", "Released 2.1.14; see notes.md.")
    project.queue({"mode": "print", "result": "**Now:** Released 2.1.14.\n\n**How it got here:**\n- 15:31: built"})
    the_board = board.Board(cfg)
    worker = the_board.page(row["id"]).worker
    the_board.ask_brief(worker)
    the_board.briefs.wait()
    [call] = project.calls()
    assert "**How it got here:**" in call["args"][call["args"].index("--system-prompt") + 1]
    assert "Released 2.1.14; see notes.md." in call["prompt"]
    assert '<file path="notes.md">\nRelease notes of 2.1.14.\n</file>' in call["prompt"]
    assert the_board.brief(worker).text == "**Now:** Released 2.1.14.\n\n**How it got here:**\n- 15:31: built"
    the_board.ask_brief(worker)
    the_board.briefs.wait()
    assert len(project.calls()) == 1  # nothing changed
    monkeypatch.setattr(board, "BRIEF_AGAIN", timedelta(0))
    (folder / "notes.md").write_text("Release notes of 2.1.15.")
    project.queue({"mode": "print", "result": "**Now:** Released 2.1.15."})
    the_board.ask_brief(worker)
    the_board.briefs.wait()
    assert len(project.calls()) == 2 and the_board.brief(worker).text == "**Now:** Released 2.1.15."
