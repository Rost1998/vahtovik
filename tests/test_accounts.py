import json
import shutil
from datetime import datetime, timedelta, timezone

import pytest
from conftest import artifact, give, monitor_answer, run_turns, turn_answer, until, work_log

from vahtovik import accounts, cli, usage_limits, watchdog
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
    assert state.window_record(row["id"])["account"] == "main"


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
    assert caplog.text.count("Claude accounts: new work waits: every Claude account is at 97% or more") == 1
    assert cli.main(["run", "--force"]) == 0
    assert caplog.text.count("Claude accounts: new work waits") == 1  # one line, not one per run

    _checked(project, main=10)
    project.queue(monitor_answer(), monitor_answer(), turn_answer([work_log()]))
    assert cli.main(["run", "--force"]) == 0
    assert "Claude accounts: new work starts again, on account main" in caplog.text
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
    assert "\nClaude account main (new sessions use it): usage at " in out and "\n  5-hour limit: 42%, resets " in out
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
