import re
import time

from conftest import artifact, monitor_answer, report_action, turn_answer, until, work_log

from vahtovik import cli, journal, watchdog
from vahtovik.stages import worker_turn
from vahtovik.tmux import Tmux
from vahtovik.util import file_lock


def _entries(project) -> list[tuple[str, str]]:
    """(who, message) for each journal line."""
    lines = (project.root / "data/journal.log").read_text().splitlines()
    return [(line[20:39].strip(), line[40:]) for line in lines]


def test_run_writes_one_line_per_key_event(project):
    project.queue(monitor_answer(artifact("a1", "g")), monitor_answer(),
                  turn_answer([work_log(), report_action("Hi.")], importance="high"))
    assert cli.main(["run", "--force"]) == 0
    until(lambda: ": Status finished" in (project.root / "data/journal.log").read_text())  # the turn goes on
    entries = _entries(project)
    messages = [m for _, m in entries]
    _cfg, state, _ = project.load()
    name = f"r1/{state.active_worker('r1', 'g')['id']}-g"
    assert len({who for who, _ in entries}) == 1 and entries[0][0].startswith("run ")  # the agent's lines too
    assert messages[0] == "Started run: p1 (forced)"
    assert "p1/src-a: Started monitoring (rss)" in messages
    assert f'{name}: Created worker "G", spawned by poller p1' in messages
    assert "p1/src-a: Finished monitoring in 0s: 1 found, 1 new, $0.01" in messages
    assert f"{name}: Status finished, importance high: All good." in messages
    started = rf"{name}: Started turn: 1 artifact, new session \w{{8}}, Claude account main, tmux window @\d+"
    assert any(re.fullmatch(started, m)
               for m in messages)
    assert any(re.fullmatch(r"Finished run in \ds: 1 new artifact, 1 worker turn started, \$0.02", m) for m in messages)


def test_run_with_nothing_due_writes_one_line(project):
    project.queue(monitor_answer(), monitor_answer())
    cli.main(["run"])
    before = len(_entries(project))
    cli.main(["run"])
    entries = _entries(project)
    assert len(entries) == before + 1 and entries[-1][1] in ("Nothing due: p1 in 59m59s", "Nothing due: p1 in 1h00m")


def test_turns_held_back_start_at_the_next_run_though_no_poller_is_due(project):
    project.config(lambda data: data["claude"].update(parallel_turns=1))
    project.queue(monitor_answer(artifact("a1", "g"), artifact("a2", "h")), monitor_answer(),
                  turn_answer([work_log()]), turn_answer([work_log()]))
    cli.main(["run"])
    _cfg, state, _ = project.load()
    until(lambda: state.working_turns() == 0)
    assert len(state.pending_workers(worker_turn.MAX_ATTEMPTS)) == 1
    time.sleep(1.1)  # a run's id is its start time, to the second
    cli.main(["run"])
    until(lambda: state.pending_workers(worker_turn.MAX_ATTEMPTS) == [])
    messages = [m for _, m in _entries(project)]
    assert ("Held back 1 worker turn for a later run: already as many work as claude.parallel_turns (1) allows"
            in messages)
    assert "Started run: worker turns" in messages
    assert len([m for m in messages if m.startswith("p1/src-a: Started monitoring")]) == 1


def test_run_whose_workers_cannot_start_writes_nothing_due(project):
    project.queue(monitor_answer(artifact("a1", "g")), monitor_answer(), {"mode": "interactive", "hang": True})
    cli.main(["run"])
    until(lambda: project.hook_answers("UserPromptSubmit"))  # the turn works in its window
    before = len(_entries(project))
    time.sleep(1.1)  # a run's id is its start time, to the second
    cli.main(["run"])
    entries = _entries(project)
    assert entries[-1][1].startswith("Nothing due: p1 in ")
    assert not any(m.startswith("Started run") for _, m in entries[before:])


def test_overlapping_run_is_skipped_and_names_the_running_one(project, monkeypatch):
    now = float(int(time.time()))  # a whole second, as the lock file has it
    monkeypatch.setattr(time, "time", lambda: now)  # no time passes before the run reads the lock
    with file_lock(project.root / "data/.run.lock") as handle:
        handle.write(f"20261020-140312 {now - 47 * 60:.0f}\n")
        handle.flush()
        assert cli.main(["run", "--force"]) == 0
    assert _entries(project)[-1][1] == "Skipped run: run 20261020-140312 has been going for 47m00s"
    assert project.calls() == []


def test_run_writes_its_id_into_the_lock(project):
    project.queue(monitor_answer(), monitor_answer())
    cli.main(["run"])
    run_id, _ = (project.root / "data/.run.lock").read_text().split()
    assert _entries(project)[-1][0] == f"run {run_id}"


def test_failures_are_logged_with_the_attempt(project):
    project.queue(monitor_answer(artifact("a1", "g")), {"mode": "print", "exit": 1},
                  {"mode": "interactive", "actions": [work_log()]})
    cli.main(["run", "--force"])
    cfg, state, _ = project.load()
    until(lambda: state.active_worker("r1", "g")["variant"] == "retrying")
    watchdog.tick(cfg, state, Tmux(cfg))  # the next run's start ends the turn
    messages = [m for _, m in _entries(project)]
    name = f"r1/{state.active_worker('r1', 'g')['id']}-g"
    assert any(m.startswith("p1/src-b: Failed monitoring after") for m in messages)
    assert any(re.fullmatch(rf"{name}: Failed turn after \ds \(attempt 1 of 3\): "
                            r"the agent stopped 4 times without running `vahtovik turn`", m) for m in messages)
    assert any(m.endswith(": 1 new artifact, 1 worker turn started, $0.01") for m in messages)


def test_read_filters_and_follows(tmp_path):
    path = tmp_path / "journal.log"
    path.write_text("a one\nb two\na three\na unfinished")
    assert list(journal.read(path, 0, "a ")) == ["a one", "a three"]
    assert list(journal.read(path, 1)) == ["a three"]
    lines = journal.read(path, 1, follow=True, poll=0.01)
    assert next(lines) == "a three"
    with path.open("a") as handle:
        handle.write(" line\nb four\n")
    assert next(lines) == "a unfinished line"
    assert next(lines) == "b four"


def test_a_limited_channels_agent_reads_only_the_lines_about_its_roles_and_its_channel(project, monkeypatch, capsys):
    lines = [f"2026-10-17 14:03:40 {who:<19} {message}" for who, message in [
        ("run 20261017-140312", "Started run: messages in chat, p1"), ("run 20261017-140312", "r1/a3f9c2-g: Started"),
        ("run 20261017-140312", "r2/b4e0d3-g: Started"), ("manual", "r1: Saved entry 1"),
        ("manual", "r10/c5f1e4-g: Started"), ("run 20261017-140312", "chat: Received 1 message"),
        ("run 20261017-140312", "other: Received 1 message")]]
    path = project.root / "data/journal.log"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")
    assert [line[40:] for line in journal.read(path, about=["r1", "chat"])] == [
        "r1/a3f9c2-g: Started", "r1: Saved entry 1", "chat: Received 1 message"]
    assert len(list(journal.read(path))) == 7
    monkeypatch.setenv("VAHTOVIK_ROLES", "r1")
    monkeypatch.setenv("VAHTOVIK_CHANNEL", "chat")
    assert cli.main(["log", "Started"]) == 0
    assert [line[40:] for line in capsys.readouterr().out.splitlines()] == ["r1/a3f9c2-g: Started"]
