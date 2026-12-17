import json
import logging
import time

import pytest
from conftest import artifact, give, launch_turn, status_action, turn_answer, until, watchdog_answer, work_log

from vahtovik import delivery, inbox, knowledge, util, watchdog, workers
from vahtovik.stages import worker_turn
from vahtovik.tmux import Tmux, Window

TRUST_SCREEN = ("Quick safety check: Is this a project you created or one you trust?\n"
                "> No, exit\n  Yes, I trust this folder\nEnter to confirm")
REAL_CHECK = watchdog.check


@pytest.fixture(autouse=True)
def real_check(approving_watchdog, monkeypatch):
    """These tests use the real check, with fake AI answers."""
    monkeypatch.setattr(watchdog, "check", REAL_CHECK)


def _setup(project, **settings):
    project.config(lambda data: data.update(watchdog=settings))
    cfg, state = give(project, artifact("a1", "g"))
    cfg, state, claude = project.load()
    return cfg, state, claude, Tmux(cfg), state.active_worker("r1", "g")


def _watchdog_calls(project):
    return [c for c in project.calls() if "-p" in c["args"]]


def _answer(row, action: str, reason: str = "Seen.", **extra) -> dict:
    return watchdog_answer({"worker": workers.name(row), "action": action, "reason": reason, **extra})


def _notices(state, prefix: str = "WATCHDOG: "):
    return [r for r in state.rows("SELECT * FROM deliveries WHERE origin = 'notice'") if r["subject"].startswith(prefix)]


def _meta(cfg) -> dict:
    return knowledge.watchdog_skill(cfg).meta


def _done_turn(project, cfg, state, claude, tmux, row):
    """A turn that ended `finished`; its window stays open until a check."""
    project.queue(turn_answer([work_log()]))
    launch_turn(cfg, state, claude, tmux)
    until(lambda: state.worker(row["id"])["status"] == "finished" and state.worker(row["id"])["idle"] == 1)


def _close(cfg, tmux, row) -> None:
    """A reboot, or a person, ends the window."""
    tmux.close(tmux.window(row["id"]).id)
    until(lambda: not workers.is_busy(cfg, row))


def _typed(project) -> list[dict]:
    path = project.log_file.with_name(project.log_file.name + ".typed")
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_watchdog_presses_the_keys_of_a_known_screen(project, caplog):
    caplog.set_level(logging.INFO, logger="vahtovik")
    cfg, state, claude, tmux, row = _setup(project)
    name = workers.name(row)
    project.queue({"screen": TRUST_SCREEN, "actions": [work_log(), status_action()]},
                  _answer(row, "press", "It asks to trust the folder.", screen_id="trust-folder"))
    window_id = launch_turn(cfg, state, claude, tmux)
    until(lambda: "Yes, I trust this folder" in tmux.capture(window_id))
    watchdog.check(cfg, state, tmux, claude, "run1")
    until(lambda: state.turn("t1")["finished_at"] is not None)
    assert state.turn("t1")["ok"] == 1
    assert _typed(project) == [{"keys": "\x1b[B\n"}]  # Down, then Enter
    call, = _watchdog_calls(project)
    assert f"### `{name}`: G (role `r1`)" in call["prompt"] and "Yes, I trust this folder" in call["prompt"]
    assert "- Status: `running` since" in call["prompt"] and "- Agent idle (it stopped" in call["prompt"]
    assert "- `trust-folder`: Claude Code asks whether you trust" in call["prompt"]
    assert "--json-schema" in call["args"] and "# vahtovik watchdog" in call["args"][call["args"].index("--append-system-prompt") + 1]
    assert f"r1/{name}: Watchdog pressed Down Enter on the screen trust-folder: It asks to trust the folder." in caplog.messages
    notice, = _notices(state)
    assert notice["subject"] == "WATCHDOG: Pressed keys: G" and notice["about"] == row["id"]
    assert notice["body"].startswith(f"{name}: vahtovik pressed Down Enter on the screen trust-folder. "
                                     "The watchdog saw: It asks to trust the folder.")


def test_stuck_turn_pauses_for_a_person_and_the_person_hears_of_it(project):
    cfg, state, claude, tmux, row = _setup(project)
    name = workers.name(row)
    project.queue({"mode": "interactive", "hang": True}, _answer(row, "failed", "Claude Code asks to log in."))
    worker_turn.run(cfg, state, claude, tmux, "run1")
    until(lambda: project.hook_answers("UserPromptSubmit"))  # the session started its turn
    watchdog.tick(cfg, state, tmux, claude, "run2")  # the next run's start
    current = state.worker(row["id"])
    assert (current["status"], current["status_reason"]) == ("failed", "Claude Code asks to log in.")
    assert tmux.window(row["id"]) is not None and state.unfinished_turns()[0]["id"]  # the person may go on with it
    notice, = _notices(state)  # one notice: the AI's pick sends the usual one at once
    assert notice["subject"] == "WATCHDOG: Failed: G" and notice["channel"] == "log"
    assert notice["body"] == (f"{name} failed, and vahtovik leaves it alone until you act: Claude Code asks to log "
                              f"in.\n\nSend it a message, which starts its next turn: vahtovik tell {name} --message "
                              f"\"...\"\n\nOpen its session: vahtovik open {name}")
    until(lambda: len(project.calls()) == 2)  # the window's session and the watchdog
    worker_turn.run(cfg, state, claude, tmux, "run2")
    assert len(project.calls()) == 2  # the window still holds the worker: no new session
    watchdog.tick(cfg, state, tmux, claude, "run3")
    assert tmux.window(row["id"]) is not None  # a stuck window waits for the person, and is not checked again
    assert len(_watchdog_calls(project)) == 1 and len(_notices(state)) == 1  # not again before notify_every


def test_screen_that_is_not_on_the_list_needs_a_person(project):
    cfg, state, claude, tmux, row = _setup(project)
    project.queue({"mode": "interactive", "hang": True}, _answer(row, "press", "It asks to confirm.", screen_id="rm-all"))
    launch_turn(cfg, state, claude, tmux)
    until(lambda: project.hook_answers("UserPromptSubmit"))  # the session started its turn
    watchdog.check(cfg, state, tmux, claude, "run1")
    current = state.worker(row["id"])
    assert current["status"] == "failed"
    assert current["status_reason"] == "a screen that is not on the known list: It asks to confirm."
    notice, = _notices(state)
    assert notice["subject"] == "WATCHDOG: Failed: G"
    assert notice["body"].startswith(f"{workers.name(row)} failed, and vahtovik leaves it alone until you act: a "
                                     "screen that is not on the known list: It asks to confirm.")


def test_session_that_cannot_be_resumed_needs_a_person(project):
    cfg, state, claude, tmux, row = _setup(project)
    _done_turn(project, cfg, state, claude, tmux, row)
    _close(cfg, tmux, row)
    state.prompt_submitted(row["id"])
    claude.session_file(state.worker(row["id"])["session_id"]).unlink()
    project.queue(_answer(row, "resume", "It was killed mid-task."))
    watchdog.check(cfg, state, tmux, claude, "run1")
    current = state.worker(row["id"])
    assert (current["status"], current["status_reason"]) == ("failed",
                                                             "the session to resume is gone: It was killed mid-task.")
    assert [n["subject"] for n in _notices(state)] == ["WATCHDOG: Failed: G"]


def test_failed_notice_that_breaks_goes_out_at_the_next_tick(project, monkeypatch):
    cfg, state, claude, tmux, row = _setup(project)
    project.queue({"mode": "interactive", "hang": True}, _answer(row, "failed", "Claude Code asks to log in."))
    launch_turn(cfg, state, claude, tmux)
    until(lambda: project.hook_answers("UserPromptSubmit"))
    real = delivery.notice

    def broken(*args, **kwargs):
        raise OSError("disk full")
    monkeypatch.setattr(delivery, "notice", broken)
    with pytest.raises(OSError):
        watchdog.check(cfg, state, tmux, claude, "run1")
    assert state.worker(row["id"])["status"] == "failed" and _notices(state) == []
    monkeypatch.setattr(delivery, "notice", real)
    watchdog.tick(cfg, state, tmux, claude, "run1")
    assert [n["subject"] for n in _notices(state)] == ["WATCHDOG: Failed: G"]


def test_a_turn_whose_window_ended_is_tried_again_without_a_check(project):
    """vahtovik tries a broken turn again by itself: the AI must not resume the old session meanwhile."""
    cfg, state, claude, tmux, row = _setup(project)
    project.queue({"mode": "interactive", "hang": True})
    launch_turn(cfg, state, claude, tmux)
    until(lambda: project.hook_answers("UserPromptSubmit"))
    _close(cfg, tmux, row)  # the session died
    watchdog.tick(cfg, state, tmux, claude, "run2")
    current = state.worker(row["id"])
    assert (current["status"], current["variant"]) == ("scheduled", "retrying")
    assert current["status_reason"].startswith("try 2 of 3: ")
    assert _watchdog_calls(project) == [] and state.pending_workers(worker_turn.MAX_ATTEMPTS) == [row["id"]]


def test_failed_worker_gets_no_turn_until_a_persons_message(project):
    cfg, state, claude, tmux, row = _setup(project)
    project.queue({"mode": "interactive", "hang": True}, watchdog_answer(
        {"worker": workers.name(row), "action": "failed", "reason": "The conversation is too long."},
        {"worker": "ffffff-elsewhere", "action": "failed", "reason": "Not ours."}))
    launch_turn(cfg, state, claude, tmux)
    until(lambda: project.hook_answers("UserPromptSubmit"))  # the session started its turn
    watchdog.tick(cfg, state, tmux, claude, "run1")
    assert tmux.window(row["id"]) is not None and state.turn("t1")["finished_at"] is None
    _close(cfg, tmux, row)  # the person closed its window, and did nothing else
    watchdog.tick(cfg, state, tmux, claude, "run1")
    turn = state.turn("t1")
    assert turn["ok"] == 0 and turn["error"] == "The conversation is too long."
    assert state.row("SELECT attempts FROM artifacts WHERE id = 'a1'")["attempts"] == 1
    assert state.worker(row["id"])["status"] == "failed"  # it stays failed: no try without the person
    assert state.pending_workers(worker_turn.MAX_ATTEMPTS) == []
    inbox.send(state, state.worker(row["id"]), "worker:ffffff", "Are you there?")
    assert state.pending_workers(worker_turn.MAX_ATTEMPTS) == []  # a worker's message waits too
    inbox.send(state, state.worker(row["id"]), "person", "Start a new session, then go on.")
    assert state.pending_workers(worker_turn.MAX_ATTEMPTS) == [row["id"]]


def test_done_window_closes_only_after_the_check_says_none(project, caplog):
    caplog.set_level(logging.INFO, logger="vahtovik")
    cfg, state, claude, tmux, row = _setup(project)
    _done_turn(project, cfg, state, claude, tmux, row)
    project.queue({"mode": "print", "exit": 1, "stderr": "no network"})
    watchdog.tick(cfg, state, tmux, claude, "run1")
    assert tmux.window(row["id"]) is not None  # no check, no close
    assert state.worker(row["id"])["checked_at"] is None  # a failed check does not count
    time.sleep(1.1)  # times are kept to the second: the next check comes in a later second than any change
    project.queue(_answer(row, "none", "It reported and stopped."))
    watchdog.tick(cfg, state, tmux, claude, "run1")
    assert tmux.window(row["id"]) is None
    assert f"r1/{workers.name(row)}: Closed the session window: status finished, checked by the watchdog" in caplog.messages
    assert _notices(state) == []
    with open(claude.session_file(state.worker(row["id"])["session_id"]), "a") as conversation:
        conversation.write('{"type": "cost-state"}\n')  # Claude Code writes to it as its window ends
    watchdog.tick(cfg, state, tmux, claude, "run1")
    assert len(_watchdog_calls(project)) == 2  # the close itself is no change to check


@pytest.mark.parametrize("status", ["finished", "blocked"])
def test_done_session_whose_window_ended_before_a_check_is_checked_once(project, caplog, status):
    caplog.set_level(logging.INFO, logger="vahtovik")
    cfg, state, claude, tmux, row = _setup(project)
    _done_turn(project, cfg, state, claude, tmux, row)
    if status == "blocked":
        state.set_status(row["id"], "blocked", None, ["Which build?"])
    _close(cfg, tmux, row)
    time.sleep(1.1)  # times are kept to the second: the check comes in a later second than the agent's stop
    project.queue(_answer(row, "none", "It reported and stopped."))
    watchdog.check(cfg, state, tmux, claude, "run1")
    call, = _watchdog_calls(project)
    assert f"- Status: `{status}` since" in call["prompt"]
    assert "- Window: none" in call["prompt"] and "The screen:" not in call["prompt"]
    assert f"r1/{workers.name(row)}: Watchdog found it right: It reported and stopped." in caplog.messages
    watchdog.check(cfg, state, tmux, claude, "run1")
    assert len(_watchdog_calls(project)) == 1 and tmux.window(row["id"]) is None


def test_finished_session_with_unfinished_work_and_no_window_is_resumed(project):
    cfg, state, claude, tmux, row = _setup(project)
    _done_turn(project, cfg, state, claude, tmux, row)
    _close(cfg, tmux, row)
    project.queue(_answer(row, "resume", "It said finished while its build still ran."),
                  {"mode": "interactive", "actions": [status_action("finished", None, None)]})
    watchdog.check(cfg, state, tmux, claude, "run1")
    until(lambda: len(project.hook_answers("UserPromptSubmit")) == 2)
    until(lambda: state.worker(row["id"])["status"] == "finished" and state.worker(row["id"])["idle"] == 1)
    call = project.calls()[-1]
    assert "--resume" in call["args"] and call["prompt"] == " ".join(_meta(cfg)["resume"].split())
    assert [n["subject"] for n in _notices(state)] == ["WATCHDOG: Resumed: G"]
    assert state.turn("t1")["ok"] == 1


def test_working_session_is_checked_every_time_and_stays_open(project, caplog):
    caplog.set_level(logging.INFO, logger="vahtovik")
    cfg, state, claude, tmux, row = _setup(project)
    project.queue({"mode": "interactive", "hang": True}, _answer(row, "none", "A command runs."),
                  _answer(row, "none", "Still runs."))
    launch_turn(cfg, state, claude, tmux)
    until(lambda: project.hook_answers("UserPromptSubmit"))
    watchdog.check(cfg, state, tmux, claude, "run1")
    watchdog.check(cfg, state, tmux, claude, "run1")
    assert len(_watchdog_calls(project)) == 2 and tmux.window(row["id"]) is not None
    assert f"r1/{workers.name(row)}: Watchdog found it right: Still runs." in caplog.messages


def test_no_check_when_nothing_needs_one(project, monkeypatch):
    cfg, state, claude, tmux, row = _setup(project)
    watchdog.check(cfg, state, tmux, claude, "run1")  # no window, status idle
    project.queue({"mode": "interactive", "hang": True})
    launch_turn(cfg, state, claude, tmux)
    until(lambda: project.hook_answers("UserPromptSubmit"))
    real = Tmux.windows
    monkeypatch.setattr(Tmux, "windows", lambda self: [Window(w.id, w.worker, 1) for w in real(self)])
    watchdog.check(cfg, state, tmux, claude, "run1")  # a person looks at it
    monkeypatch.setattr(Tmux, "windows", real)
    state.set_status(row["id"], "failed", "Needs a login.")
    watchdog.check(cfg, state, tmux, claude, "run1")  # it waits for a person
    assert _watchdog_calls(project) == []


def test_nudge_types_the_fixed_message_to_an_idle_agent(project, caplog):
    caplog.set_level(logging.INFO, logger="vahtovik")
    cfg, state, claude, tmux, row = _setup(project)
    _done_turn(project, cfg, state, claude, tmux, row)
    project.queue(_answer(row, "nudge", "It said finished, but its build never ended."),
                  {"mode": "interactive", "actions": [status_action("finished", None, None)]})
    watchdog.check(cfg, state, tmux, claude, "run1")
    nudge = " ".join(_meta(cfg)["nudge"].split())
    until(lambda: any(t.get("line") == nudge for t in _typed(project)))
    until(lambda: len(project.hook_answers("UserPromptSubmit")) == 2)  # the nudge counts as a prompt
    assert (f"r1/{workers.name(row)}: Watchdog nudged the agent: It said finished, but its build never ended."
            in caplog.messages)
    notice, = _notices(state)
    assert notice["subject"] == "WATCHDOG: Nudged: G"


def test_nudge_and_press_never_reach_a_working_agent(project, caplog):
    cfg, state, claude, tmux, row = _setup(project)
    project.queue({"mode": "interactive", "hang": True}, _answer(row, "nudge", "Looks done."))
    launch_turn(cfg, state, claude, tmux)
    until(lambda: project.hook_answers("UserPromptSubmit"))
    watchdog.check(cfg, state, tmux, claude, "run1")
    assert not any(t.get("line") for t in _typed(project))
    assert any("Watchdog did not nudge: the agent is not idle" in m for m in caplog.messages)
    assert state.worker(row["id"])["status"] == "running" and _notices(state) == []


def test_resume_opens_an_interrupted_session_with_the_fixed_message(project, caplog):
    caplog.set_level(logging.INFO, logger="vahtovik")
    cfg, state, claude, tmux, row = _setup(project)
    _done_turn(project, cfg, state, claude, tmux, row)
    _close(cfg, tmux, row)
    state.prompt_submitted(row["id"])  # a person's message, then the window died
    project.queue(_answer(row, "resume", "It was killed while it wrote the report."),
                  {"mode": "interactive", "actions": [status_action("finished", None, None)]})
    watchdog.check(cfg, state, tmux, claude, "run1")
    until(lambda: state.worker(row["id"])["status"] == "finished")
    call = project.calls()[-1]
    assert "--resume" in call["args"] and call["prompt"] == " ".join(_meta(cfg)["resume"].split())
    assert state.window_record(row["id"])["purpose"] == "resume"
    assert any(m.startswith(f"r1/{workers.name(row)}: Watchdog resumed the session in tmux window @")
               for m in caplog.messages)
    assert [n["subject"] for n in _notices(state)] == ["WATCHDOG: Resumed: G"]


def test_resume_and_retry_never_start_a_second_agent(project, caplog):
    cfg, state, claude, tmux, row = _setup(project)
    project.queue({"mode": "interactive", "hang": True}, _answer(row, "resume", "Gone."), _answer(row, "retry", "Lost."))
    launch_turn(cfg, state, claude, tmux)
    until(lambda: project.hook_answers("UserPromptSubmit"))
    watchdog.check(cfg, state, tmux, claude, "run1")
    watchdog.check(cfg, state, tmux, claude, "run1")
    assert len(project.calls()) == 3  # the turn's session and two checks: nothing was started
    assert sum("the session window is open or the worker is busy" in m for m in caplog.messages) == 2
    assert state.turn("t1")["finished_at"] is None


def test_retry_repeats_a_turn_whose_work_was_lost(project):
    cfg, state, claude, tmux, row = _setup(project)
    _done_turn(project, cfg, state, claude, tmux, row)
    _close(cfg, tmux, row)
    state.prompt_submitted(row["id"])
    project.queue(_answer(row, "retry", "Its build was killed with the window."))
    watchdog.check(cfg, state, tmux, claude, "run1")
    turn = state.turn("t1")
    assert (turn["ok"], turn["error"]) == (0, "the watchdog asked to repeat the turn: Its build was killed with the window.")
    artifact_row = state.row("SELECT status, attempts FROM artifacts WHERE id = 'a1'")
    assert (artifact_row["status"], artifact_row["attempts"]) == ("new", 1)
    current = state.worker(row["id"])
    assert (current["status"], current["variant"]) == ("scheduled", "retrying")
    assert state.pending_workers(worker_turn.MAX_ATTEMPTS) == [row["id"]]
    assert [n["subject"] for n in _notices(state)] == ["WATCHDOG: Retrying: G"]


def test_failed_watchdog_session_changes_nothing(project, caplog):
    cfg, state, claude, tmux, row = _setup(project)
    project.queue({"mode": "interactive", "hang": True}, {"mode": "print", "exit": 1, "stderr": "no network"})
    launch_turn(cfg, state, claude, tmux)
    until(lambda: project.hook_answers("UserPromptSubmit"))  # the session started its turn
    watchdog.check(cfg, state, tmux, claude, "run1")
    assert state.worker(row["id"])["status"] == "running"
    assert any(m.startswith("Watchdog: Failed a check after") and m.endswith("no network") for m in caplog.messages)
    cost = state.row("SELECT stage, ok FROM sessions WHERE stage = 'watchdog'")
    assert (cost["stage"], cost["ok"]) == ("watchdog", 0)


@pytest.fixture
def kyiv_summer_time(monkeypatch):
    monkeypatch.setenv("TZ", "Etc/GMT-3")  # three hours ahead of UTC
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_conversation_tail_shows_messages_commands_and_stops(tmp_path, kyiv_summer_time):
    path = tmp_path / "s.jsonl"
    lines = [
        {"type": "mode", "mode": "x"},
        {"type": "user", "timestamp": "2026-10-21T14:43:11Z", "message": {"content": "Process the artifacts."}},
        {"type": "assistant", "timestamp": "2026-10-21T14:43:14Z", "message": {"content": [
            {"type": "thinking", "thinking": "hidden"}, {"type": "text", "text": "Starting the build."},
            {"type": "tool_use", "name": "Bash", "input": {"command": "make", "run_in_background": True}}]}},
        {"type": "user", "timestamp": "2026-10-21T14:43:15Z", "message": {"content": [
            {"type": "tool_result", "content": [{"type": "text", "text": "Command running in background"}]}]}},
        {"type": "system", "subtype": "turn_duration", "timestamp": "2026-10-21T14:43:19Z"},
    ]
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\nnot json\n")
    assert watchdog.conversation_tail(path) == (  # in local time, like the other times in the prompt
        "17:43:11 user: Process the artifacts.\n"
        '17:43:14 assistant: Starting the build. [runs Bash] {"command": "make", "run_in_background": true}\n'
        "17:43:15 user: [result] Command running in background\n"
        "17:43:19 (the agent stopped)")
    assert watchdog.conversation_tail(None) == "(no conversation file)"


@pytest.mark.parametrize("ending", ["\n", "", "\n\n"])
def test_last_lines_are_the_ones_a_whole_read_gives(tmp_path, monkeypatch, ending):
    monkeypatch.setattr(util, "TAIL_BLOCK", 7)  # many blocks, and lines cut by their borders
    path = tmp_path / "f.jsonl"
    path.write_text("\n".join(f"line {n} ✓ {'x' * (n % 13)}" for n in range(60)) + ending)
    whole = path.read_text().split("\n")
    whole = whole[:-1] if whole[-1] == "" else whole
    for count in (1, 5, 59, 60, 61, 500):
        assert util.last_lines(path, count) == whole[-count:]
    empty = tmp_path / "empty"
    empty.write_text("")
    assert util.last_lines(empty, 5) == []


def test_last_lines_read_only_the_end_of_a_big_file(tmp_path, monkeypatch):
    path = tmp_path / "big.jsonl"
    path.write_bytes(b"x" * 20_000_000 + b"\n" + b"\n".join(b"tail %d" % n for n in range(10)) + b"\n")
    read = []
    real_open = open

    class Counting:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.handle.close()

        def seek(self, *args):
            return self.handle.seek(*args)

        def read(self, size):
            data = self.handle.read(size)
            read.append(len(data))
            return data

    monkeypatch.setattr(util, "open", lambda *a, **k: Counting(real_open(*a, **k)), raising=False)
    assert util.last_lines(path, 3) == ["tail 7", "tail 8", "tail 9"]
    assert sum(read) <= util.TAIL_BLOCK


def test_long_turn_is_reported_once(project, caplog):
    cfg, state, claude, tmux, row = _setup(project, long_turn_after="3h")
    name = workers.name(row)
    project.queue({"mode": "interactive", "hang": True})
    launch_turn(cfg, state, claude, tmux)
    watchdog.warn_long_turns(cfg, state, tmux)
    state.execute("UPDATE turns SET started_at = datetime('now', '-4 hours') || '+00:00'")
    watchdog.warn_long_turns(cfg, state, tmux)
    watchdog.warn_long_turns(cfg, state, tmux)
    notice, = state.rows("SELECT * FROM deliveries WHERE origin = 'notice'")
    assert notice["subject"] == "WATCHDOG: Long turn: G"
    assert notice["body"].startswith(f"{name} has been working on one turn for 4h00m")
    assert f"r1/{name}: Long turn: running for 4h00m" in caplog.messages


def test_a_given_up_reply_is_told_through_the_other_notice_channels_once(project, caplog):
    project.config(lambda data: data.update(notices=["broken", "log"]))
    cfg, state, claude, tmux, _row = _setup(project)
    delivery.reply(cfg, state, "broken", "Weekly digest", "<b>All</b> is fine.", "m1")
    for _ in range(delivery.MAX_ATTEMPTS - 1):
        delivery.retry_failed(cfg, state, False)
    watchdog.tick(cfg, state, tmux, claude, "run1")
    watchdog.tick(cfg, state, tmux, claude, "run1")
    notice, = state.rows("SELECT * FROM deliveries WHERE origin = 'notice'")
    assert (notice["channel"], notice["status"]) == ("log", "sent")
    assert notice["subject"] == "WATCHDOG: Reply not delivered: Weekly digest"
    assert notice["body"].startswith("vahtovik could not send its reply 1 to broken and stopped retrying "
                                     "after 5 attempts. Last error: boom")
    assert notice["body"].endswith("The reply:\n<b>All</b> is fine.")
    assert "broken: Gave up reply 1 to broken after 5 attempts: boom" in caplog.messages
