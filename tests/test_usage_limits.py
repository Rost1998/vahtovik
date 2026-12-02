import json
import logging
import re
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from vahtovik import usage_limits



def now() -> datetime:
    return datetime.now(timezone.utc)


@pytest.fixture
def usage(project, monkeypatch):
    """Input channels `chat` (the person's own) and `shared` (limited), and the usage that the fake claude reports.
    Returns a function that sets the percents of the 5-hour, weekly and weekly Fable limits."""
    path = project.root / "vahtovik.yaml"
    data = yaml.safe_load(path.read_text())
    data["channels"]["chat"] = {"skill": "file", "input": {}, "env": {"FILE_CHANNEL_PATH": "data/chat-out.md"}}
    data["channels"]["shared"] = {"skill": "file", "input": {"commands": ["status"]},
                                  "env": {"FILE_CHANNEL_PATH": "data/shared-out.md"}}
    data.pop("notices")  # the default: every input channel that is not limited
    path.write_text(yaml.safe_dump(data))
    answer = project.tmp / "usage.json"
    monkeypatch.setenv("FAKE_CLAUDE_USAGE", str(answer))

    def set_usage(session=10, weekly=5, fable=0, session_reset=None, raw=None, profile=None):
        session_reset = session_reset or now() + timedelta(hours=3, minutes=11)
        rows = [
            {"kind": "session", "group": "session", "percent": session, "resets_at": session_reset.isoformat(),
             "scope": None, "severity": "normal", "is_active": True},
            {"kind": "weekly_all", "group": "weekly", "percent": weekly,
             "resets_at": (now() + timedelta(days=6, hours=7)).isoformat(), "scope": None},
            {"kind": "weekly_scoped", "group": "weekly", "percent": fable,
             "resets_at": (now() + timedelta(days=6, hours=7)).isoformat(),
             "scope": {"model": {"id": None, "display_name": "Fable"}, "surface": None}},
        ]
        path = profile / "fake-usage.json" if profile else answer  # an account's folder answers on its own
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(raw or {"rate_limits_available": True, "rate_limits": {"limits": rows}}))
    set_usage()
    return set_usage


def _check(project):
    cfg, state, claude = project.load()
    for account in cfg.account_names():
        state.set_meta(f"usage_checked_at:{account}", "")  # due now
    usage_limits.check(cfg, state, claude)
    return state


def _warnings(state) -> list[str]:
    return [r["body"] for r in state.rows("SELECT body FROM deliveries WHERE channel = 'chat' ORDER BY id")]


def test_each_limit_gets_one_warning_at_each_level_it_passes(project, usage):
    usage(session=79)
    assert _warnings(_check(project)) == []
    usage(session=82)
    state = _check(project)
    warning, = _warnings(state)
    assert warning.startswith("The 5-hour limit is at 82% (past 80%). It resets ")
    assert warning.endswith(", in 3 hours 11 minutes.")
    usage(session=85)
    assert len(_warnings(_check(project))) == 1  # 80% was warned already
    usage(session=96, weekly=91, fable=80)  # a jump past 90% and 95% gives one warning, at 95%
    warning = _warnings(_check(project))[-1].splitlines()
    assert warning[0].startswith("The 5-hour limit is at 96% (past 95%).")
    assert warning[1].startswith("The weekly limit for all models is at 91% (past 90%). It resets on ")
    assert warning[1].endswith(", in 6 days 7 hours.")
    assert warning[2].startswith("The weekly Fable limit is at 80% (past 80%).")


def test_a_limit_warns_again_after_it_resets(project, usage):
    usage(session=91)
    _check(project)
    usage(session=5, session_reset=now() + timedelta(hours=5))  # the percent fell: a new window
    _check(project)
    usage(session=81, session_reset=now() + timedelta(hours=5))
    assert _warnings(_check(project))[-1].startswith("The 5-hour limit is at 81% (past 80%).")


def test_a_limit_warns_again_once_its_reset_time_has_passed(project, usage):
    usage(session=91, session_reset=now() - timedelta(minutes=5))  # the reset came, but the next check saw it late
    _check(project)
    usage(session=93, session_reset=now() + timedelta(hours=5))
    assert len(_warnings(_check(project))) == 2


def test_warnings_go_to_the_persons_own_input_channels_or_to_the_notices_channels(project, usage):
    usage(session=90)
    state = _check(project)
    assert [r["channel"] for r in state.rows("SELECT channel FROM deliveries")] == ["chat"]
    out = (project.root / "data/chat-out.md").read_text()
    assert "· Claude usage, account main\n_vahtovik_\n\nThe 5-hour limit is at 90% (past 90%)." in out
    path = project.root / "vahtovik.yaml"
    data = yaml.safe_load(path.read_text())
    data["notices"] = ["log", "shared"]
    path.write_text(yaml.safe_dump(data))
    usage(session=96)
    state = _check(project)
    assert [r["channel"] for r in state.rows("SELECT channel FROM deliveries")] == ["chat", "log", "shared"]


def test_older_answers_without_rows_are_read_from_their_fields(project, usage):
    reset = (now() + timedelta(hours=2)).isoformat()
    usage(raw={"rate_limits_available": True, "rate_limits": {
        "five_hour": {"utilization": 99, "resets_at": reset}, "seven_day": {"utilization": 10, "resets_at": reset},
        "seven_day_opus": {"utilization": 85.4, "resets_at": None}, "seven_day_sonnet": None}})
    lines = _warnings(_check(project))[0].splitlines()
    assert re.match(r"The 5-hour limit is at 99% \(past 99%\)\. It resets (today|tomorrow) at \d\d:\d\d, in 2 hours\.$",
                    lines[0])
    assert lines[1] == "The weekly Opus limit is at 85% (past 80%). It has no reset time."


# The rows that Claude Code 2.1.334 answered for a real account on 2026-12-02, shortened.
REAL_ROWS = [
    {"kind": "session", "group": "session", "percent": 100, "severity": "critical",
     "resets_at": "2026-12-01T17:50:00.445923+00:00", "scope": None, "is_active": True},
    {"kind": "weekly_all", "group": "weekly", "percent": 69, "severity": "normal",
     "resets_at": "2026-12-02T07:59:59.445948+00:00", "scope": None, "is_active": False},
    {"kind": "weekly_scoped", "group": "weekly", "percent": 66, "severity": "normal",
     "resets_at": "2026-12-02T08:00:00.446132+00:00",
     "scope": {"model": {"id": None, "display_name": "Fable"}, "surface": None}, "is_active": False},
]


def test_a_limit_knows_the_model_it_is_for():
    found = usage_limits.meters({"limits": REAL_ROWS + [
        {"kind": "weekly_scoped", "percent": 3, "resets_at": None,
         "scope": {"model": None, "surface": {"display_name": "Cowork"}}}]})
    assert [(m.key, m.model) for m in found] == [
        ("session", None), ("weekly_all", None), ("weekly_scoped:Fable", "Fable"), ("weekly_scoped:Cowork", None)]
    assert found[2].name == "the weekly Fable limit" and found[3].name == "the weekly Cowork limit"
    old = usage_limits.meters({"five_hour": {"utilization": 1, "resets_at": None},
                               "seven_day_opus": {"utilization": 2, "resets_at": None}})
    assert [(m.key, m.model) for m in old] == [("session", None), ("weekly_scoped:Opus", "Opus")]


def test_numbers_stored_before_limits_knew_their_model_still_load(project):
    _cfg, state, _ = project.load()
    state.set_meta("usage_last:main", json.dumps({"at": now().isoformat(), "meters": [
        {"key": "weekly_scoped:Fable", "name": "the weekly Fable limit", "percent": 50.0, "resets_at": None}]}))
    meter, = usage_limits.last(state, "main")[1]
    assert meter.percent == 50 and meter.model is None  # it counts for every session until the next check


def test_a_check_also_stores_what_each_model_setting_stands_for(project, usage):
    from vahtovik import accounts
    state = _check(project)
    table = accounts.models(state, "main")
    assert table["opus"] == "claude-opus-5-5" and table["default"] == "claude-opus-5-5"
    assert table["fable"] == "claude-fable-5-2"
    call, = project._lines(project.log_file.with_name("calls.jsonl.usage"))
    assert call["requests"] == ["initialize", "get_usage"]  # one call of Claude Code for both


def test_the_check_waits_for_usage_every_and_skips_an_api_key(project, usage):
    cfg, state, claude = project.load()
    usage_limits.check(cfg, state, claude)
    usage_limits.check(cfg, state, claude)
    assert len(project._lines(project.log_file.with_name("calls.jsonl.usage"))) == 1
    assert project.calls() == []  # no AI session
    path = project.root / "vahtovik.yaml"
    data = yaml.safe_load(path.read_text())
    data["claude"]["auth"] = "api-key"
    path.write_text(yaml.safe_dump(data))
    _check(project)
    assert len(project._lines(project.log_file.with_name("calls.jsonl.usage"))) == 1


def test_a_failed_check_writes_one_line_until_a_check_works(project, usage, caplog):
    usage(raw={"exit": 1, "stderr": "not logged in"})
    caplog.set_level(logging.INFO, logger="vahtovik")
    _check(project)
    _check(project)
    usage(session=10)
    _check(project)
    lines = [r.getMessage() for r in caplog.records if "Claude usage" in r.getMessage()]
    assert lines == ["Failed checking Claude usage of account main: not logged in",
                     "Checked Claude usage of account main again after a failure"]


def test_no_plan_limits_no_warnings(project, usage):
    usage(raw={"rate_limits_available": False, "rate_limits": None})
    state = _check(project)
    assert _warnings(state) == [] and usage_limits.last(state, "main")[1] == []


def test_a_run_checks_the_usage_and_status_shows_it(project, usage, capsys):
    from vahtovik import cli
    usage(session=82, weekly=7)
    cli.main(["run", "--stage", "deliver"])
    cfg, state, _ = project.load()
    assert _warnings(state)[0].startswith("The 5-hour limit is at 82% (past 80%).")
    capsys.readouterr()
    cli.main(["status"])
    out = capsys.readouterr().out
    assert re.search(r"Claude account main \(new sessions use it\): usage at .*:\n"
                     r"  5-hour limit: 82%, resets (today|tomorrow) at ", out)
    assert "\n  weekly limit for all models: 7%, resets on " in out
    assert "\nNew work starts on an account below 97%; usage warnings at: 80, 90, 95, 99\n" in out


def test_each_account_has_its_own_limits_and_warnings(project, usage, capsys):
    from vahtovik import cli
    work = project.account("work")
    usage(session=82)
    usage(session=91, weekly=30, profile=work)
    state = _check(project)
    checks = project._lines(project.log_file.with_name("calls.jsonl.usage"))
    assert [c["config_dir"] for c in checks] == [str(project.root / "data/accounts/main"), str(work)]
    deliveries = state.rows("SELECT subject, body FROM deliveries WHERE channel = 'chat' ORDER BY id")
    assert [r["subject"] for r in deliveries] == ["Claude usage, account main", "Claude usage, account work"]
    assert deliveries[0]["body"].startswith("The 5-hour limit is at 82% (past 80%).")
    assert deliveries[1]["body"].startswith("The 5-hour limit is at 91% (past 90%).")
    usage(session=85)  # the 80% of `main` was warned; each account's levels are its own
    usage(session=96, weekly=30, profile=work)
    assert [body[:37] for body in _warnings(_check(project))[2:]] == ["The 5-hour limit is at 96% (past 95%)"]
    cli.main(["status"])
    out = capsys.readouterr().out
    assert re.search(r"Claude account main: usage at .*:\n  5-hour limit: 85%, .*\n  weekly limit for all models: 5%",
                     out)
    assert re.search(r"\nClaude account work: usage at .*:\n  5-hour limit: 96%, ", out)


def test_a_failing_account_does_not_stop_the_other_checks(project, usage, caplog):
    work = project.account("work")
    usage(raw={"exit": 1, "stderr": "not logged in"}, profile=work)
    usage(session=90)
    caplog.set_level(logging.INFO, logger="vahtovik")
    state = _check(project)
    assert [r.getMessage() for r in caplog.records if "Claude usage" in r.getMessage()][-1] == \
        "Failed checking Claude usage of account work: not logged in"
    assert _warnings(state)[0].startswith("The 5-hour limit is at 90% (past 90%).")
    assert usage_limits.failure(state, "work") == "not logged in" and usage_limits.failure(state, "main") == ""
