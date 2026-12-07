import json
import shutil
import time
from datetime import datetime, timedelta, timezone

import pytest
from conftest import ROLE, artifact, give, monitor_answer, run_turns, turn_answer, until, work_log

from vahtovik import accounts, cli, usage_limits, watchdog, workers
from vahtovik import config as config_mod
from vahtovik.config import ConfigError
from vahtovik.stages import monitor
from vahtovik.tmux import Tmux
from vahtovik.util import utc_iso
from vahtovik.workers import spec_for


def now() -> datetime:
    return datetime.now(timezone.utc)


def _usage(percent: float, weekly: float = 5, reset: datetime | None = None, **models: float) -> dict:
    """What the usage check of an account answers: its 5-hour limit at `percent`, and the weekly limit of each
    model named, such as Fable=99."""
    week = (now() + timedelta(days=6)).isoformat()
    return {"rate_limits_available": True, "rate_limits": {"limits": [
        {"kind": "session", "percent": percent, "resets_at": (reset or now() + timedelta(hours=3)).isoformat(),
         "scope": None},
        {"kind": "weekly_all", "percent": weekly, "resets_at": week, "scope": None},
        *({"kind": "weekly_scoped", "percent": value, "resets_at": week,
           "scope": {"model": {"id": None, "display_name": label}, "surface": None}}
          for label, value in models.items())]}}


NO_NUMBERS = {"rate_limits_available": False, "rate_limits": None}  # as after the account's login ended


def _checked(project, **percents):
    """Give each named account its usage, add the ones that are new, and check the usage of all now.
    Returns (cfg, state, claude)."""
    for name, percent in percents.items():
        project.account(name, usage=NO_NUMBERS if percent is None else _usage(percent))
    cfg, state, claude = project.load()
    for name in cfg.account_names():
        state.set_meta(f"usage_checked_at:{name}", "")  # due now
    usage_limits.check(cfg, state, claude)
    return cfg, state, claude


def _folder(project, name: str):
    return project.root / "data" / "accounts" / name


@pytest.mark.parametrize("model, families", [
    ("opus", {"opus"}), ("default", {"opus"}), ("fable", {"fable"}), ("sonnet", {"sonnet"}),
    ("Opus[1m]", {"opus"}),  # the suffix is not part of the setting
    ("claude-fable-5-1", {"fable"}),  # a real model that the table lists
    ("claude-fable-5-2", {"fable"}),  # a real model that a setting of the table stands for
    ("opusplan", {"opus", "sonnet"}),  # Opus in plan mode, Sonnet otherwise
])
def test_a_sessions_model_is_its_setting_as_claude_code_resolves_it(project, model, families):
    cfg, state, _ = _checked(project, main=10)
    assert accounts.families(state, "main", model) == families


def test_an_unlisted_model_setting_gets_one_warning_and_every_limit_counts(project, caplog):
    cfg, state, _ = project.load()
    assert accounts.families(state, "main", "opus") is None  # no answer from Claude Code yet
    assert "does not list" not in caplog.text
    project.account("main", usage=_usage(10, weekly=20, Fable=99))
    cfg, state, _ = _checked(project)
    assert accounts.families(state, "main", "best") is None and accounts.families(state, "main", "Best") is None
    assert accounts.families(state, "main", "my-own-model") is None
    assert caplog.text.count("Claude Code does not list the model setting `best` (account main), so vahtovik "
                             "cannot tell which model such sessions use: every limit of an account counts") == 1
    assert caplog.text.count("does not list the model setting") == 2  # one for each setting
    assert accounts.level(cfg, state, "main", "best") == 99


def test_a_limit_of_a_single_model_counts_only_for_sessions_that_use_it(project):
    project.account("main", usage=_usage(10, weekly=20, Fable=99, Premium=60))
    cfg, state, _ = _checked(project)
    assert accounts.level(cfg, state, "main", "fable") == 99
    assert accounts.level(cfg, state, "main", "opus") == 60  # "Premium" names no model family: it counts for all
    assert accounts.level(cfg, state, "main", "opusplan") == 60
    assert accounts.level(cfg, state, "main") == 99  # for people: the fullest limit of all
    project.account("main", usage=_usage(98, weekly=20, Fable=30))
    cfg, state, _ = _checked(project)
    assert accounts.level(cfg, state, "main", "fable") == 98  # the limits for all models count for Fable too


def test_the_old_account_settings_are_config_errors(project):
    project.config(lambda d: d["claude"].update(accounts={"work": {"config_dir": "/x"}}))
    with pytest.raises(ConfigError, match="`claude.accounts` is gone.*vahtovik account add"):
        config_mod.load(project.root)


def test_a_session_runs_in_its_accounts_folder_with_its_token(project, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "the-persons-own-token")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "another")
    cfg, state, claude = project.load()
    project.queue(monitor_answer(), monitor_answer())
    monitor.run(cfg, state, claude, cfg.poller("p1"), "r1", project.tmp / "raw")
    give(project, artifact("a1", "g"))
    project.queue(turn_answer([work_log()]))
    run_turns(cfg, state, claude, Tmux(cfg), run_id="r1")
    calls = project.calls()
    assert len(calls) == 3
    for call in calls:
        assert call["env"]["CLAUDE_CONFIG_DIR"] == str(_folder(project, "main"))
        assert call["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-test-main"
        assert call["env"]["VAHTOVIK_ACCOUNT"] == "main" and "ANTHROPIC_AUTH_TOKEN" not in call["env"]
        excludes = json.loads(call["args"][call["args"].index("--settings") + 1])["claudeMdExcludes"]
        assert str(_folder(project, "main") / "CLAUDE.md") in excludes
    row = state.active_worker("r1", "g")
    # The conversation is in the folder that all accounts share; the account's folder only links to it.
    assert claude.session_file(row["session_id"]).is_relative_to(project.tmp / "claude-home" / "projects")
    record = state.window_record(row["id"])
    assert record["account"] == "main" and record["model"] == "opus"  # what the session in the window runs with


def test_a_worker_resumes_its_conversation_under_another_account(project):
    give(project, artifact("a1", "g"))
    cfg, state, claude = project.load()
    project.queue(turn_answer([work_log()]))
    run_turns(cfg, state, claude, Tmux(cfg), run_id="r1")
    row = state.active_worker("r1", "g")

    cfg, state, claude = _checked(project, main=98, work=10)
    watchdog.check(cfg, state, Tmux(cfg), claude, "r2")  # as at the start of every run: it closes the done window
    give(project, artifact("a2", "g"))
    project.queue(turn_answer([work_log("Again.")]))
    run_turns(cfg, state, claude, Tmux(cfg), run_id="r2")
    call = project.calls()[-1]
    assert call["args"][call["args"].index("--resume") + 1] == row["session_id"]
    assert call["env"]["CLAUDE_CONFIG_DIR"] == str(_folder(project, "work"))
    assert call["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-test-work"
    assert state.active_worker("r1", "g")["session_id"] == row["session_id"]
    assert state.window_record(row["id"])["account"] == "work"
    assert state.latest_turn(row["id"])["ok"] == 1


def test_new_work_stays_on_the_current_account_until_it_reaches_the_line(project, caplog):
    cfg, state, _ = _checked(project, main=50, work=10)
    assert accounts.pick(cfg, state) == "work"  # the one with the most free usage
    cfg, state, _ = _checked(project, main=0, work=96)
    assert accounts.pick(cfg, state) == "work"  # no change without need: a change loses Claude's prompt cache
    cfg, state, _ = _checked(project, main=30, work=97)
    assert accounts.pick(cfg, state) == "main" and accounts.current(state) == "main"
    assert "new sessions use account main now (30%); account work is at 97%" in caplog.text


def _both(project, main: dict, work: dict):
    """Two accounts with these usage answers, checked now. Returns (cfg, state)."""
    project.account("main", usage=main)
    project.account("work", usage=work)
    cfg, state, _ = _checked(project)
    return cfg, state


def test_a_fable_limit_at_the_line_sends_only_fable_sessions_elsewhere(project, caplog):
    cfg, state = _both(project, _usage(10, Fable=98), _usage(20, Fable=30))
    assert accounts.pick(cfg, state, model="opus") == "main"  # for Opus it is the freer one
    assert accounts.pick(cfg, state, model="fable") == "work"
    assert accounts.pick(cfg, state, model="opus") == "main" and accounts.pick(cfg, state, model="sonnet") == "main"
    assert accounts.currents(state) == {"opus": "main", "fable": "work", "sonnet": "main"}
    assert accounts.use_note(state, "main") == "new sessions on opus, sonnet use it"
    assert accounts.use_note(state, "work") == "new sessions on fable use it"

    cfg, state = _both(project, _usage(10, Fable=5), _usage(20, Fable=30))  # the Fable limit of `main` reset
    assert accounts.pick(cfg, state, model="fable") == "work"  # no change without need
    cfg, state = _both(project, _usage(10, Fable=5), _usage(20, Fable=97))
    assert accounts.pick(cfg, state, model="fable") == "main" and accounts.pick(cfg, state, model="opus") == "main"
    assert "new sessions on `fable` use account main now (10%); account work is at 97% for them" in caplog.text


def test_fable_work_waits_when_no_account_has_free_fable_and_opus_work_does_not(project):
    cfg, state = _both(project, _usage(10, Fable=98), _usage(20, Fable=99))
    assert accounts.pick(cfg, state, model="fable") is None
    assert accounts.waits(cfg, state, model="fable") == \
        "every Claude account is at 97% or more for them, or rests after a limit"
    assert accounts.waits(cfg, state, model="opus") is None and accounts.pick(cfg, state, model="opus") == "main"
    assert accounts.pick(cfg, state, reserve=True, model="fable") == "main"  # the reserve is per model too
    cfg, state = _both(project, _usage(10, Fable=100), _usage(20, Fable=100))
    assert accounts.pick(cfg, state, reserve=True, model="fable") is None
    assert accounts.pick(cfg, state, reserve=True, model="opus") == "main"


def test_a_fable_session_also_leaves_at_a_limit_for_all_models(project):
    cfg, state = _both(project, _usage(10, Fable=20), _usage(20, Fable=30))
    assert accounts.pick(cfg, state, model="fable") == "main"
    cfg, state = _both(project, _usage(98, Fable=20), _usage(20, Fable=30))
    assert accounts.pick(cfg, state, model="fable") == "work" and accounts.pick(cfg, state, model="opus") == "work"


def test_nothing_moves_when_vahtovik_starts_to_keep_an_account_per_model_setting(project):
    cfg, state = _both(project, _usage(10), _usage(20))
    state.set_meta(accounts.CURRENT, "work")  # the one account for all sessions, as vahtovik kept it before
    assert accounts.pick(cfg, state, model="opus") == "work"  # not the freer `main`: nothing moves at the update
    assert accounts.currents(state) == {"opus": "work"}


def test_a_fable_worker_waits_while_an_opus_worker_starts_in_the_same_run(project, caplog):
    project.role("r2", ROLE.replace("effort: xhigh", "effort: xhigh\nmodel: fable"))
    project.account("main", usage=_usage(10, Fable=98))
    cfg, state, _ = _checked(project)
    give(project, artifact("a1", "g"))
    fable = workers.create(cfg, state, "r2", "h", "H", "person")
    assert cli.main(["tell", "r2/h", "--message", "Do it."]) == 0
    project.queue(monitor_answer(), monitor_answer(), turn_answer([work_log()]))
    assert cli.main(["run", "--force"]) == 0
    until(lambda: len(project.calls()) == 3)  # two monitoring sessions on Opus, and the Opus worker's turn
    cfg, state, _ = project.load()
    assert state.latest_turn(state.active_worker("r1", "g")["id"]) is not None
    assert state.latest_turn(fable["id"]) is None  # it waits, and is not failed
    assert [m["attempts"] for m in state.pending_messages(fable["id"], 3)] == [0]
    assert "Claude accounts: new work waits for sessions on `fable`: every Claude account is at 97%" in caplog.text
    notice, = [r["body"] for r in state.rows("SELECT body FROM deliveries WHERE subject = 'Claude accounts'")]
    assert notice.splitlines()[:2] == [
        "New work waits for sessions on `fable`: every Claude account is at 97% or more for them, or rests after a "
        "limit.", notice.splitlines()[1]]
    assert notice.splitlines()[1].startswith("- main: the weekly Fable limit is at 98%, resets ")
    assert cli.main(["status"]) == 0

    project.account("main", usage=_usage(10, Fable=40))
    cfg, state, _ = _checked(project)
    watchdog.check(cfg, state, Tmux(cfg), project.load()[2], "r2")  # closes the Opus worker's done window
    project.queue(turn_answer([work_log()]))
    time.sleep(1.1)  # a run's id is its start time, to the second
    assert cli.main(["run", "--stage", "workers"]) == 0
    until(lambda: state.latest_turn(fable["id"]) is not None)
    assert "Claude accounts: new work on `fable` starts again, on account main" in caplog.text


def test_the_highest_priority_among_the_free_accounts_wins(project, caplog):
    cfg, state = _both(project, _usage(10), _usage(60))
    accounts.set_priority(state, "work", 80)
    assert accounts.pick(cfg, state, model="opus") == "work"  # although `main` has more free usage
    cfg, state = _both(project, _usage(10), _usage(97))
    assert accounts.pick(cfg, state, model="opus") == "main"
    assert "new sessions on `opus` use account main now (10%); account work is at 97% for them" in caplog.text
    cfg, state = _both(project, _usage(10), _usage(3))  # the limit of `work` reset
    assert accounts.pick(cfg, state, model="opus") == "work"  # sessions go back to it at once
    assert "new sessions on `opus` use account work now (5%); account main has a lower priority" in caplog.text


def test_accounts_of_the_same_priority_keep_the_current_one(project):
    cfg, state = _both(project, _usage(40), _usage(50))
    for name in ("main", "work"):
        accounts.set_priority(state, name, 70)
    assert accounts.pick(cfg, state, model="opus") == "main"
    cfg, state = _both(project, _usage(60), _usage(5))
    assert accounts.pick(cfg, state, model="opus") == "main"  # no change without need


def test_the_reserve_follows_priority_too(project):
    cfg, state = _both(project, _usage(98), _usage(99))
    assert accounts.pick(cfg, state, reserve=True, model="opus") == "main"  # the lower one
    accounts.set_priority(state, "work", 60)
    assert accounts.pick(cfg, state, reserve=True, model="opus") == "work"


def test_a_muted_account_gets_no_session(project):
    cfg, state = _both(project, _usage(10), _usage(98))
    accounts.set_muted(state, "main", True)
    assert accounts.in_use(cfg, state) == ["work"] and accounts.usable(cfg) == ["main", "work"]
    assert accounts.pick(cfg, state, model="opus") is None  # `work` is past the line, and `main` is muted
    assert accounts.pick(cfg, state, reserve=True, model="opus") == "work"  # the reserve skips it too
    accounts.set_muted(state, "work", True)
    assert accounts.pick(cfg, state, reserve=True, model="opus") is None
    assert accounts.waits(cfg, state, model="opus") == \
        "every Claude account is muted: unmute one with `vahtovik account unmute <name>`"
    accounts.set_muted(state, "main", False)
    assert accounts.pick(cfg, state, model="opus") == "main"


def test_the_last_percents_are_a_reserve_for_vahtoviks_own_sessions(project):
    cfg, state, _ = _checked(project, main=98, work=99)
    assert accounts.pick(cfg, state) is None
    assert accounts.waits(cfg, state) == "every Claude account is at 97% or more, or rests after a limit"
    assert accounts.pick(cfg, state, reserve=True) == "main"  # the lower one
    assert accounts.waits(cfg, state, reserve=True) is None
    cfg, state, _ = _checked(project, main=100, work=100)
    assert accounts.pick(cfg, state, reserve=True) is None
    assert accounts.waits(cfg, state, reserve=True) == "every Claude account is at 100% or more, or rests after a limit"


def test_the_line_is_a_setting(project):
    project.config(lambda d: d.update(usage={"switch_at": 60}))
    cfg, state, _ = _checked(project, main=70, work=59)
    assert accounts.pick(cfg, state) == "work"
    project.config(lambda d: d.update(usage={"switch_at": 101}))
    with pytest.raises(ConfigError, match="usage.switch_at must be a whole percent"):
        config_mod.load(project.root)


def test_an_account_without_fresh_numbers_counts_as_free_until_a_session_hits_the_limit(project):
    cfg, state, _ = _checked(project, main=98, work=None)  # the login of `work` has ended: no numbers
    assert accounts.level(cfg, state, "work") is None and accounts.pick(cfg, state) == "work"
    accounts.hold(state, "work")  # a session on it hit the limit
    assert accounts.pick(cfg, state) is None and accounts.pick(cfg, state, reserve=True) == "main"
    accounts.hold(state, "work", now() - timedelta(minutes=1))  # the rest is over
    assert accounts.pick(cfg, state) == "work"

    cfg, state, _ = _checked(project, main=98, work=99)
    old = json.loads(state.get_meta("usage_last:work"))
    state.set_meta("usage_last:work", json.dumps({**old, "at": utc_iso(now() - timedelta(hours=5))}))
    assert accounts.level(cfg, state, "work") is None  # too old to count


def test_a_limit_that_has_reset_counts_as_empty(project):
    project.account("main", usage=_usage(100, reset=now() - timedelta(minutes=2)))
    cfg, state, _ = _checked(project)
    assert accounts.level(cfg, state, "main") == 5  # its weekly limit
    assert accounts.pick(cfg, state) == "main"


def test_an_account_without_a_token_gets_no_session(project):
    project.account("work", token=None)
    cfg, state, _ = _checked(project, main=99)
    assert accounts.names(cfg) == ["main", "work"] and accounts.usable(cfg) == ["main"]
    assert accounts.pick(cfg, state) is None


def test_work_waits_when_every_account_is_at_the_line_and_is_not_failed(project, caplog):
    cfg, state, _ = _checked(project, main=98, work=97)
    give(project, artifact("a1", "g"))
    assert cli.main(["run", "--force"]) == 0
    assert project.calls() == []  # no monitoring session and no worker turn
    cfg, state, _ = project.load()
    row = state.active_worker("r1", "g")
    assert state.latest_turn(row["id"]) is None
    assert [a["attempts"] for a in state.pending_artifacts(row["id"], 3)] == [0]
    assert state.source_last_run("p1", "src-a") is None  # still due
    assert caplog.text.count("Claude accounts: new work waits for sessions on `opus`: every Claude account is at "
                             "97% or more for them") == 1
    assert cli.main(["run", "--force"]) == 0
    assert caplog.text.count("Claude accounts: new work waits") == 1  # one line, not one per run

    _checked(project, main=10)
    project.queue(monitor_answer(), monitor_answer(), turn_answer([work_log()]))
    assert cli.main(["run", "--force"]) == 0
    assert "Claude accounts: new work on `opus` starts again, on account main" in caplog.text
    until(lambda: len(project.calls()) == 3)  # two monitoring sessions, and the turn in its window


def test_without_an_account_no_session_starts(project, capsys):
    shutil.rmtree(_folder(project, "main"))
    cfg, state, _ = project.load()
    assert accounts.waits(cfg, state) == "no Claude account: run `vahtovik account add <name>`"
    give(project, artifact("a1", "g"))
    assert cli.main(["run", "--force"]) == 0
    assert project.calls() == []
    capsys.readouterr()
    assert cli.main(["status"]) == 0
    assert "Claude accounts: none; run `vahtovik account add <name>`" in capsys.readouterr().out
    assert cli.main(["check"]) == 1
    assert "problem: claude: no account, so no session can start; run `vahtovik account add <name>`" in \
        capsys.readouterr().out
    with pytest.raises(accounts.Waits, match="no Claude account"):
        spec_for(cfg, project.load()[2], state, state.active_worker("r1", "g"))


def test_with_an_api_key_sessions_have_no_account(project, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key")
    project.config(lambda d: d["claude"].update(auth="api-key"))
    give(project, artifact("a1", "g"))
    cfg, state, claude = project.load()
    assert accounts.waits(cfg, state) is None
    spec, _ = spec_for(cfg, claude, state, state.active_worker("r1", "g"))
    env = claude.env(spec)
    assert spec.account is None and "VAHTOVIK_ACCOUNT" not in env and "CLAUDE_CODE_OAUTH_TOKEN" not in env
    assert env["CLAUDE_CONFIG_DIR"] == str(cfg.claude.config_dir) and env["ANTHROPIC_API_KEY"] == "key"


def test_an_accounts_folder_links_to_the_shared_conversations(project):
    cfg, _, _ = project.load()
    shared = project.tmp / "claude-home" / "projects"
    folder = _folder(project, "work")
    (folder / "projects").mkdir(parents=True)  # an empty folder that Claude Code made
    assert not accounts.linked(cfg, "work")
    accounts.link_conversations(cfg, "work")
    assert accounts.linked(cfg, "work") and (folder / "projects").resolve() == shared
    accounts.link_conversations(cfg, "work")  # again: nothing to do

    shutil.rmtree(shared)  # a lost conversations folder comes back, and the link holds
    accounts.link_conversations(cfg, "work")
    assert shared.is_dir() and accounts.linked(cfg, "work")

    other = _folder(project, "other") / "projects" / "some-project"
    other.mkdir(parents=True)
    (other / "s1.jsonl").write_text("{}\n")
    with pytest.raises(ConfigError, match="holds conversations of its own"):
        accounts.link_conversations(cfg, "other")


def test_trust_is_read_from_the_accounts_folder(project):
    project.account("work", trust=False)
    cfg, _, claude = project.load()
    assert claude.trusts(cfg.data_dir, "main") is True and claude.trusts(cfg.data_dir, "work") is None
    (_folder(project, "work") / ".claude.json").write_text(json.dumps({"projects": {}}))
    assert claude.trusts(cfg.data_dir, "work") is False


def test_status_and_worker_show_show_the_accounts(project, capsys):
    project.account("work", token=None)
    cfg, state, claude = _checked(project, main=42)
    give(project, artifact("a1", "g"))
    project.queue(turn_answer([work_log()]))
    run_turns(cfg, state, claude, Tmux(cfg), run_id="r1")
    accounts.hold(state, "work")
    capsys.readouterr()
    cli.main(["status"])
    out = capsys.readouterr().out
    assert "\nClaude account main (new sessions on opus use it): usage at " in out
    assert "\n  5-hour limit: 42%, resets " in out
    assert "\nClaude account work (no token, rests after a limit): no usage numbers\n" in out
    cli.main(["worker", "show", "r1/g"])
    assert "; Claude account of its latest window: main; " in capsys.readouterr().out


def test_check_shows_each_account_and_its_problems(project, capsys):
    work = project.account("work", token=None, trust=False, login={"loggedIn": False, "authMethod": "none"})
    (work / "projects").unlink()
    (work / ".claude.json").write_text(json.dumps({"projects": {}}))
    assert cli.main(["check"]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert "claude account main: logged in as person@example.com (max), login ends 2027-01-20" in lines
    again = "run `vahtovik account add work` again"
    assert [line for line in lines if line.startswith("problem:")] == [
        f"problem: claude account work: no token in {project.root / 'knowledge/credentials/claude-work.env'}, so no "
        f"session runs on it; {again}",
        f"problem: claude account work: its `projects` folder is not a link to "
        f"{project.tmp / 'claude-home' / 'projects'}, so its sessions could not resume a conversation of another "
        f"account; {again}",
        f"problem: claude account work: Claude Code does not trust {project.root / 'data'} or a folder above it "
        f"with this account, so worker sessions would stop at its \"trust this folder\" screen; {again}",
        f"problem: claude account work: the login in {work} has ended, so vahtovik cannot see its usage and leaves "
        f"it only when a session hits the limit; {again}",
    ]


def _model(call: dict) -> str:
    return call["args"][call["args"].index("--model") + 1]


SEVERAL = ROLE.replace("effort: xhigh", "effort: xhigh\nmodel: [fable, opus]")  # a role with two models


def test_a_worker_with_several_models_starts_on_the_first_one_that_an_account_can_take(project, caplog):
    caplog.set_level("INFO", logger="vahtovik")
    project.role("r1", SEVERAL)
    project.account("main", usage=_usage(10, Fable=98))
    project.account("work", usage=_usage(30, Fable=100))
    cfg, state, claude = _checked(project)
    tmux = Tmux(cfg)
    give(project, artifact("a1", "g"))
    project.queue(turn_answer([work_log()]))
    run_turns(cfg, state, claude, tmux)
    row = state.active_worker("r1", "g")
    first = project.calls()[-1]
    assert _model(first) == "opus" and first["env"]["VAHTOVIK_ACCOUNT"] == "main"  # Fable is full, Opus is not
    assert state.window_record(row["id"])["model"] == "opus"
    assert ("Works on `opus` now, the next of its models (fable, opus): sessions on `fable`: every Claude account "
            "is at 97% or more for them, or rests after a limit") in caplog.text
    assert state.rows("SELECT 1 FROM deliveries WHERE subject = 'Claude accounts'") == []  # nothing waits

    tmux.close(tmux.window(row["id"]).id)  # as the watchdog does after its check
    give(project, artifact("a2", "g"))
    project.queue(turn_answer([work_log("Second.")]))
    run_turns(cfg, state, claude, tmux, run_id="run2")
    second = project.calls()[-1]
    assert _model(second) == "opus" and "You work with" not in second["prompt"]  # the same model: nothing to tell

    project.account("main", usage=_usage(10, Fable=40))  # the Fable limit reset
    cfg, state, claude = _checked(project)
    tmux.close(tmux.window(row["id"]).id)
    give(project, artifact("a3", "g"))
    project.queue(turn_answer([work_log("Third.")]))
    run_turns(cfg, state, claude, tmux, run_id="run3")
    third = project.calls()[-1]
    assert _model(third) == "fable" and "--resume" in third["args"]  # the same session, on its first model again
    assert "- You work with the model `fable` and the effort `xhigh` now." in third["prompt"]
    assert "Works on `fable` again, the first of its models" in caplog.text


def test_a_worker_waits_when_no_account_can_take_any_of_its_models(project):
    project.role("r1", SEVERAL)
    project.account("main", usage=_usage(98, Fable=20))  # the 5-hour limit counts for every model
    cfg, state, claude = _checked(project)
    give(project, artifact("a1", "g"))
    row = state.active_worker("r1", "g")
    assert workers.settings_of(cfg, state, row).model == "fable"  # the first one, and it waits
    assert workers.waits(cfg, state, row) == "every Claude account is at 97% or more for them, or rests after a limit"
    assert run_turns(cfg, state, claude, Tmux(cfg)) == [] and project.calls() == []
    with pytest.raises(accounts.Waits, match="sessions on `fable`, `opus` wait: every Claude account is at 97%"):
        spec_for(cfg, claude, state, row)
    assert workers.settings_of(cfg, state, row, reserve=True).model == "fable"  # a person may use the reserve


def test_a_worker_with_one_model_of_its_own_waits_though_its_role_has_more(project):
    project.role("r1", SEVERAL)
    project.account("main", usage=_usage(10, Fable=98))
    cfg, state, claude = _checked(project)
    row = workers.create(cfg, state, "r1", "own", "Own", "person", model="fable")
    assert cli.main(["tell", "r1/own", "--message", "Do it."]) == 0
    assert workers.waits(cfg, state, row) and run_turns(cfg, state, claude, Tmux(cfg)) == []
    assert state.latest_turn(row["id"]) is None and project.calls() == []


def test_nothing_is_typed_into_a_window_while_the_next_start_would_use_another_model(project):
    project.role("r1", SEVERAL)
    project.account("main", usage=_usage(10, Fable=20))
    cfg, state, claude = _checked(project)
    tmux = Tmux(cfg)
    give(project, artifact("a1", "g"))
    project.queue(turn_answer([work_log()]))
    run_turns(cfg, state, claude, tmux)  # on Fable; its window stays open
    row = state.active_worker("r1", "g")
    assert _model(project.calls()[-1]) == "fable" and not workers.has_changes(cfg, state, row)
    project.account("main", usage=_usage(10, Fable=99))
    cfg, state, claude = _checked(project)
    assert workers.has_changes(cfg, state, state.worker(row["id"]))  # the next start is on Opus
