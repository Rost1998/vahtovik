import json
import logging
from datetime import datetime, timedelta, timezone

import pytest
from conftest import LOGIN, ROLE, artifact, give, monitor_answer, turn_answer, until, watchdog_answer, work_log

from vahtovik import account_moves, accounts, cli, usage_limits, watchdog, windows, workers
from vahtovik.stages import monitor, worker_turn
from vahtovik.tmux import Tmux, Window

REAL_CHECK = watchdog.check
NO_NUMBERS = {"rate_limits_available": False, "rate_limits": None}  # as after the account's login ended


def now() -> datetime:
    return datetime.now(timezone.utc)


def _usage(percent: float, **models: float) -> dict:
    """An account's usage: its 5-hour limit at `percent`, and the weekly limit of each model named."""
    return {"rate_limits_available": True, "rate_limits": {"limits": [
        {"kind": "session", "percent": percent, "resets_at": (now() + timedelta(hours=3)).isoformat(),
         "scope": None},
        *({"kind": "weekly_scoped", "percent": value, "resets_at": (now() + timedelta(days=6)).isoformat(),
           "scope": {"model": {"id": None, "display_name": label}, "surface": None}}
          for label, value in models.items())]}}


def _set(project, **percents) -> None:
    """What the usage check of each named account answers from now on; vahtovik has not asked yet."""
    for name, percent in percents.items():
        project.account(name, usage=NO_NUMBERS if percent is None else _usage(percent))


def _checked(project, **percents):
    """Set the usage of the named accounts, and check the usage of all now. Returns (cfg, state, claude)."""
    _set(project, **percents)
    cfg, state, claude = project.load()
    for name in cfg.account_names():
        state.set_meta(f"usage_checked_at:{name}", "")  # due now
    usage_limits.check(cfg, state, claude)
    return cfg, state, claude


def _working(project, response: dict, **percents):
    """A worker whose turn is in its window on account `main`, with the fake agent's `response` to it.
    Returns (cfg, state, claude, tmux, worker row, turn id)."""
    cfg, state, claude = _checked(project, **{"main": 10, "work": 20, **percents})
    give(project, artifact("a1", "g"))
    tmux = Tmux(cfg)
    project.queue({"mode": "interactive", **response})
    turn_id, = worker_turn.run(cfg, state, claude, tmux, "run1")
    until(lambda: state.active_worker("r1", "g")["session_id"])  # the session took its prompt
    row = state.active_worker("r1", "g")
    assert state.window_record(row["id"])["account"] == "main" and len(project.calls()) == 1
    return cfg, state, claude, tmux, row, turn_id


def _moved(project, state, row, turn_id) -> dict:
    """Check that the worker's session went on in a new window on account `work`, in the same turn. Returns the
    start of that window."""
    until(lambda: len(project.calls()) == 2)
    call = project.calls()[1]
    assert call["args"][call["args"].index("--resume") + 1] == row["session_id"]
    assert call["env"]["CLAUDE_CONFIG_DIR"].endswith("/data/accounts/work")
    assert call["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-test-work"
    assert call["env"]["VAHTOVIK_TURN"] == turn_id
    assert call["prompt"].startswith("vahtovik: your session runs on another Claude account now")
    assert state.window_record(row["id"])["account"] == "work" and state.window_record(row["id"])["failure"] is None
    return call


def test_a_working_worker_moves_off_a_full_account_and_ends_the_same_turn(project, caplog):
    cfg, state, claude, tmux, row, turn_id = _working(project, {"hang": True})
    assert account_moves.move_workers(cfg, state, tmux, claude) == 0  # nothing is full
    _checked(project, main=100)  # as at a usage check, or with extra usage that keeps the session going
    project.queue(turn_answer([work_log()]))
    assert account_moves.move_workers(cfg, state, tmux, claude) == 1
    _moved(project, state, state.worker(row["id"]), turn_id)
    until(lambda: state.turn(turn_id)["finished_at"])
    turn = state.turn(turn_id)
    assert turn["ok"] == 1 and state.worker(row["id"])["status"] == "finished"
    assert state.rows("SELECT attempts FROM artifacts WHERE worker = ?", row["id"])[0]["attempts"] == 0
    assert "Moved the session from Claude account main, which is full, to account work: resumed session" in caplog.text


def test_a_worker_that_hits_the_limit_is_moved_by_the_next_run(project, caplog):
    cfg, state, claude, tmux, row, turn_id = _working(project, {"stop_failure": "rate_limit"})
    until(lambda: state.window_record(row["id"])["failure"] == "rate_limit")
    assert state.worker(row["id"])["idle"] == 1
    journal = (project.root / "data/journal.log").read_text()  # the hook runs inside the session
    assert "Claude Code ended the agent's turn: a request failed (rate_limit)" in journal
    _set(project, main=100)  # vahtovik's last check saw 10%: it asks again at once
    project.queue(turn_answer([work_log()]))
    assert account_moves.move_workers(cfg, state, tmux, claude) == 1
    _moved(project, state, state.worker(row["id"]), turn_id)
    assert round(accounts.level(cfg, state, "main")) == 100
    until(lambda: state.turn(turn_id)["finished_at"])
    assert state.turn(turn_id)["ok"] == 1


def test_a_failed_request_that_is_not_the_accounts_limit_is_left_to_the_watchdog(project):
    cfg, state, claude, tmux, row, _ = _working(project, {"stop_failure": "server_error"})
    until(lambda: state.window_record(row["id"])["failure"] == "server_error")
    assert account_moves.move_workers(cfg, state, tmux, claude) == 0  # the account is at 10%
    assert state.window_record(row["id"])["failure"] is None and len(project.calls()) == 1
    assert [s.worker["id"] for s in watchdog.sessions_to_check(cfg, state, tmux, claude)] == [row["id"]]


@pytest.mark.parametrize("error, line", [
    ("rate_limit", "a session on account main hit a usage limit, and the account has no usage numbers; it rests"),
    ("authentication_failed", "Claude rejected the token of account main; it rests for 1 hour. If this goes on, make "
                              "a new token: `vahtovik account add main --token`"),
])
def test_without_usage_numbers_claude_codes_word_counts(project, caplog, error, line):
    cfg, state, claude, tmux, row, turn_id = _working(project, {"stop_failure": error}, main=None, work=None)
    until(lambda: state.window_record(row["id"])["failure"] == error)
    project.queue(turn_answer([work_log()]))
    assert account_moves.move_workers(cfg, state, tmux, claude) == 1
    _moved(project, state, state.worker(row["id"]), turn_id)
    assert accounts.held(state, "main") and accounts.pick(cfg, state) == "work" and line in caplog.text


def test_a_full_fable_limit_moves_a_fable_worker_and_leaves_an_opus_worker(project):
    cfg, state, claude, tmux, row, turn_id = _working(project, {"hang": True})  # a worker on Opus
    project.account("main", usage=_usage(10, Fable=100))
    _checked(project)
    assert account_moves.move_workers(cfg, state, tmux, claude) == 0 and len(project.calls()) == 1
    tmux.close(tmux.window(row["id"]).id)
    until(lambda: not workers.is_busy(cfg, row))

    project.role("r1", ROLE.replace("effort: xhigh", "effort: xhigh\nmodel: fable"))  # now its sessions use Fable
    project.account("main", usage=_usage(10, Fable=20))
    project.account("work", usage=_usage(30, Fable=20))
    cfg, state, claude = _checked(project)
    spec, _ = workers.spec_for(cfg, claude, state, state.worker(row["id"]))
    spec.prompt = "Go on."
    spec.env["VAHTOVIK_TURN"] = turn_id
    project.queue({"mode": "interactive", "hang": True})
    windows.launch(cfg, state, tmux, claude, spec, "turn", turn_id)
    until(lambda: len(project.calls()) == 2)
    assert state.window_record(row["id"])["model"] == "fable" and state.window_record(row["id"])["account"] == "main"
    project.account("main", usage=_usage(10, Fable=100))
    _checked(project)
    project.queue(turn_answer([work_log()]))
    assert account_moves.move_workers(cfg, state, tmux, claude) == 1
    until(lambda: len(project.calls()) == 3)
    assert project.calls()[2]["env"]["VAHTOVIK_ACCOUNT"] == "work"
    until(lambda: state.turn(turn_id)["finished_at"])


SEVERAL = ROLE.replace("effort: xhigh", "effort: xhigh\nmodel: [fable, opus]")  # a role with two models


def _working_on_fable(project, response: dict):
    """A worker of a role with the models Fable and Opus, whose turn is in its window on Fable, on account `main`;
    the Fable limit of account `work` is full. Returns (cfg, state, claude, tmux, worker row, turn id)."""
    project.role("r1", SEVERAL)
    project.account("main", usage=_usage(10, Fable=20))
    project.account("work", usage=_usage(20, Fable=100))
    cfg, state, claude = _checked(project)
    give(project, artifact("a1", "g"))
    tmux = Tmux(cfg)
    project.queue({"mode": "interactive", **response})
    turn_id, = worker_turn.run(cfg, state, claude, tmux, "run1")
    until(lambda: state.active_worker("r1", "g")["session_id"])  # the session took its prompt
    row = state.active_worker("r1", "g")
    record = state.window_record(row["id"])
    assert (record["account"], record["model"]) == ("main", "fable")
    return cfg, state, claude, tmux, row, turn_id


def _went_on_with_opus(project, state, row, turn_id) -> None:
    """Check that the worker's session went on in a new window with Opus, on the same account, in the same turn."""
    until(lambda: len(project.calls()) == 2)
    call = project.calls()[1]
    assert call["args"][call["args"].index("--resume") + 1] == row["session_id"]
    assert call["args"][call["args"].index("--model") + 1] == "opus"
    assert call["env"]["VAHTOVIK_ACCOUNT"] == "main" and call["env"]["VAHTOVIK_TURN"] == turn_id
    assert call["prompt"].startswith("vahtovik: your session runs with the model `opus` now, because the usage "
                                     "limit of the model `fable` is full. Nothing else changed:")
    record = state.window_record(row["id"])
    assert (record["account"], record["model"], record["failure"]) == ("main", "opus", None)


def test_a_working_worker_goes_on_with_its_next_model_when_no_account_can_take_the_first(project, caplog):
    cfg, state, claude, tmux, row, turn_id = _working_on_fable(project, {"hang": True})
    assert account_moves.move_workers(cfg, state, tmux, claude) == 0  # Fable is free on its account
    project.account("main", usage=_usage(10, Fable=100))  # now Fable is full on every account
    _checked(project)
    project.queue(turn_answer([work_log()]))
    assert account_moves.move_workers(cfg, state, tmux, claude) == 1
    _went_on_with_opus(project, state, row, turn_id)
    assert account_moves.move_workers(cfg, state, tmux, claude) == 0  # Opus is free there: it stays
    until(lambda: state.turn(turn_id)["finished_at"])
    assert state.turn(turn_id)["ok"] == 1 and state.worker(row["id"])["status"] == "finished"
    assert state.rows("SELECT attempts FROM artifacts WHERE worker = ?", row["id"])[0]["attempts"] == 0
    assert json.loads(state.worker(row["id"])["seen"])["settings"] == "opus/xhigh"  # the agent was told its model
    assert ("Went on in the same turn with the model `opus`, since no Claude account can take its session on "
            "`fable`: resumed session") in caplog.text


def test_a_worker_that_stops_at_the_limit_of_its_model_goes_on_with_the_next_one(project):
    cfg, state, claude, tmux, row, turn_id = _working_on_fable(project, {"stop_failure": "rate_limit"})
    until(lambda: state.window_record(row["id"])["failure"] == "rate_limit")
    project.account("main", usage=_usage(10, Fable=100))  # vahtovik's last check saw 20%: it asks again at once
    project.queue(turn_answer([work_log()]))
    assert account_moves.move_workers(cfg, state, tmux, claude) == 1
    _went_on_with_opus(project, state, row, turn_id)
    until(lambda: state.turn(turn_id)["finished_at"])
    assert state.turn(turn_id)["ok"] == 1


def test_a_failed_fable_print_session_runs_again_on_an_account_with_free_fable(project):
    project.poller(interval="1h", roles=["r1"], claude={"model": "fable"},
                   sources=[{"id": "src-a", "skill": "rss", "params": {"url": "http://a"}}])
    project.account("main", usage=_usage(10, Fable=20))
    project.account("work", usage=_usage(30, Fable=20))
    cfg, state, claude = _checked(project)
    project.account("main", usage=_usage(10, Fable=100))  # full since the last check
    project.queue({"mode": "print", "is_error": True, "api_error_status": 429, "result": "You've hit your limit"},
                  monitor_answer())
    monitor.run(cfg, state, claude, cfg.poller("p1"), "run1", project.tmp / "raw")
    assert [c["env"]["VAHTOVIK_ACCOUNT"] for c in project.calls()] == ["main", "work"]
    assert accounts.currents(state)["fable"] == "work" and state.source_state("p1", "src-a")["last_error"] is None


def test_a_done_worker_on_a_full_account_only_has_its_window_closed(project, caplog):
    caplog.set_level(logging.INFO, logger="vahtovik")
    cfg, state, claude, tmux, row, turn_id = _working(project, turn_answer([work_log()]))
    until(lambda: state.worker(row["id"])["status"] == "finished" and state.worker(row["id"])["idle"] == 1)
    _checked(project, main=100)
    assert account_moves.move_workers(cfg, state, tmux, claude) == 1
    assert tmux.window(row["id"]) is None and len(project.calls()) == 1
    assert "Closed the session window: its Claude account main is full, and the agent was done" in caplog.text


def test_a_stopped_worker_waits_for_an_account_and_moves_when_one_is_free(project):
    cfg, state, claude, tmux, row, turn_id = _working(project, {"stop_failure": "rate_limit"})
    until(lambda: state.window_record(row["id"])["failure"] == "rate_limit")
    _checked(project, work=98)
    _set(project, main=100)
    assert account_moves.move_workers(cfg, state, tmux, claude) == 0  # `work` is past the line for new work
    assert state.window_record(row["id"])["failure"] == account_moves.STOPPED and tmux.window(row["id"])
    assert watchdog.sessions_to_check(cfg, state, tmux, claude) == []  # no AI check while it waits for an account
    assert state.turn(turn_id)["finished_at"] is None

    _checked(project, main=3)  # the limit of its own account reset
    project.queue(turn_answer([work_log()]))
    assert account_moves.move_workers(cfg, state, tmux, claude) == 1
    until(lambda: len(project.calls()) == 2)
    assert project.calls()[1]["env"]["VAHTOVIK_ACCOUNT"] == "main"  # it goes on where there is room
    until(lambda: state.turn(turn_id)["finished_at"])


def test_a_session_that_has_not_taken_its_prompt_yet_is_not_moved(project):
    cfg, state, claude, tmux, row, _ = _working(project, {"hang": True})
    _checked(project, main=100)
    state.execute("UPDATE workers SET session_id = NULL WHERE id = ?", row["id"])  # as right after its start
    assert account_moves.move_workers(cfg, state, tmux, claude) == 0 and tmux.window(row["id"])


def test_a_worker_on_a_muted_account_finishes_its_turn_there_and_goes_elsewhere_next(project):
    cfg, state, claude, tmux, row, turn_id = _working(project, turn_answer([work_log()]))
    accounts.set_muted(state, "main", True)
    assert account_moves.move_workers(cfg, state, tmux, claude) == 0  # not moved for the muting
    until(lambda: state.turn(turn_id)["finished_at"] and state.worker(row["id"])["idle"] == 1)
    assert state.turn(turn_id)["ok"] == 1 and len(project.calls()) == 1
    watchdog.check(cfg, state, tmux, claude, "run2")  # closes the done window
    give(project, artifact("a2", "g"))
    project.queue(turn_answer([work_log("Again.")]))
    worker_turn.run(cfg, state, claude, tmux, "run2")
    until(lambda: len(project.calls()) == 2)
    assert project.calls()[1]["env"]["VAHTOVIK_ACCOUNT"] == "work"


def test_a_window_that_a_person_looks_at_is_not_moved(project, monkeypatch):
    cfg, state, claude, tmux, row, _ = _working(project, {"hang": True})
    _checked(project, main=100)
    window = tmux.window(row["id"])
    monkeypatch.setattr(Tmux, "windows", lambda self: [Window(window.id, window.worker, 1)])
    assert account_moves.move_workers(cfg, state, tmux, claude) == 0 and len(project.calls()) == 1


def test_the_watchdogs_limit_answer_moves_the_worker(project, monkeypatch, caplog):
    monkeypatch.setattr(watchdog, "check", REAL_CHECK)
    cfg, state, claude, tmux, row, turn_id = _working(project, {"hang": True})
    _set(project, main=100)
    project.queue(watchdog_answer({"worker": workers.name(row), "action": "limit",
                                   "reason": "The screen says: You've hit your session limit."}),
                  turn_answer([work_log()]))
    watchdog.check(cfg, state, tmux, claude, "run2")
    until(lambda: len(project.calls()) == 3)  # the turn, the watchdog's check, and the session on `work`
    moved = project.calls()[2]
    assert moved["env"]["VAHTOVIK_ACCOUNT"] == "work" and moved["env"]["VAHTOVIK_TURN"] == turn_id
    assert state.worker(row["id"])["status"] != "maintenance"
    until(lambda: state.turn(turn_id)["finished_at"])


def test_a_print_session_runs_again_on_another_account(project, caplog):
    cfg, state, claude = _checked(project, main=10, work=20)
    assert accounts.pick(cfg, state) == "main"
    _set(project, main=100)  # full since the last check
    project.queue({"mode": "print", "is_error": True, "api_error_status": 429, "result": "You've hit your limit"},
                  monitor_answer(artifact("a1", "g")), monitor_answer())
    assert monitor.run(cfg, state, claude, cfg.poller("p1"), "run1", project.tmp / "raw") == 1
    assert [c["env"]["VAHTOVIK_ACCOUNT"] for c in project.calls()] == ["main", "work", "work"]
    assert state.source_state("p1", "src-a")["last_error"] is None
    assert "p1/src-a: Ran the session again on Claude account work: account main cannot go on" in caplog.text


def test_a_print_session_that_fails_for_another_reason_is_not_run_again(project):
    cfg, state, claude = _checked(project, main=10, work=20)
    project.queue({"mode": "print", "is_error": True, "api_error_status": 500, "result": "Overloaded"},
                  monitor_answer())
    monitor.run(cfg, state, claude, cfg.poller("p1"), "run1", project.tmp / "raw")
    assert [c["env"]["VAHTOVIK_ACCOUNT"] for c in project.calls()] == ["main", "main"]  # src-a failed, src-b ran
    assert state.source_state("p1", "src-a")["last_error"] == "Overloaded"


def _notices(state) -> list[tuple[str, str]]:
    return [(r["subject"], r["body"]) for r in state.rows(
        "SELECT subject, body FROM deliveries WHERE subject LIKE 'Claude accounts%' ORDER BY id")]


def test_waiting_work_gets_one_notice_and_one_when_it_starts_again(project):
    _checked(project, main=98, work=None)
    cfg, state, _ = project.load()
    accounts.hold(state, "work")
    give(project, artifact("a1", "g"))
    assert cli.main(["run", "--force"]) == 0 and cli.main(["run", "--force"]) == 0
    (subject, body), = _notices(state)
    lines = body.splitlines()
    assert subject == "Claude accounts"
    assert lines[0] == ("New work waits for sessions on `opus`: every Claude account is at 97% or more for them, or "
                        "rests after a limit.")
    assert lines[1].startswith("- main: the 5-hour limit is at 98%, resets ")
    assert lines[2] == "- work: usage unknown; it rests after a limit"
    assert lines[3].startswith("Worker turns and monitoring start again when an account can take them.")

    _checked(project, main=5)
    project.queue(monitor_answer(), monitor_answer(), turn_answer([work_log()]))
    assert cli.main(["run", "--force"]) == 0
    assert _notices(state)[1] == ("Claude accounts", "New work on `opus` starts again, on account main.")
    until(lambda: len(project.calls()) == 3)


def test_a_login_that_ends_soon_and_one_that_ended_get_one_warning_each(project):
    def look(**login) -> list[tuple[str, str]]:
        project.account("main", login={**LOGIN, **login})
        cfg, state, claude = project.load()
        state.set_meta("login_checked_at:main", "")  # due now
        usage_limits.check_logins(cfg, state, claude)
        return _notices(state)

    assert look(loginExpiresAt=(now() + timedelta(days=20)).isoformat()) == []
    (subject, body), = look(loginExpiresAt=(now() + timedelta(days=4, minutes=1)).isoformat())
    assert subject == "Claude accounts, account main"
    assert body.startswith("The login of Claude account main ends ") and ", in 4 days. Renew it in your own " in body
    assert "`vahtovik account add main --login`" in body
    assert len(look(loginExpiresAt=(now() + timedelta(days=3)).isoformat())) == 1  # said already
    assert len(look(loginExpiresAt=(now() + timedelta(hours=20)).isoformat())) == 2
    ended = look(loggedIn=False, loginExpiresAt=None)
    assert len(ended) == 3 and ended[2][1].startswith("The login of Claude account main has ended. Renew it")
    assert len(look(loggedIn=False, loginExpiresAt=None)) == 3
    assert len(look(loginExpiresAt=(now() + timedelta(days=30)).isoformat())) == 3  # renewed
    assert len(look(loginExpiresAt=(now() + timedelta(days=2)).isoformat())) == 4  # and it warns again


def test_the_login_check_waits_and_a_run_makes_it(project):
    project.account("main", login={**LOGIN, "loginExpiresAt": (now() + timedelta(days=1, hours=1)).isoformat()})
    assert cli.main(["run", "--stage", "deliver"]) == 0 and cli.main(["run", "--stage", "deliver"]) == 0
    cfg, state, _ = project.load()
    assert [s for s, _ in _notices(state)] == ["Claude accounts, account main"]
    assert state.get_meta("login_warned:main") == "5 days"
