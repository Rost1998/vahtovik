"""The Claude accounts that vahtovik's sessions run on, and which account a session that starts now gets.

An account is a folder, data/accounts/<name>/, and a token, knowledge/credentials/claude-<name>.env.
`vahtovik account add` makes both.

- The folder is the account's own Claude Code profile (CLAUDE_CONFIG_DIR): its login, which supplies the usage
  numbers (usage_limits.py), its settings, and what an organization sets for it. Its `projects` folder is a link
  to the one conversations folder that all accounts share, so a session resumes under any account.
- Sessions run with the token (CLAUDE_CODE_OAUTH_TOKEN). A token lasts a year, a login about a month: an account
  whose login has ended is still used, without usage numbers.

Which limits count for a session (level): the 5-hour limit and the weekly limit for all models count for every
session; the limit of a single model, such as Fable, only for a session that uses that model. vahtovik knows the
model from the session's model setting, as Claude Code resolves it for the account (families).

Which account a session gets (pick):

- New work, a worker turn or a monitoring session, starts only on an account below `usage.switch_at` percent,
  for the session's model. vahtovik keeps a current account per model setting, and stays on it until it reaches
  that line, since a change of account loses Claude's prompt cache; then it takes the account with the most free
  usage. When every account is at the line for a model, work on that model waits. A worker with several models
  goes on with the next one of them that an account can take (takes, workers.settings_of).
- vahtovik's own sessions, channel answers and the watchdog, and a session that a person opens, take the same
  account; when none is below the line, they take one below 100 percent: the reserve.
- An account without usage numbers counts as free, until a session on it hits the limit (hold).
- The person can rank the accounts (priority, 0 to 100, 50 by default): among the accounts below the line, the
  highest priority wins, and a session goes back to it as soon as it is free again. A muted account stays added,
  and gets no new session at all.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import Config, ConfigError, credentials_file, read_env_file
from .state import State
from .util import utc_iso

log = logging.getLogger(__name__)

TOKEN_VAR = "CLAUDE_CODE_OAUTH_TOKEN"
CURRENT = "account_current"  # the state key of the one account for all sessions, from before one per model setting
CURRENTS = "account_currents"  # the state key of the account that new sessions get, per model setting
WAITING = "accounts_waiting"  # the state key of why new work waits now
PRIORITY = "account_priority"  # the state key, with the account, of its priority
MUTED = "account_muted"  # the state key, with the account, that is set while the account is muted
DEFAULT_PRIORITY = 50
MODELS = "account_models"  # the state key, with the account, of Claude Code's table: model setting -> real model
UNLISTED = "models_unlisted"  # the state key of the model settings that the journal has a warning about
BOTH = {"opusplan": ("opus", "sonnet")}  # a setting that uses two models: Opus in plan mode, Sonnet otherwise
FAMILY = re.compile(r"claude-([a-z]+)")  # the family in a real model's name: claude-fable-5-2 -> fable
STALE = timedelta(hours=1)  # usage numbers older than this, and than three checks, say nothing
HOLD = timedelta(hours=1)  # how long an account that hit a limit rests when no reset time is known
ADD = "vahtovik account add <name>"
SUBJECT = "Claude accounts"  # the subject of vahtovik's notices about the accounts themselves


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


def setting(model: str) -> str:
    """A model setting as Claude Code's table has it: `Opus[1m]` -> `opus`."""
    return re.sub(r"(\[1m\])+$", "", model.strip().lower())


def models(state: State, name: str) -> dict[str, str] | None:
    """Claude Code's table for the account: model setting -> real model. None before the first usage check."""
    raw = state.get_meta(f"{MODELS}:{name}")
    return json.loads(raw) if raw else None


def _family(model: str) -> str | None:
    found = FAMILY.search(model.lower())
    return found.group(1) if found else None


def families(state: State, name: str, model: str) -> set[str] | None:
    """The model families that a session with this model setting uses on the account, such as {"fable"}; None
    when vahtovik cannot tell, and then every limit counts for the session. Claude Code resolves the setting: a
    setting, or a real model's name, that its table does not have gets one warning in the journal."""
    table = models(state, name)
    if table is None:
        return None  # no answer from Claude Code yet
    key, found = setting(model), set()
    for part in BOTH.get(key, (key,)):
        real = table.get(part) or (part if part in table.values() else None)
        family = _family(real) if real else None
        if family is None:
            _warn_unlisted(state, name, model)
            return None
        found.add(family)
    return found


def _warn_unlisted(state: State, name: str, model: str) -> None:
    warned = json.loads(state.get_meta(UNLISTED) or "[]")
    if setting(model) in warned:
        return
    state.set_meta(UNLISTED, json.dumps([*warned, setting(model)]))
    log.warning("Claude accounts: Claude Code does not list the model setting `%s` (account %s), so vahtovik cannot "
                "tell which model such sessions use: every limit of an account counts for them", model, name)


def applies(state: State, name: str, meter, found: set[str] | None) -> bool:
    """Whether the limit counts for a session that uses these model families on the account (families)."""
    if not meter.model or found is None:
        return True  # a limit for every model, or a session whose model vahtovik cannot tell
    words = re.findall(r"[a-z]+", meter.model.lower())  # Claude's label: "Fable", "Fable 5"
    known = {_family(real) for real in (models(state, name) or {}).values()}
    return not words or words[0] not in known or words[0] in found  # a label of no known family counts for all


def level(cfg: Config, state: State, name: str, model: str | None = None, now: datetime | None = None) -> float | None:
    """How full the account is for a session with this model setting: the highest, in percent, of the limits that
    count for it, at the account's last usage check. Without a model: the highest of all its limits. A limit that
    has reset since the check counts as empty. None when there are no fresh numbers, as after its login ended."""
    from . import usage_limits  # usage_limits needs claude_session, which needs this module

    now = now or datetime.now(timezone.utc)
    found = usage_limits.last(state, name)
    if not found or not found[1] or now - found[0] > max(STALE, 3 * cfg.usage.every):
        return None
    uses = families(state, name, model) if model else None
    percents = [0.0]
    for meter in found[1]:
        if model and not applies(state, name, meter, uses):
            continue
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


def currents(state: State) -> dict[str, str]:
    """Model setting -> the account that new sessions with that setting use."""
    return json.loads(state.get_meta(CURRENTS) or "{}")


def current(state: State, model: str | None = None) -> str | None:
    """The account that new sessions with this model setting use. A setting that has none yet starts from the one
    account that all sessions used before vahtovik kept an account per setting, so nothing moved at that change."""
    return (currents(state).get(setting(model)) if model else None) or state.get_meta(CURRENT) or None


def use_note(state: State, name: str) -> str | None:
    """Which new sessions the account gets, for people: "new sessions on opus, sonnet use it"."""
    found = sorted(model for model, account in currents(state).items() if account == name)
    if found:
        return f"new sessions on {', '.join(found)} use it"
    return "new sessions use it" if not currents(state) and state.get_meta(CURRENT) == name else None


def forget(state: State, name: str) -> None:
    """The account is gone: no session's choice names it any more, and its own settings go too."""
    for key in (PRIORITY, MUTED, MODELS):
        state.set_meta(f"{key}:{name}", "")
    state.set_meta(CURRENTS, json.dumps({m: a for m, a in currents(state).items() if a != name}))
    if state.get_meta(CURRENT) == name:
        state.set_meta(CURRENT, "")


def _set_current(state: State, model: str | None, name: str) -> None:
    if model:
        state.set_meta(CURRENTS, json.dumps({**currents(state), setting(model): name}))
    else:
        state.set_meta(CURRENT, name)


def priority(state: State, name: str) -> int:
    """The account's priority, 0 to 100: among the accounts that can take a session, the highest one gets it."""
    raw = state.get_meta(f"{PRIORITY}:{name}")
    return int(raw) if raw else DEFAULT_PRIORITY


def check_priority(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 100:
        raise ConfigError("an account's priority is a whole number from 0 to 100; the higher one wins")
    return value


def set_priority(state: State, name: str, value: int) -> None:
    state.set_meta(f"{PRIORITY}:{name}", str(check_priority(value)))


def muted(state: State, name: str) -> bool:
    """Whether the person muted the account: it stays added, and vahtovik starts no session on it."""
    return bool(state.get_meta(f"{MUTED}:{name}"))


def set_muted(state: State, name: str, value: bool) -> None:
    state.set_meta(f"{MUTED}:{name}", "1" if value else "")


def in_use(cfg: Config, state: State) -> list[str]:
    """The accounts that vahtovik may start a session on: the ones with a token that are not muted."""
    return [name for name in usable(cfg) if not muted(state, name)]


def _levels(cfg: Config, state: State, model: str | None, now: datetime) -> dict[str, float | None]:
    """How full each account that may get a session now is, for a session with this model setting (level)."""
    return {name: level(cfg, state, name, model, now) for name in in_use(cfg, state) if not held(state, name, now)}


def takes(cfg: Config, state: State, reserve: bool = False, model: str | None = None,
          now: datetime | None = None) -> bool:
    """Whether an account can take a session with this model setting that starts now. It says what pick would,
    and chooses no account, so it changes nothing."""
    if cfg.claude.auth != "subscription":
        return True
    line = 100 if reserve else cfg.usage.switch_at
    levels = _levels(cfg, state, model, now or datetime.now(timezone.utc))
    return any(percent is None or percent < line for percent in levels.values())


def pick(cfg: Config, state: State, reserve: bool = False, model: str | None = None,
         now: datetime | None = None) -> str | None:
    """The account for a session with this model setting that starts now, or None when it has to wait. `reserve`:
    the session is one of vahtovik's own or a person opened it, so it may use the last percents of an account.
    Among the accounts below the line, the highest priority wins; among those, the current one stays; then the one
    with the most free usage."""
    levels = _levels(cfg, state, model, now or datetime.now(timezone.utc))
    free = [name for name, percent in levels.items() if percent is None or percent < cfg.usage.switch_at]
    first = [name for name in free if priority(state, name) == max(priority(state, n) for n in free)]
    before = current(state, model)
    if before in first:
        if model and currents(state).get(setting(model)) != before:
            _set_current(state, model, before)  # from now on this setting keeps its own account
        return before
    if first:
        best = min(first, key=lambda name: (levels[name] is None, levels[name] or 0, name))
        _set_current(state, model, best)
        if before:
            of, them = (f" on `{setting(model)}`", " for them") if model else ("", "")
            if before in free:
                why = "has a lower priority"
            elif before in levels:
                why = f"is at {describe(levels[before])}{them}"
            else:
                why = "rests after a limit, is muted, or is gone"
            log.warning("Claude accounts: new sessions%s use account %s now (%s); account %s %s", of, best,
                        describe(levels[best]), before, why)
        return best
    if reserve:
        left = [name for name, percent in levels.items() if percent is not None and percent < 100]
        if left:
            return min(left, key=lambda name: (-priority(state, name), levels[name], name))
    return None


def describe(percent: float | None) -> str:
    return "usage unknown" if percent is None else f"{round(percent)}%"


def waits(cfg: Config, state: State, reserve: bool = False, model: str | None = None) -> str | None:
    """Why a session with this model setting cannot start now, or None when it can."""
    if cfg.claude.auth != "subscription":
        return None
    if not usable(cfg):
        return f"no Claude account: run `{ADD}`"
    if not in_use(cfg, state):
        return "every Claude account is muted: unmute one with `vahtovik account unmute <name>`"
    if pick(cfg, state, reserve, model) is None:
        line = 100 if reserve else cfg.usage.switch_at
        return f"every Claude account is at {line}% or more{' for them' if model else ''}, or rests after a limit"
    return None
