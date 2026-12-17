import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from conftest import artifact, give, run_turns, status_action, turn_answer, work_log

from vahtovik import cli, context_file, watchdog, worker_status, workers
from vahtovik.config import ConfigError
from vahtovik.state import SCHEMA_VERSION, State
from vahtovik.tmux import Tmux


def _setup(project, *ids):
    cfg, state = give(project, *(artifact(i, "g") for i in ids or ("a1",)))
    return cfg, state, state.active_worker("r1", "g")


def _turns(project):
    """A run's worker stage, after the watchdog's check that starts every run (it closes done windows)."""
    cfg, state, claude = project.load()
    watchdog.check(cfg, state, Tmux(cfg), claude, "run1")
    run_turns(cfg, state, claude, Tmux(cfg))
    return cfg, state


def _context(cfg, state) -> str:
    return workers.context_md(cfg, state.active_worker("r1", "g")).read_text()


def _open_questions(cfg, state) -> str:
    return _context(cfg, state).split("## Open questions\n")[1].split("\n## ")[0].strip()


def test_blocked_turn_records_the_questions(project):
    _setup(project)
    project.queue(turn_answer([work_log()], importance="high", status="blocked",
                              questions=("Which version do we use?", "Is the\nbudget  approved?")))
    cfg, state = _turns(project)
    row = state.active_worker("r1", "g")
    assert row["status"] == "blocked"
    assert json.loads(row["questions"]) == ["Which version do we use?", "Is the\nbudget  approved?"]
    assert _open_questions(cfg, state) == "- Which version do we use?\n- Is the budget approved?"
    assert state.row("SELECT status FROM artifacts WHERE id = 'a1'")["status"] == "processed"
    assert json.loads(state.row("SELECT output FROM turns")["output"])["importance"] == "high"


def test_finished_clears_the_questions(project):
    _setup(project)
    project.queue(turn_answer([work_log()], status="blocked", questions=("Why?",)))
    _turns(project)
    _setup(project, "a2")
    project.queue(turn_answer([work_log("Answered.")]))
    cfg, state = _turns(project)
    assert state.active_worker("r1", "g")["status"] == "finished"
    assert _open_questions(cfg, state) == "_None._"


def test_stop_hook_blocks_until_the_agent_reports_its_status(project):
    _setup(project)
    project.queue({"actions": [work_log()], "on_block": [status_action()]})
    _cfg, state = _turns(project)
    first = project.hook_answers()[0]
    assert first["decision"] == "block" and "vahtovik turn finished" in first["reason"]
    assert state.row("SELECT ok FROM turns")["ok"] == 1
    row = state.active_worker("r1", "g")
    assert (row["status"], row["idle"], row["stop_blocks"]) == ("finished", 1, 1)


def test_prompt_hook_marks_the_worker_running_and_keeps_the_session_id(project):
    cfg, state, row = _setup(project)
    worker_status.on_prompt(state, row["id"], "session-1")
    row = state.worker(row["id"])
    assert (row["status"], row["idle"], row["session_id"]) == ("running", 0, "session-1")
    assert worker_status.on_stop(cfg, state, row["id"])["decision"] == "block"
    worker_status.declare(cfg, state, row, "finished")
    assert worker_status.on_stop(cfg, state, row["id"]) is None
    assert state.worker(row["id"])["idle"] == 1


@pytest.mark.parametrize("kwargs, error", [
    ({"status": "blocked"}, "at least one --question"),
    ({"status": "finished", "questions": ["Why?"]}, "takes no questions"),
    ({"status": "finished", "summary": "S."}, "give --importance too"),
    ({"status": "finished", "importance": "low", "summary": "S."}, "Work log entry"),
    ({"status": "scheduled", "importance": "low", "summary": "S."}, "no scheduled turn to keep"),
    ({"status": "scheduled", "after": timedelta(hours=1)}, "scheduled needs --reason"),
    ({"status": "scheduled", "at": datetime(2099, 1, 1, tzinfo=timezone.utc), "reason": " "}, "scheduled needs --reason"),
    ({"status": "finished", "after": object()}, "for `vahtovik turn scheduled`"),
])
def test_declare_explains_what_to_fix(project, kwargs, error):
    cfg, state, row = _setup(project)
    context = workers.context_md(cfg, row)
    state.start_turn("t1", "run1", row["id"], ["a1"], [], context_file.fingerprint(context).work_log_entries)
    with pytest.raises(worker_status.StatusError, match=error):
        worker_status.declare(cfg, state, row, turn_id="t1", **kwargs)
    assert state.turn("t1")["finished_at"] is None


def test_interactive_status_needs_no_importance_or_work_log(project, monkeypatch, capsys):
    cfg, state, row = _setup(project)
    monkeypatch.setenv("VAHTOVIK_WORKER", row["id"])
    assert cli.main(["turn", "blocked", "--question", "Shall I go on?"]) == 0
    assert "recorded: status blocked (1 question)" in capsys.readouterr().out
    assert state.worker(row["id"])["status"] == "blocked"
    assert cli.main(["turn", "blocked"]) == 2
    assert "at least one --question" in capsys.readouterr().err
    assert f"r1/{row['id']}-g: Status blocked (1 question)" in (cfg.root / "data/journal.log").read_text()


def test_turn_takes_the_old_name_waiting_and_refuses_an_unknown_status(project, monkeypatch, capsys):
    """A session that started before `waiting` became `blocked` still has the old name in its CLAUDE.md."""
    _cfg, state, row = _setup(project)
    monkeypatch.setenv("VAHTOVIK_WORKER", row["id"])
    assert cli.main(["turn", "waiting", "--question", "Shall I go on?"]) == 0
    assert ("recorded: status blocked (1 question). `waiting` is called `blocked` now: use `vahtovik turn blocked` "
            "from now on") in capsys.readouterr().out
    assert state.worker(row["id"])["status"] == "blocked"
    assert cli.main(["turn", "paused"]) == 2
    assert "unknown status 'paused'; give finished, scheduled, blocked or background" in capsys.readouterr().err


def test_status_shows_the_reason_in_brackets(project, monkeypatch, capsys):
    cfg, state, row = _setup(project)
    monkeypatch.setenv("VAHTOVIK_WORKER", row["id"])
    name = workers.name(row)

    def shown() -> tuple[str, str, str]:
        """The worker's line in `status`, `status -v` and `worker list`."""
        lines = []
        for command in (["status"], ["status", "-v"], ["worker", "list"]):
            capsys.readouterr()
            assert cli.main(command) == 0
            lines.append(next(line for line in capsys.readouterr().out.splitlines() if name in line))
        return tuple(lines)

    assert cli.main(["turn", "scheduled", "--after", "5h", "--reason", "waiting for the merge request"]) == 0
    assert state.worker(row["id"])["status_reason"] == "waiting for the merge request"
    table, details, listed = shown()
    assert "scheduled (waiting for the merge request), in " in table
    assert "| scheduled (waiting for the merge request), next scheduled turn " in details
    assert "· scheduled (waiting for the merge request), next turn " in listed

    assert cli.main(["turn", "blocked", "--question", "Shall I go on?"]) == 0
    assert state.worker(row["id"])["status_reason"] == "waiting for a person's answer"
    assert "blocked (waiting for a person's answer), 1 question" in shown()[0]
    long = "waiting for the customer to answer " + "x" * 100
    assert cli.main(["turn", "blocked", "--question", "Shall I go on?", "--reason", long]) == 0
    table, details, _listed = shown()
    assert f"blocked ({long[:57]}...), 1 question" in table and f"blocked ({long})" in details

    assert cli.main(["turn", "finished", "--reason", "the report went out"]) == 0
    assert "finished (the report went out)" in shown()[0]
    assert cli.main(["turn", "finished"]) == 0
    assert state.worker(row["id"])["status_reason"] is None
    table = shown()[0]
    assert "finished" in table and "(" not in table.split("finished")[1].split("$")[0]


def test_turn_command_reports_errors_to_the_agent(project):
    _setup(project)
    project.queue({"actions": [status_action(), work_log(), status_action()]})
    _cfg, state = _turns(project)
    first, second = project.command_runs()
    assert first["code"] == 2 and "Work log entry" in first["out"]
    assert second["code"] == 0 and state.row("SELECT ok FROM turns")["ok"] == 1


def test_open_questions_section_is_added_to_older_context_files(tmp_path):
    path = tmp_path / "context.md"
    path.write_text("# T\n\n## Summary\nS.\n\n## Artifacts\n| a |\n\n## Work log\n")
    context_file.replace_section(path, "Open questions", "- Q?", after="Summary")
    assert path.read_text() == "# T\n\n## Summary\nS.\n\n## Open questions\n- Q?\n\n## Artifacts\n| a |\n\n## Work log\n"
    context_file.replace_section(path, "Open questions", "_None._", after="Summary")
    assert "## Open questions\n_None._\n\n## Artifacts" in path.read_text()


def test_a_database_of_vahtovik_1_is_refused(tmp_path):
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE groups (watch TEXT, key TEXT, PRIMARY KEY (watch, key))")
    db.commit()
    db.close()
    with pytest.raises(ConfigError, match="a database of vahtovik 1"):
        State(path)
    assert State(tmp_path / "new.db").get_meta("schema") == SCHEMA_VERSION


def test_an_older_database_gets_its_rows_updated_once(tmp_path):
    path = tmp_path / "v.db"
    state = State(path)
    for worker_id, key in (("a1b2c3", "g"), ("d4e5f6", "h"), ("aaaaaa", "i"), ("bbbbbb", "j"), ("cccccc", "k")):
        state.add_worker(worker_id, "r1", key, key.upper(), [], "person", None)
    state.execute("UPDATE workers SET status = 'idle', variant = NULL")  # as vahtovik kept it before the variants
    for worker_id, status in (("d4e5f6", "waiting"), ("aaaaaa", "maintenance"), ("bbbbbb", "failed"),
                              ("cccccc", "failed")):
        state.execute("UPDATE workers SET status = ? WHERE id = ?", status, worker_id)
    state.add_artifact("bbbbbb", "a1", "p1", "src", "A1", "", "poller:p1", "new", "a1.json")  # a try is left
    state.set_meta("schema", "2")
    state.close()
    updated = State(path)
    assert [(updated.worker(i)["status"], updated.worker(i)["variant"])
            for i in ("a1b2c3", "d4e5f6", "aaaaaa", "bbbbbb", "cccccc")] == [
        ("finished", "idle"), ("blocked", None), ("failed", None), ("scheduled", "retrying"), ("failed", None)]
    again = State(path)
    assert again.get_meta("schema") == SCHEMA_VERSION
    again.execute("UPDATE workers SET status = 'idle', variant = NULL")
    again.close()
    assert State(path).worker("a1b2c3")["status"] == "idle"  # the updates ran once: they do not run again


def test_other_processes_see_a_turns_end_all_at_once(project):
    _cfg, state, row = _setup(project)
    other = State(project.load()[0].db_path)  # as a run in another process
    state.set_status(row["id"], "running")
    with state.transaction():
        state.set_status(row["id"], "finished")
        assert other.worker(row["id"])["status"] == "running"
    assert other.worker(row["id"])["status"] == "finished"
    with pytest.raises(ValueError), state.transaction():
        state.set_status(row["id"], "failed")
        raise ValueError
    assert other.worker(row["id"])["status"] == "finished"
