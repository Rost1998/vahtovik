import os
import subprocess
from datetime import datetime, timedelta, timezone

import pytest
from conftest import _script, artifact, give, run_turns, turn_answer, work_log

from vahtovik import delivery, watchdog
from vahtovik.tmux import Tmux, Window
from vahtovik.util import utc_iso


def _setup(project, notices=("log",), notify_every="6h", **blocked):
    """`blocked`: notify_blocked_after and notify_blocked_every; by default a blocked worker's notice comes at once."""
    settings = {"notify_every": notify_every, "notify_blocked_after": 0, **blocked}
    project.config(lambda data: data.update(notices=list(notices), watchdog=settings))
    cfg, state = give(project, artifact("a1", "g"))
    return cfg, state, Tmux(cfg), state.active_worker("r1", "g")


def _turn(project, *answers):
    project.queue(*answers)
    cfg, state, claude = project.load()
    run_turns(cfg, state, claude, Tmux(cfg))


def _notices(state):
    return state.rows("SELECT * FROM deliveries WHERE origin = 'notice' ORDER BY id")


def _age(state, column, hours):
    state.execute(f"UPDATE workers SET {column} = ?", utc_iso(datetime.now(timezone.utc) - timedelta(hours=hours)))


def test_blocked_gets_a_notice_with_the_questions_a_day_later_that_repeats(project):
    """The worker reports its questions itself, so the watchdog's notice is a reminder."""
    project.config(lambda data: data.update(notices=["log"], watchdog={"notify_every": "6h"}))  # the default times
    cfg, state = give(project, artifact("a1", "g"))
    tmux, row = Tmux(cfg), state.active_worker("r1", "g")
    name = f"{row['id']}-g"
    _turn(project, turn_answer([work_log()], status="blocked", questions=("Upgrade <now>?", "Who pays?")))
    watchdog.tick(cfg, state, tmux)
    _age(state, "status_at", 23)
    watchdog.tick(cfg, state, tmux)
    assert _notices(state) == []  # not in the first 24 hours
    _age(state, "status_at", 25)
    watchdog.tick(cfg, state, tmux)
    notice, = _notices(state)
    assert notice["status"] == "sent" and notice["subject"] == "WATCHDOG: Blocked: G"
    assert notice["body"] == (f"{name} is blocked and waits for your answer:\n- Upgrade <now>?\n- Who pays?\n\n"
                              f"Open its session: vahtovik open {name}")
    assert notice["about"] == row["id"] and "WATCHDOG: Blocked: G" in (
        cfg.root / "data/outbox.md").read_text()
    _age(state, "notified_at", 23)  # notify_every, 6 hours, is for failed workers
    watchdog.tick(cfg, state, tmux)
    assert len(_notices(state)) == 1  # not again before notify_blocked_every
    _age(state, "notified_at", 25)
    watchdog.tick(cfg, state, tmux)
    assert len(_notices(state)) == 2


def test_blocked_notice_times_can_be_changed(project):
    cfg, state, tmux, _row = _setup(project, notify_blocked_after="2h", notify_blocked_every="3h")
    _turn(project, turn_answer([work_log()], status="blocked", questions=("Why?",)))
    for column, hours, count in (("status_at", 1, 0), ("status_at", 3, 1), ("notified_at", 2, 1), ("notified_at", 4, 2)):
        _age(state, column, hours)
        watchdog.tick(cfg, state, tmux)
        assert len(_notices(state)) == count


def test_a_new_question_starts_the_wait_for_the_notice_again(project):
    cfg, state, tmux, row = _setup(project, notify_blocked_after="24h")
    _turn(project, turn_answer([work_log()], status="blocked", questions=("Why?",)))
    _age(state, "status_at", 25)
    watchdog.tick(cfg, state, tmux)
    assert len(_notices(state)) == 1
    state.set_status(row["id"], "blocked", None, ["And when?"])  # it asked again, and reported that itself
    watchdog.tick(cfg, state, tmux)
    assert len(_notices(state)) == 1


@pytest.mark.parametrize("status", ["blocked", "failed"])
def test_notices_do_not_repeat_when_their_interval_is_zero(project, status):
    cfg, state, tmux, row = _setup(project, notify_every=0, notify_blocked_every=0)
    state.set_status(row["id"], status, "Stuck.", ["Why?"])
    watchdog.tick(cfg, state, tmux)
    _age(state, "notified_at", 100)
    watchdog.tick(cfg, state, tmux)
    assert len(_notices(state)) == 1


def test_no_notice_while_a_person_looks_at_the_window(project, monkeypatch):
    cfg, state, tmux, row = _setup(project)
    _turn(project, turn_answer([work_log()], status="blocked", questions=("Why?",)))
    monkeypatch.setattr(Tmux, "windows", lambda self: [Window("@9", row["id"], 1)])
    watchdog.notify(cfg, state, tmux)
    assert _notices(state) == []


def test_failed_worker_gets_a_notice_only_when_retries_are_over(project):
    cfg, state, tmux, _row = _setup(project)
    for attempt in range(3):
        _turn(project, {"actions": [work_log()]})
        watchdog.tick(cfg, state, tmux)
        assert len(_notices(state)) == (1 if attempt == 2 else 0)
    notice = _notices(state)[0]
    assert notice["subject"] == "WATCHDOG: Failed: G"
    assert ("vahtovik leaves it alone until you act: the agent stopped 4 times without running `vahtovik turn`"
            in notice["body"])


def test_failed_gets_a_notice_and_a_new_status_period_notifies_again(project):
    cfg, state, tmux, row = _setup(project, notices=("log", "other"))
    state.set_status(row["id"], "failed", "Claude Code asks to log in again")
    watchdog.tick(cfg, state, tmux)
    notices = _notices(state)
    assert [n["channel"] for n in notices] == ["log", "other"]
    assert notices[0]["body"].startswith(f"{row['id']}-g failed, and vahtovik leaves it alone until you act: Claude "
                                         "Code asks to log in again")
    state.set_status(row["id"], "failed", "the usage limit is reached")
    watchdog.tick(cfg, state, tmux)
    assert len(_notices(state)) == 4


def test_without_notice_channels_the_journal_says_so(project, caplog):
    cfg, state, tmux, row = _setup(project, notices=())
    state.set_status(row["id"], "failed", "Stuck.")
    watchdog.tick(cfg, state, tmux)
    assert _notices(state) == []
    assert any("Skipped notice \"WATCHDOG: Failed: G\": no channel" in m for m in caplog.messages)


def test_a_notice_names_its_worker_to_the_send_script(project, monkeypatch):
    """A skill that keeps a place per worker, such as a thread of its reports, can send the worker's notices there:
    vahtovik names the worker of a notice in VAHTOVIK_ABOUT, and no worker for its other messages."""
    seen = project.root / "seen.txt"
    skill = project.root / "knowledge/skills/threads"
    _script(skill / "send", "#!/bin/sh\ncat >/dev/null\n"
                            f'echo "$VAHTOVIK_SUBJECT|$VAHTOVIK_ABOUT|$VAHTOVIK_WORKER_NAME" >> {seen}\n')
    (skill / "SKILL.md").write_text("---\nname: threads\ndescription: a thread per worker\n---\nAny text.\n")
    project.config(lambda data: data["channels"].update(threads={"skill": "threads"}))
    cfg, state, tmux, row = _setup(project, notices=("threads",))
    _turn(project, turn_answer([work_log()], status="blocked", questions=("Why?",)))
    monkeypatch.setenv("VAHTOVIK_ABOUT", "from-the-environment")  # never passed on
    watchdog.tick(cfg, state, tmux)
    delivery.notice(cfg, state, "threads", "Claude usage", "The 5-hour limit is at 91%.")
    delivery.reply(cfg, state, "threads", "", "An answer.", reply_to="m1")
    assert seen.read_text().splitlines() == [
        f"WATCHDOG: Blocked: G|{row['id']}-g|", "Claude usage||", "||"]


def test_telegram_escapes_plain_notices(project):
    send = project.root / "knowledge/skills/telegram/send"
    env = {**os.environ, "TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "1", "VAHTOVIK_DRY_RUN": "1",
           "VAHTOVIK_SUBJECT": "S"}
    plain = subprocess.run([send], input="a <b> & c", text=True, capture_output=True, env={**env, "VAHTOVIK_PLAIN": "1"})
    marked = subprocess.run([send], input="a <b>x</b>", text=True, capture_output=True, env=env)
    assert "a &lt;b&gt; &amp; c" in plain.stderr and "a <b>x</b>" in marked.stderr
