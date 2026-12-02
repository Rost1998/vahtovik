"""The Claude accounts that vahtovik's sessions run on, and which account a session that starts now gets.

An account is a folder, data/accounts/<name>/, and a token, knowledge/credentials/claude-<name>.env.
`vahtovik account add` makes both.

- The folder is the account's own Claude Code profile (CLAUDE_CONFIG_DIR): its login, which supplies the usage
  numbers (usage_limits.py), its settings, and what an organization sets for it. Its `projects` folder is a link
  to the one conversations folder that all accounts share, so a session resumes under any account.
- Sessions run with the token (CLAUDE_CODE_OAUTH_TOKEN). A token lasts a year, a login about a month: an account
  whose login has ended is still used, without usage numbers.

Which account a session gets (pick):

- New work, a worker turn or a monitoring session, starts only on an account below `usage.switch_at` percent.
  vahtovik stays on the current account until it reaches that line, since a change of account loses Claude's
  prompt cache; then it takes the account with the most free usage. When every account is at the line, work waits.
- vahtovik's own sessions, channel answers and the watchdog, and a session that a person opens, take the same
  account; when none is below the line, they take one below 100 percent: the reserve.
- An account without usage numbers counts as free, until a session on it hits the limit (hold).
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import Config, ConfigError, credentials_file, read_env_file
from .state import State
from .util import utc_iso

log = logging.getLogger(__name__)

TOKEN_VAR = "CLAUDE_CODE_OAUTH_TOKEN"
CURRENT = "account_current"  # the state key of the account that new sessions get
WAITING = "accounts_waiting"  # the state key of why new work waits now
STALE = timedelta(hours=1)  # usage numbers older than this, and than three checks, say nothing
HOLD = timedelta(hours=1)  # how long an account that hit a limit rests when no reset time is known
ADD = "vahtovik account add <name>"


class Waits(ConfigError):
    """No account can take the session now."""


def names(cfg: Config) -> list[str]:
    """Every account: the folders of data/accounts."""
    return cfg.account_names()


def folder(cfg: Config, name: str) -> Path:
    """The account's Claude Code profile folder."""
    return cfg.accounts_dir / name


def token_file(cfg: Config, name: str) -> Path:
    return credentials_file(cfg, f"claude-{name}")


def token(cfg: Config, name: str) -> str | None:
    """The account's token, or None when it has none yet."""
    return read_env_file(token_file(cfg, name)).get(TOKEN_VAR) or None


def usable(cfg: Config) -> list[str]:
    """The accounts that sessions can run on: the ones with a token."""
    return [name for name in names(cfg) if token(cfg, name)]


def check_name(cfg: Config, name: str) -> None:
    if name not in names(cfg):
        raise ConfigError(f"unknown account {name!r}; known: {', '.join(names(cfg)) or 'none'}")


def base_profile(cfg: Config) -> Path:
    """The Claude Code profile that holds the conversations of all accounts, in its `projects` folder."""
    if cfg.claude.config_dir:
        return cfg.claude.config_dir
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def conversations(cfg: Config) -> Path:
    """The one folder where Claude Code keeps the conversation files of every vahtovik session."""
    return (base_profile(cfg) / "projects").resolve()


def link_conversations(cfg: Config, name: str) -> None:
    """Make the account's `projects` folder a link to the shared conversations folder."""
    shared, link = conversations(cfg), folder(cfg, name) / "projects"
    shared.mkdir(parents=True, exist_ok=True)
    if link.is_symlink():
        if link.resolve() == shared:
            return
        link.unlink()
    elif link.exists():
        try:
            link.rmdir()  # an empty folder that Claude Code made
        except OSError:
            raise ConfigError(f"{link} holds conversations of its own; move them to {shared}, remove the folder, "
                              "and run the command again") from None
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(shared, target_is_directory=True)


def linked(cfg: Config, name: str) -> bool:
    link = folder(cfg, name) / "projects"
    return link.is_symlink() and link.resolve() == conversations(cfg)


def level(cfg: Config, state: State, name: str, now: datetime | None = None) -> float | None:
    """How full the account is: its highest limit, in percent, at its last usage check. A limit that has reset
    since then counts as empty. None when there are no fresh numbers, as after its login ended."""
    from . import usage_limits  # usage_limits needs claude_session, which needs this module

    now = now or datetime.now(timezone.utc)
    found = usage_limits.last(state, name)
    if not found or not found[1] or now - found[0] > max(STALE, 3 * cfg.usage.every):
        return None
    percents = [0.0]
    for meter in found[1]:
        reset = usage_limits.when(meter.resets_at)
        percents.append(0.0 if reset and reset <= now else meter.percent)
    return max(percents)


def _hold_key(name: str) -> str:
    return f"account_hold:{name}"


def hold(state: State, name: str, until: datetime | None = None) -> None:
    """A session on the account hit a limit: no session starts on it until `until`, or for HOLD."""
    until = until or datetime.now(timezone.utc) + HOLD
    state.set_meta(_hold_key(name), utc_iso(until))


def held(state: State, name: str, now: datetime | None = None) -> bool:
    until = state.get_meta(_hold_key(name))
    return bool(until) and datetime.fromisoformat(until) > (now or datetime.now(timezone.utc))


def current(state: State) -> str | None:
    return state.get_meta(CURRENT) or None


def pick(cfg: Config, state: State, reserve: bool = False, now: datetime | None = None) -> str | None:
    """The account for a session that starts now, or None when it has to wait. `reserve`: the session is one of
    vahtovik's own or a person opened it, so it may use the last percents of an account."""
    now = now or datetime.now(timezone.utc)
    levels = {name: level(cfg, state, name, now) for name in usable(cfg) if not held(state, name, now)}
    free = [name for name, percent in levels.items() if percent is None or percent < cfg.usage.switch_at]
    before = current(state)
    if before in free:
        return before
    if free:
        best = min(free, key=lambda name: (levels[name] is None, levels[name] or 0, name))
        state.set_meta(CURRENT, best)
        if before:
            log.warning("Claude accounts: new sessions use account %s now (%s); account %s %s", best,
                        describe(levels[best]), before,
                        f"is at {describe(levels[before])}" if before in levels else "rests after a limit, or is gone")
        return best
    if reserve:
        left = [name for name, percent in levels.items() if percent is not None and percent < 100]
        if left:
            return min(left, key=lambda name: (levels[name], name))
    return None


def describe(percent: float | None) -> str:
    return "usage unknown" if percent is None else f"{round(percent)}%"


def announce(cfg: Config, state: State) -> str | None:
    """Why new work waits now, or None when it can start. The journal gets a line when that changes."""
    reason = waits(cfg, state)
    if (reason or "") != (state.get_meta(WAITING) or ""):
        state.set_meta(WAITING, reason or "")
        if reason:
            log.error("Claude accounts: new work waits: %s", reason)
        else:
            log.info("Claude accounts: new work starts again, on account %s", current(state))
    return reason


def waits(cfg: Config, state: State, reserve: bool = False) -> str | None:
    """Why a session cannot start now, or None when it can."""
    if cfg.claude.auth != "subscription":
        return None
    if not usable(cfg):
        return f"no Claude account: run `{ADD}`"
    if pick(cfg, state, reserve) is None:
        line = 100 if reserve else cfg.usage.switch_at
        return f"every Claude account is at {line}% or more, or rests after a limit"
    return None
