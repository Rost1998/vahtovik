"""`vahtovik account add`, `list` and `remove`: a person adds a Claude account to the pool (accounts.py).

`add` needs the person and a browser: it runs Claude Code's own login and token commands in the person's terminal.

1. `claude auth login`, with the account's folder as the Claude Code profile: the login that supplies the usage
   numbers. It lasts about a month.
2. `claude setup-token`: the token that sessions run with. It lasts a year. Claude Code only shows it on the
   screen, so vahtovik runs the command in a pseudo-terminal and reads it from there; the person never copies it.
3. Claude Code once, in the account's folder: a new folder shows its first screens (the theme, "trust this
   folder", an organization's approval), and worker sessions would stop at them.

Run again for an account that exists, it does only what is missing; `--login` and `--token` renew those.
"""

from __future__ import annotations

import codecs
import fcntl
import logging
import os
import pty
import re
import select
import shutil
import struct
import subprocess
import sys
import termios
import tty
from datetime import datetime, timezone
from getpass import getpass
from pathlib import Path

from . import accounts, usage_limits
from .claude_session import Claude
from .config import NAME, Config, ConfigError
from .state import State

log = logging.getLogger(__name__)

ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")
TOKEN_START = re.compile(r"sk-ant-oat[A-Za-z0-9_\-]+$")
TOKEN_PART = re.compile(r"[A-Za-z0-9_\-]+")
TOKEN_PREFIX = "sk-ant-oat"


def add(cfg: Config, state: State, claude: Claude, name: str, login: bool = False, token: bool = False,
        priority: int | None = None) -> list[str]:
    """Add the account, or finish or renew one. Returns the lines that say what the account is now."""
    if cfg.claude.auth != "subscription":
        raise ConfigError("accounts are for `claude.auth: subscription`; with an API key there is none to add")
    if priority is not None:
        accounts.check_priority(priority)  # refuse a bad one before the sign-ins
    if not NAME.fullmatch(name):
        raise ConfigError(f"the account name {name!r} must be lowercase letters and digits, with single hyphens "
                          "between words")
    if not in_terminal():
        raise ConfigError(f"run `vahtovik account add {name}` in your own terminal: it needs you to sign in in a "
                          "browser")
    folder = accounts.folder(cfg, name)
    folder.mkdir(parents=True, exist_ok=True)
    accounts.link_conversations(cfg, name)
    env = claude.login_env(name)

    status = claude.login(name) or {}
    if login or not status.get("loggedIn"):
        _say(f"1 of 3: log in to the account {name!r} in the browser")
        code = subprocess.run([cfg.claude.binary, "auth", "login"], env=env, cwd=cfg.root).returncode
        status = claude.login(name) or {}
        if not status.get("loggedIn"):
            raise ConfigError(f"the login did not work (`{cfg.claude.binary} auth login` ended with code {code}); "
                              f"run `vahtovik account add {name}` again")
    who = _who(status)

    how = "kept"
    if token or not accounts.token(cfg, name):
        _say(f"2 of 3: approve the token in the browser, with the same account: {who}")
        _code, screen = run_on_screen([cfg.claude.binary, "setup-token"], env, cfg.root)
        found, how = token_on(screen), "read from the screen"
        if not found:
            print("\nvahtovik could not read the token from the screen.")
            found, how = getpass("Paste the token here (it stays hidden) and press Enter: ").strip(), "pasted"
        if not found.startswith(TOKEN_PREFIX):
            raise ConfigError(f"that is not a token of `{cfg.claude.binary} setup-token`; nothing was saved. Run "
                              f"`vahtovik account add {name}` again")
        save_token(cfg, name, found)

    if claude.trusts(cfg.data_dir, name) is not True:
        _say("3 of 3: Claude Code opens now, once, in the account's folder. Pass its first screens (the theme, "
             "\"trust this folder\", and your organization's approval if it asks), then type /exit")
        subprocess.run([cfg.claude.binary], env={**env, accounts.TOKEN_VAR: accounts.token(cfg, name) or ""},
                       cwd=cfg.root)

    if priority is not None:
        accounts.set_priority(state, name, priority)
    usage_limits.check_account(cfg, state, claude, name, now_anyway=True)
    log.info("Claude accounts: account %s added or renewed: logged in as %s, token %s", name, who, how)
    lines = [f"Account {name}: its login and its token are in place (the token was {how})."] + describe(
        cfg, state, claude, name, status)
    if claude.trusts(cfg.data_dir, name) is not True:
        lines.append(f"Problem: Claude Code does not trust {cfg.root} with this account yet, so worker sessions "
                     f"would stop at its \"trust this folder\" screen. Run `vahtovik account add {name}` again and "
                     "accept it.")
    else:
        lines.append("vahtovik uses it from the next run on: `vahtovik status` shows which account new sessions "
                     "use.")
    return lines


def in_terminal() -> bool:
    return os.isatty(0)


def listing(cfg: Config, state: State, claude: Claude) -> list[str]:
    if not accounts.names(cfg):
        return [f"No Claude account yet. Add one: `{accounts.ADD}`"]
    lines = []
    for name in accounts.names(cfg):
        lines += [f"account {name}:"] + describe(cfg, state, claude, name, claude.login(name))
    return lines


def describe(cfg: Config, state: State, claude: Claude, name: str, status: dict | None) -> list[str]:
    """What the account is now: who it is, its login and token, and its usage."""
    now = datetime.now(timezone.utc)
    lines = []
    if status is None:
        lines.append(f"  login: unknown, `{cfg.claude.binary} auth status` gave no answer")
    elif not status.get("loggedIn"):
        lines.append("  login: ended, so vahtovik cannot see its usage; renew it with "
                     f"`vahtovik account add {name} --login`")
    else:
        ends = str(status.get("loginExpiresAt") or "")[:10]
        lines.append(f"  login: {_who(status)}" + (f", ends {ends}" if ends else ""))
    lines.append("  token: " + ("saved" if accounts.token(cfg, name) else
                                f"none, so no session runs on it; run `vahtovik account add {name}`"))
    lines.append(f"  priority: {accounts.priority(state, name)}" + (
        f"; muted: vahtovik starts no session on it until `vahtovik account unmute {name}`"
        if accounts.muted(state, name) else ""))
    found = usage_limits.last(state, name)
    if found and found[1] and accounts.level(cfg, state, name, now=now) is not None:
        lines.append("  usage: " + "; ".join(f"{m.name.removeprefix('the ')} {round(m.percent)}%, "
                                             f"{usage_limits.resets(m, now)}" for m in found[1]))
    else:
        lines.append("  usage: no numbers")
    notes = [note] if (note := accounts.use_note(state, name)) else []
    notes += ["it rests after a limit"] if accounts.held(state, name, now) else []
    return lines + ([f"  now: {', '.join(notes)}"] if notes else [])


def set_priority(cfg: Config, state: State, name: str, priority: int) -> list[str]:
    accounts.check_name(cfg, name)
    accounts.set_priority(state, name, priority)
    log.info("Claude accounts: account %s has priority %d now", name, priority)
    return [f"Account {name} has priority {priority} now. Among the accounts that can take a session, the highest "
            "priority gets it; new sessions follow at their next start."]


def mute(cfg: Config, state: State, name: str, on: bool) -> list[str]:
    accounts.check_name(cfg, name)
    accounts.set_muted(state, name, on)
    log.info("Claude accounts: account %s is %s now", name, "muted" if on else "in use again")
    if on:
        return [f"Account {name} is muted: vahtovik starts no session on it. A worker that is working on it finishes "
                f"its turn there. Its usage is still checked. `vahtovik account unmute {name}` takes it back."]
    return [f"Account {name} is in use again: new sessions can start on it, by its priority and its usage."]


def remove(cfg: Config, state: State, name: str) -> list[str]:
    """Take the account out of the pool: its folder with its login, and its token. The conversations stay: the
    folder only links to them."""
    accounts.check_name(cfg, name)
    folder, token_file = accounts.folder(cfg, name), accounts.token_file(cfg, name)
    link = folder / "projects"
    if link.is_symlink():
        link.unlink()  # never follow it
    shutil.rmtree(folder)
    token_file.unlink(missing_ok=True)
    accounts.forget(state, name)
    log.info("Claude accounts: account %s removed", name)
    left = accounts.names(cfg)
    return [f"Removed the account {name}: its folder {folder} and its token. The conversations stay.",
            f"Accounts left: {', '.join(left)}" if left else f"No account is left, so no session can start; add one "
                                                             f"with `{accounts.ADD}`"]


def save_token(cfg: Config, name: str, token: str) -> None:
    """Write the token where only this user can read it."""
    path = accounts.token_file(cfg, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as handle:
        handle.write(f"{accounts.TOKEN_VAR}={token}\n")


def run_on_screen(args: list[str], env: dict[str, str], cwd: Path) -> tuple[int, str]:
    """Run an interactive command in a pseudo-terminal: the person sees and uses it as usual, and vahtovik gets a
    copy of everything it printed. Returns (exit code, what it printed)."""
    size = shutil.get_terminal_size()
    pid, master = pty.fork()
    if pid == 0:  # the command, with the pseudo-terminal as its terminal
        try:
            os.chdir(cwd)
            os.execvpe(args[0], args, env)
        finally:
            os._exit(127)
    fcntl.ioctl(master, termios.TIOCSWINSZ, struct.pack("HHHH", size.lines, size.columns, 0, 0))
    seen, keys, text = bytearray(), 0, codecs.getincrementaldecoder("utf-8")("replace")
    old = termios.tcgetattr(keys) if os.isatty(keys) else None
    try:
        if old:
            tty.setraw(keys)
        watched = [master, keys]
        while True:
            ready, _, _ = select.select(watched, [], [])
            if master in ready:
                try:
                    data = os.read(master, 65536)
                except OSError:  # the command ended
                    data = b""
                if not data:
                    break
                seen += data
                sys.stdout.write(text.decode(data))
                sys.stdout.flush()
            if keys in ready:
                data = os.read(keys, 65536)
                if data:
                    os.write(master, data)
                else:
                    watched.remove(keys)
    finally:
        if old:
            termios.tcsetattr(keys, termios.TCSADRAIN, old)
        os.close(master)
    _, status = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(status), seen.decode("utf-8", "replace")


def token_on(screen: str) -> str | None:
    """The token that `claude setup-token` showed. A narrow terminal wraps it over several lines, and Claude Code
    draws its screen several times: the last one counts."""
    lines = [line.strip(" \t│") for line in ANSI.sub("", screen).replace("\r", "\n").split("\n")]
    lines = [line for line in lines if line]
    found = None
    for at, line in enumerate(lines):
        start = TOKEN_START.search(line)
        if not start:
            continue
        parts = [start.group(0)]
        for more in lines[at + 1:]:  # the rest of a wrapped token: lines of token characters only
            if not TOKEN_PART.fullmatch(more):
                break
            parts.append(more)
        found = "".join(parts)
    return found


def plan(status: dict) -> str | None:
    """The account's plan, from what `claude auth status` says: its tier, or its kind when the tier says nothing."""
    tier = status.get("planTier")
    return (tier if tier and tier != "other" else None) or status.get("subscriptionType") or status.get("authMethod")


def _who(status: dict) -> str:
    found = plan(status)
    return str(status.get("email") or "an account without an email") + (f" ({found})" if found else "")


def _say(text: str) -> None:
    print(f"\n== {text} ==\n", flush=True)
