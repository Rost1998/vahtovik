"""The person's own statuses: `statuses` in vahtovik.yaml (config.Status, statuses.py)."""

import json
from datetime import timedelta

import pytest
from conftest import artifact, give, run_turns, turn_answer, work_log, worker

from vahtovik import board, cli, gui, operations, watchdog, worker_status, workers
from vahtovik import config as config_mod
from vahtovik.config import ConfigError
from vahtovik.tmux import Tmux

IN_REVIEW = {"like": "blocked", "when": "You opened a merge request and wait for a person's review.",
             "reason": "required", "questions": "optional", "group": "needs a person", "color": "#AA22CC"}
PARKED = {"like": "finished", "when": "The work waits for the next release.", "group": "parked"}
POLLING = {"like": "scheduled", "when": "You wait for an outside service.", "roles": ["r1"],
           "notify": {"after": 0}}


def _statuses(project, **statuses) -> None:
    project.config(lambda data: data.update(statuses=statuses))


def test_statuses_load_in_the_files_order_with_their_settings(project):
    _statuses(project, **{"in-review": IN_REVIEW, "parked": PARKED, "polling": POLLING})
    cfg = config_mod.load(project.root)
    assert list(cfg.statuses) == ["in-review", "parked", "polling"]
    review, parked, polling = cfg.statuses.values()
    assert (review.like, review.reason_required, review.questions_required, review.color) == (
        "blocked", True, False, "#aa22cc")
    assert (parked.like, parked.group, parked.reason_required, parked.roles, parked.notify) == (
        "finished", "parked", False, None, None)
    assert (polling.roles, polling.notify) == (["r1"], (timedelta(0), timedelta(0)))
    assert [s.name for s in cfg.statuses_for("r1")] == ["in-review", "parked", "polling"]


@pytest.mark.parametrize("name, settings, error", [
    ("In-Review", IN_REVIEW, "lowercase letters and digits"),
    ("waiting", IN_REVIEW, "`waiting` is a name of vahtovik's own"),
    ("retrying", IN_REVIEW, "`retrying` is a name of vahtovik's own"),
    ("x", {**IN_REVIEW, "like": "background"}, "like must be one of finished, scheduled, blocked"),
    ("x", {"like": "finished"}, "when must say when a worker ends a turn with it"),
    ("x", {**PARKED, "questions": "optional"}, "questions is only for a status like blocked"),
    ("x", {**IN_REVIEW, "color": "purple"}, "color must be a colour such as"),
    ("x", {**IN_REVIEW, "roles": ["nobody"]}, "roles: unknown role nobody"),
    ("x", {**IN_REVIEW, "colour": "#000000"}, "unknown setting colour"),
    ("x", {**IN_REVIEW, "notify": {"after": "soon"}}, "notify.after: bad interval"),
])
def test_a_bad_status_is_a_config_error(project, name, settings, error):
    _statuses(project, **{name: settings})
    with pytest.raises(ConfigError, match=error):
        config_mod.load(project.root)


def test_a_worker_ends_a_turn_with_a_status_of_the_installation(project, monkeypatch, capsys):
    _statuses(project, **{"in-review": IN_REVIEW, "parked": PARKED, "polling": POLLING})
    cfg, state, _ = project.load()
    row = worker(cfg, state)
    monkeypatch.setenv("VAHTOVIK_WORKER", row["id"])
    assert cli.main(["turn", "in-review"]) == 2
    assert 'in-review needs --reason "<in a few words: what you wait for>"' in capsys.readouterr().err
    assert cli.main(["turn", "in-review", "--reason", "waiting for the review of !42"]) == 0  # no question needed
    assert capsys.readouterr().out == "recorded: status in-review\n"
    row = state.worker(row["id"])
    assert (row["status"], row["variant"], row["status_reason"]) == ("blocked", "in-review",
                                                                     "waiting for the review of !42")
    cli.main(["worker", "list", "--status", "in-review"])
    assert "in-review (waiting for the review of !42) · spawned by" in capsys.readouterr().out  # no "0 questions"
    assert cli.main(["turn", "polling", "--after", "2h", "--reason", "the service is down"]) == 0
    row = state.worker(row["id"])
    assert (row["status"], row["variant"], row["scheduled_reason"]) == ("scheduled", "polling", "the service is down")
    assert cli.main(["turn", "parked", "--question", "Why?"]) == 2
    assert "parked takes no questions" in capsys.readouterr().err
    assert cli.main(["turn", "parked"]) == 0
    row = state.worker(row["id"])
    assert (row["status"], row["variant"], row["scheduled_at"]) == ("finished", "parked", None)
    assert cli.main(["turn", "running"]) == 2
    assert ("unknown status 'running'; give finished, scheduled, blocked, background, in-review, parked or polling"
            in capsys.readouterr().err)


def test_a_status_for_some_roles_only(project, monkeypatch, capsys):
    project.role("r2")
    _statuses(project, polling={**POLLING, "roles": ["r2"]})
    cfg, state, _ = project.load()
    row = worker(cfg, state)
    monkeypatch.setenv("VAHTOVIK_WORKER", row["id"])
    assert cli.main(["turn", "polling", "--after", "1h", "--reason", "down"]) == 2
    assert ("`polling` is not for workers of the role r1; give finished, scheduled, blocked or background"
            in capsys.readouterr().err)
    workers.prepare(cfg, state, row)
    assert "polling" not in (workers.folder(cfg, row) / "CLAUDE.md").read_text()


def test_claude_md_lists_the_statuses_and_a_change_reaches_the_next_turn(project):
    _statuses(project, **{"in-review": IN_REVIEW})
    project.queue(turn_answer([work_log()]))
    cfg, state = give(project, artifact("a1", "g"))
    claude = project.load()[2]
    run_turns(cfg, state, claude, Tmux(cfg))
    row = state.active_worker("r1", "g")
    text = (workers.folder(cfg, row) / "CLAUDE.md").read_text()
    assert ('- `vahtovik turn in-review [--question "<question>" ...] --reason "<what you wait for>"`: like '
            "`blocked`. When: You opened a merge request and wait for a person's review.") in text
    assert "\n\nUse `finished`, `scheduled`, `blocked` or a status of your installation only when" in text
    _statuses(project, **{"in-review": {**IN_REVIEW, "when": "You wait for a review."}})
    project.queue(turn_answer([work_log()]))
    cfg, state = give(project, artifact("a2", "g"))
    watchdog.check(cfg, state, Tmux(cfg), claude, "run1")  # as a run starts: the done window closes
    run_turns(cfg, state, claude, Tmux(cfg), "run2")
    assert workers.STATUSES_CHANGED in project.calls()[-1]["prompt"]


def test_claude_md_shows_each_status_with_the_flags_of_its_like(project):
    _statuses(project, **{"in-review": IN_REVIEW, "parked": PARKED, "polling": POLLING,
                          "asks": {"like": "blocked", "when": "You need a decision."}})
    text = workers.statuses_text(config_mod.load(project.root), "r1")
    assert text.strip().splitlines()[2:] == [  # in the order of the file, which the test writes sorted
        '- `vahtovik turn asks --question "<question>" [--reason "<what you wait for>"]`: like `blocked`. When: You '
        "need a decision.",
        '- `vahtovik turn in-review [--question "<question>" ...] --reason "<what you wait for>"`: like `blocked`. '
        "When: You opened a merge request and wait for a person's review.",
        '- `vahtovik turn parked [--reason "<what you wait for>"]`: like `finished`. When: The work waits for the '
        "next release.",
        '- `vahtovik turn polling --after <6h, 1d, ...> --reason "<what you wait for>"`, or `--at <HH:MM, or '
        "YYYY-MM-DD HH:MM>` instead of `--after`: like `scheduled`. When: You wait for an outside service.",
    ]


def test_without_statuses_claude_md_has_no_list(project):
    cfg, state, _ = project.load()
    row = worker(cfg, state)
    workers.prepare(cfg, state, row)
    text = (workers.folder(cfg, row) / "CLAUDE.md").read_text()
    assert "statuses of its own" not in text and "commands above.\n\nUse `finished`" in text


def test_the_board_shows_them_in_their_groups_and_colours(project):
    _statuses(project, **{"in-review": IN_REVIEW, "parked": PARKED, "polling": POLLING})
    cfg, state, _ = project.load()
    rows = {key: worker(cfg, state, key) for key in ("review", "park", "poll", "done")}
    worker_status.declare(cfg, state, rows["review"], "in-review", reason="waiting for the review of !42")
    worker_status.declare(cfg, state, rows["park"], "parked", reason="until 2.0")
    worker_status.declare(cfg, state, rows["poll"], "polling", after=timedelta(hours=2), reason="down")
    worker_status.declare(cfg, state, rows["done"], "finished")
    the_board = board.Board(cfg)
    assert [title for title, _ in the_board.groups] == [
        "needs a person", "running · background", "scheduled", "finished", "parked"]
    assert the_board.order.index("in-review") < the_board.order.index("running")
    snapshot = the_board.snapshot()
    found = {w.name.split("-", 1)[1]: (g.title, w) for g in snapshot.groups for w in g.workers}
    assert found["review"][0] == "needs a person" and found["review"][1].style == "bold #aa22cc"
    assert found["review"][1].doing == "waiting for the review of !42"
    assert found["park"][0] == "parked" and found["park"][1].style == "bold #3fb950"  # the colour of `finished`
    assert found["park"][1].doing == "until 2.0" and found["park"][1].when == "parked"
    assert found["poll"][0] == "scheduled" and found["poll"][1].when == "polling · in 2h"
    assert found["done"][0] == "finished"


def test_the_web_page_shows_them_in_their_rows_and_colours(project):
    _statuses(project, **{"in-review": IN_REVIEW, "parked": PARKED})
    cfg, state, _ = project.load()
    review, park, done = (worker(cfg, state, key) for key in ("review", "park", "done"))
    worker_status.declare(cfg, state, review, "in-review", reason="waiting for the review of !42")
    worker_status.declare(cfg, state, park, "parked")
    worker_status.declare(cfg, state, done, "finished")
    page = gui.page(cfg, state)
    assert page.index("<h2>blocked · failed · idle</h2>") < page.index("<h2>finished</h2>") \
        < page.index("<h2>parked</h2>")
    assert '<span class="st s-blocked" style="color:#aa22cc">in-review</span>' in page
    assert '<span class="st s-finished">parked</span>' in page


def test_a_status_of_its_own_sends_its_notices(project):
    _statuses(project, **{"in-review": {**IN_REVIEW, "notify": {"after": "1h", "every": 0}}, "polling": POLLING})
    cfg, state, _ = project.load()
    review, poll = worker(cfg, state, "review"), worker(cfg, state, "poll")
    worker_status.declare(cfg, state, review, "in-review", reason="waiting for the review of !42")
    worker_status.declare(cfg, state, poll, "polling", after=timedelta(hours=2), reason="the service is down")
    tmux = Tmux(cfg)
    watchdog.notify(cfg, state, tmux)
    notices = state.rows("SELECT * FROM deliveries WHERE origin = 'notice'")
    assert [n["subject"] for n in notices] == ["WATCHDOG: Polling: Poll"]  # at once; in-review after an hour
    assert notices[0]["body"].startswith(f"{workers.name(poll)} is polling: the service is down\n\n`polling` "
                                         "means: You wait for an outside service.")
    state.execute("UPDATE workers SET status_at = '2000-01-01T00:00:00+00:00' WHERE id = ?", review["id"])
    watchdog.notify(cfg, state, tmux)
    watchdog.notify(cfg, state, tmux)  # every: 0, so not again
    subjects = [n["subject"] for n in state.rows("SELECT * FROM deliveries WHERE origin = 'notice'")]
    assert subjects == ["WATCHDOG: Polling: Poll", "WATCHDOG: In-review: Review"]


def test_watchers_hear_the_status_and_what_it_means(project):
    _statuses(project, **{"in-review": IN_REVIEW})
    cfg, state, _ = project.load()
    lead, child = worker(cfg, state, "lead"), worker(cfg, state, "child")
    state.add_watch(lead["id"], child["id"])
    worker_status.declare(cfg, state, child, "in-review", reason="waiting for the review of !42")
    text = state.pending_messages(lead["id"], 3)[0]["text"]
    assert "which you watch, is in-review now." in text
    assert ("`in-review` is a status of this installation that works like `blocked`: You opened a merge request and "
            "wait for a person's review.") in text


def test_a_status_that_is_gone_shows_as_its_like_and_check_names_it(project, capsys):
    _statuses(project, **{"in-review": IN_REVIEW})
    cfg, state, _ = project.load()
    row = worker(cfg, state)
    worker_status.declare(cfg, state, row, "in-review", reason="waiting for the review of !42")
    _statuses(project)
    cfg, state, _ = project.load()
    found, = [w for g in board.Board(cfg).snapshot().groups for w in g.workers]
    assert (found.status, found.style) == ("in-review", "bold #d9a21b")  # the colour of `blocked`
    cli.main(["check"])
    assert (f"note: worker {workers.name(row)} is `in-review`, a status that `statuses` in vahtovik.yaml no longer "
            "has: it works like `blocked` until it ends its next turn") in capsys.readouterr().out
    assert json.loads(json.dumps(gui._worker_json(cfg, state, state.worker(row["id"]))))["variant"] == "in-review"


def test_tell_and_artifact_add_say_that_a_failed_worker_waits_for_a_person(project):
    cfg, state, _ = project.load()
    row, other = worker(cfg, state), worker(cfg, state, "other")
    state.set_status(row["id"], "failed", "a screen that is not on the known list")
    item = json.dumps([{"id": "x1", "title": "X1", "url": "https://example.com/x1", "summary": "S."}])
    assert operations.add_artifacts(cfg, state, [row["id"]], item, env={}) == [
        f"added: x1 in {workers.name(row)}, for its next turn: it is failed, and waits until a person's message "
        "releases it (vahtovik tell)"]
    tmux = Tmux(cfg)
    assert operations.tell(cfg, state, tmux, [row["id"]], "Hi.", env={"VAHTOVIK_WORKER": other["id"]}) == [
        f"{workers.name(row)}: queued: it is failed, and waits until a person's message releases it"]
    assert operations.tell(cfg, state, tmux, [row["id"]], "Go on.", env={}) == [
        f"{workers.name(row)}: queued: it is failed, and your message releases it: it gets a turn at the next run, "
        "with all that waited"]

