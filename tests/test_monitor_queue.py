import re
import time

from conftest import artifact, monitor_answer, turn_answer, until, work_log

from vahtovik import cli, journal, monitor_queue
from vahtovik.tmux import Tmux
from vahtovik.util import file_lock


def _lines(project) -> list[tuple[str, str]]:
    """(who, message) for each journal line."""
    path = project.root / "data/journal.log"
    return [(line[20:39].strip(), line[40:]) for line in path.read_text().splitlines()] if path.exists() else []


def _slow(seconds: float, *items: dict) -> dict:
    """A monitoring session that takes a while."""
    return {**monitor_answer(*items), "actions": [{"run": ["sleep", str(seconds)]}]}


def test_a_run_queues_the_due_sources_and_ends_while_the_queue_process_monitors_them(project, monkeypatch):
    monkeypatch.setattr(monitor_queue, "DETACH", True)
    project.queue(monitor_answer(artifact("a1", "g")), _slow(4), turn_answer([work_log()]))
    started = time.monotonic()
    assert cli.main(["run"]) == 0
    assert time.monotonic() - started < 3  # src-b alone takes 4 seconds
    messages = [m for _, m in _lines(project)]
    assert messages[-1].startswith("Finished run in ") and ": 2 sources queued for monitoring, 0 worker turns" \
        in messages[-1]
    assert any(m.startswith("Started the monitoring queue queue-") for m in messages)

    time.sleep(1.1)  # a run's id is its start time, to the second
    until(lambda: any("Finished monitoring" in m for _, m in _lines(project)))  # src-a
    assert cli.main(["run"]) == 0  # src-b is still in the queue: the run neither adds it nor starts a process
    assert _lines(project)[-1][1].startswith("Nothing due: the monitoring queue monitors p1/src-b")

    until(lambda: any(m.startswith("Finished the monitoring queue") for _, m in _lines(project)), timeout=20)
    cfg, state, _ = project.load()
    row = state.active_worker("r1", "g")
    turn = state.latest_turn(row["id"])
    assert turn is not None and turn["run_id"].startswith("queue-")  # the queue started it at once
    whos = {who for who, m in _lines(project) if "monitoring" in m and "queue" not in m}
    assert len(whos) == 1 and whos.pop().startswith("queue-")
    assert state.queued() == [] and not monitor_queue.alive(cfg)
    assert state.source_last_run("p1", "src-a") and state.source_last_run("p1", "src-b")
    until(lambda: not any(w for w in Tmux(cfg)._run("list-windows", "-a", "-F", "#{window_name}",
                                                     check=False).stdout.split() if w == monitor_queue.WINDOW))


def test_the_queue_monitors_several_sources_at_once(project):
    project.config(lambda d: d["claude"].update(parallel_monitoring=2))
    project.queue(_slow(1.5), _slow(1.5))
    started = time.monotonic()
    assert cli.main(["run"]) == 0
    assert time.monotonic() - started < 2.9
    _cfg, state, _ = project.load()
    assert state.source_last_run("p1", "src-a") and state.source_last_run("p1", "src-b")


def test_the_sources_of_a_stopped_queue_process_wait_for_the_next_one(project):
    cfg, state, _ = project.load()
    for source in ("src-a", "src-b"):
        state.set_source_run("p1", source)  # not due by their schedules
    state.queue_add("p1", "src-a")
    state.queue_started("p1", "src-a")  # its process was stopped while it monitored the source
    project.queue(monitor_answer())
    assert cli.main(["run"]) == 0
    assert [m for _, m in _lines(project)][0] == "Started run: the monitoring queue"
    assert state.queued() == [] and len(project.calls()) == 1


def test_a_source_that_left_the_configuration_leaves_the_queue(project):
    cfg, state, _ = project.load()
    for source in ("src-a", "src-b"):
        state.set_source_run("p1", source)
    state.queue_add("p1", "gone")
    assert monitor_queue.waiting(cfg, state) == [] and state.queued() == []


def test_a_stage_run_queues_the_sources_without_moving_their_schedules(project):
    project.queue(monitor_answer(), monitor_answer())
    assert cli.main(["run", "--stage", "monitor"]) == 0
    _cfg, state, _ = project.load()
    assert len(project.calls()) == 2 and state.source_last_run("p1", "src-a") is None


def test_the_queue_process_writes_its_own_id_in_the_journal():
    assert journal.who_from_env({"VAHTOVIK_RUN": "queue-261217-140312"}) == "queue-261217-140312"
    assert journal.who_from_env({"VAHTOVIK_RUN": "20261217-140312"}) == "run 20261217-140312"
    assert len(monitor_queue.new_id()) == journal.WHO_WIDTH


def test_status_shows_what_the_queue_holds(project, capsys):
    cfg, state, _ = project.load()
    assert cli.main(["status"]) == 0
    assert "monitoring queue: empty" in capsys.readouterr().out
    for source in ("src-a", "src-b"):
        state.queue_add("p1", source)
    state.queue_started("p1", "src-a")
    with file_lock(monitor_queue.lock_path(cfg)):  # its process works
        assert cli.main(["status", "-v"]) == 0
        assert re.search(r"monitoring queue: monitors p1/src-a \(\ds\) and has 1 source waiting: p1/src-b\n",
                         capsys.readouterr().out)
    assert cli.main(["status"]) == 0
    assert ("monitoring queue: has 2 sources waiting: p1/src-a, p1/src-b, and no process works on it now"
            in capsys.readouterr().out)
