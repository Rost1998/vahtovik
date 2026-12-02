import json
import stat

import pytest

from vahtovik import account_setup, accounts, cli
from vahtovik.config import ConfigError

TOKEN = "sk-ant-oat01-" + "Ab3_-" * 19  # what the fake claude's setup-token shows


@pytest.fixture
def terminal(monkeypatch):
    """The command runs as in a person's terminal."""
    monkeypatch.setattr(account_setup, "in_terminal", lambda: True)


def _setup_calls(project) -> list[str]:
    return [c["what"] for c in project._lines(project.log_file.with_name("calls.jsonl.setup"))]


def test_add_logs_in_makes_the_token_and_opens_claude_code_once(project, terminal, capsys):
    assert cli.main(["account", "add", "work"]) == 0
    out = capsys.readouterr().out
    cfg, state, claude = project.load()
    folder = project.root / "data/accounts/work"
    assert _setup_calls(project) == ["login", "setup-token", "first run"]
    assert accounts.names(cfg) == ["main", "work"] and accounts.token(cfg, "work") == TOKEN  # read from the screen
    token_file = project.root / "knowledge/credentials/claude-work.env"
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    assert accounts.linked(cfg, "work") and claude.trusts(cfg.data_dir, "work") is True
    setup = project._lines(project.log_file.with_name("calls.jsonl.setup"))
    assert {c["config_dir"] for c in setup} == {str(folder)} and {c["cwd"] for c in setup} == {str(project.root)}
    assert [c["token"] for c in setup] == [None, None, TOKEN]  # the first start runs with the token, as sessions do
    assert "== 2 of 3: approve the token in the browser, with the same account: work@example.com (max) ==" in out
    assert "Account work: its login and its token are in place (the token was read from the screen)." in out
    assert ("  login: work@example.com (max), ends 2027-01-20\n  token: saved\n  priority: 50\n"
            "  usage: no numbers\n") in out
    assert TOKEN not in out.split("Account work:")[1]  # vahtovik itself never prints it
    assert "vahtovik uses it from the next run on" in out


def test_add_again_does_only_what_is_missing_and_renews_on_request(project, terminal, capsys):
    cli.main(["account", "add", "work"])
    cli.main(["account", "add", "work"])
    assert _setup_calls(project) == ["login", "setup-token", "first run"]  # nothing was missing
    assert "(the token was kept)" in capsys.readouterr().out
    (project.root / "knowledge/credentials/claude-work.env").unlink()
    cli.main(["account", "add", "work"])
    assert _setup_calls(project)[3:] == ["setup-token"]
    cli.main(["account", "add", "work", "--login", "--token"])
    assert _setup_calls(project)[4:] == ["login", "setup-token"]


def test_add_asks_for_the_token_when_the_screen_does_not_show_it(project, terminal, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_CLAUDE_TOKEN", "none")
    monkeypatch.setattr(account_setup, "getpass", lambda prompt: " sk-ant-oat01-pasted \n")
    assert cli.main(["account", "add", "work"]) == 0
    cfg, _, _ = project.load()
    assert accounts.token(cfg, "work") == "sk-ant-oat01-pasted"
    assert "(the token was pasted)" in capsys.readouterr().out
    monkeypatch.setattr(account_setup, "getpass", lambda prompt: "something else")
    with pytest.raises(ConfigError, match="that is not a token"):
        account_setup.add(cfg, project.load()[1], project.load()[2], "other")
    assert accounts.token(cfg, "other") is None


def test_add_stops_when_the_login_fails_and_reports_missing_trust(project, terminal, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_CLAUDE_LOGIN", "fail")
    cfg, state, claude = project.load()
    (project.root / "data/accounts/work").mkdir(parents=True)
    (project.root / "data/accounts/work/fake-auth.json").write_text(json.dumps({"loggedIn": False}))
    with pytest.raises(ConfigError, match="the login did not work"):
        account_setup.add(cfg, state, claude, "work")
    assert _setup_calls(project) == ["login"] and accounts.token(cfg, "work") is None
    monkeypatch.delenv("FAKE_CLAUDE_LOGIN")
    monkeypatch.setenv("FAKE_CLAUDE_FIRST_RUN", "no-trust")
    lines = account_setup.add(cfg, state, claude, "work")
    assert lines[-1].startswith(f"Problem: Claude Code does not trust {project.root} with this account yet")


def test_add_needs_a_terminal_a_good_name_and_the_subscription_login(project, monkeypatch):
    cfg, state, claude = project.load()
    with pytest.raises(ConfigError, match="run `vahtovik account add work` in your own terminal"):
        account_setup.add(cfg, state, claude, "work")
    monkeypatch.setattr(account_setup, "in_terminal", lambda: True)
    with pytest.raises(ConfigError, match="the account name 'My Work' must be lowercase"):
        account_setup.add(cfg, state, claude, "My Work")
    project.config(lambda d: d["claude"].update(auth="api-key"))
    cfg, state, claude = project.load()
    with pytest.raises(ConfigError, match="accounts are for `claude.auth: subscription`"):
        account_setup.add(cfg, state, claude, "work")
    assert _setup_calls(project) == []


def test_a_token_is_read_from_a_wrapped_and_a_framed_screen():
    wrapped = "\x1b[33msk-ant-oat01-abc\x1b[39m\r\n\x1b[33mdef_-\x1b[39m\r\n\x1b[2mStore this token securely.\x1b[22m"
    assert account_setup.token_on(wrapped) == "sk-ant-oat01-abcdef_-"
    assert account_setup.token_on(" │ sk-ant-oat01-abc │\n │ def │\n │ Store this token securely. │") == \
        "sk-ant-oat01-abcdef"
    assert account_setup.token_on("Opening the browser...\nhttps://claude.ai/oauth/authorize?code=1\n") is None
    assert account_setup.token_on("sk-ant-oat01-first\n\nsk-ant-oat01-second\n") == "sk-ant-oat01-second"


def test_the_plan_is_the_tier_or_the_kind_of_subscription():
    assert account_setup.plan({"planTier": "max_20x", "subscriptionType": "max"}) == "max_20x"
    assert account_setup.plan({"planTier": "other", "subscriptionType": "team"}) == "team"  # as a team plan says
    assert account_setup.plan({"authMethod": "claude.ai"}) == "claude.ai" and account_setup.plan({}) is None


def test_list_shows_each_account(project, capsys):
    project.account("work", token=None, login={"loggedIn": False})
    cfg, state, _ = project.load()
    accounts.pick(cfg, state)
    cli.main(["account", "list"])
    assert capsys.readouterr().out.splitlines() == [
        "account main:",
        "  login: person@example.com (max), ends 2027-01-20",
        "  token: saved",
        "  priority: 50",
        "  usage: no numbers",
        "  now: new sessions use it",
        "account work:",
        "  login: ended, so vahtovik cannot see its usage; renew it with `vahtovik account add work --login`",
        "  token: none, so no session runs on it; run `vahtovik account add work`",
        "  priority: 50",
        "  usage: no numbers",
    ]


def test_priority_and_muting_are_set_with_commands(project, terminal, capsys):
    project.account("work")
    assert cli.main(["account", "set", "work", "--priority", "80"]) == 0
    assert "Account work has priority 80 now." in capsys.readouterr().out
    assert cli.main(["account", "mute", "main"]) == 0
    assert "Account main is muted: vahtovik starts no session on it." in capsys.readouterr().out
    cfg, state, _ = project.load()
    assert accounts.priority(state, "work") == 80 and accounts.priority(state, "main") == 50
    assert accounts.muted(state, "main") and accounts.in_use(cfg, state) == ["work"]
    cli.main(["account", "list"])
    out = capsys.readouterr().out
    assert "  priority: 50; muted: vahtovik starts no session on it until `vahtovik account unmute main`\n" in out
    assert "  priority: 80\n" in out
    cli.main(["status"])
    out = capsys.readouterr().out
    assert "\nClaude account main (priority 50, muted): no usage numbers\n" in out
    assert "\nClaude account work (priority 80): no usage numbers\n" in out
    assert cli.main(["account", "unmute", "main"]) == 0
    assert "Account main is in use again" in capsys.readouterr().out
    assert not accounts.muted(state, "main")

    for bad in (101, -1):
        with pytest.raises(ConfigError, match="a whole number from 0 to 100"):
            account_setup.set_priority(cfg, state, "work", bad)
    with pytest.raises(ConfigError, match="unknown account 'nobody'"):
        account_setup.mute(cfg, state, "nobody", True)
    with pytest.raises(ConfigError, match="a whole number from 0 to 100"):
        account_setup.add(cfg, state, project.load()[2], "third", priority=500)
    assert _setup_calls(project) == []  # refused before any sign-in
    assert cli.main(["account", "add", "third", "--priority", "5"]) == 0
    assert accounts.priority(state, "third") == 5
    account_setup.remove(cfg, state, "third")
    assert accounts.priority(state, "third") == 50  # its settings went with it


def test_remove_takes_the_account_out_and_keeps_the_conversations(project, capsys):
    project.account("work")
    cfg, state, _ = project.load()
    conversation = project.tmp / "claude-home/projects/p/s1.jsonl"
    conversation.parent.mkdir(parents=True)
    conversation.write_text("{}\n")
    state.set_meta(accounts.CURRENT, "work")
    assert cli.main(["account", "remove", "work"]) == 0
    assert "Removed the account work" in capsys.readouterr().out
    assert accounts.names(cfg) == ["main"] and not (project.root / "knowledge/credentials/claude-work.env").exists()
    assert conversation.is_file()
    cfg, state, _ = project.load()
    assert accounts.pick(cfg, state) == "main"
    with pytest.raises(ConfigError, match="unknown account 'work'; known: main"):
        account_setup.remove(cfg, state, "work")
    assert account_setup.remove(cfg, state, "main")[-1].startswith("No account is left, so no session can start")
