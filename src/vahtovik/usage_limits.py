"""Warn the person when the Claude plan's usage limits fill up.

At the start of a run, once `usage.every` has passed, vahtovik asks Claude Code how full the plan's limits are
(Claude.plan_usage): the 5-hour limit, the weekly limit for all models, and the weekly limits of single models.
Each limit gets one warning at each percent of `usage.warn_at` that it passes, until it resets. A limit that passes
several percents between two checks gets one warning, at the highest. The warnings go to the `notices` channels, by
default to every input channel that is not limited. Each account (accounts.py) has limits of its own, and each is
checked on its own, with the login in its folder. The numbers also decide which account a new session gets.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone

from . import accounts, delivery
from .claude_session import Claude, UsageError
from .config import Config
from .state import State
from .util import utc_iso

log = logging.getLogger(__name__)

SUBJECT = "Claude usage"
NAMES = {"session": "the 5-hour limit", "weekly_all": "the weekly limit for all models"}
# Older answers have no `limits` rows: these fields instead, as (kind, model) of the row each stands for.
OLD_FIELDS = {"five_hour": ("session", None), "seven_day": ("weekly_all", None),
              "seven_day_opus": ("weekly_scoped", "Opus"), "seven_day_sonnet": ("weekly_scoped", "Sonnet")}
RESET_MARGIN = timedelta(minutes=1)  # a limit's reset time moves by a second or so from one answer to the next
LOGIN_EVERY = timedelta(hours=6)  # how often vahtovik looks when the login in an account's folder ends
# one warning when the login has ended, and one each time it comes this close to its end; the nearest step first
LOGIN_STEPS = (("ended", timedelta(0)), ("a day", timedelta(days=1)), ("5 days", timedelta(days=5)))


@dataclass
class Meter:
    key: str  # the same for a limit from check to check: its kind, and the model of a single-model limit
    name: str  # for people, such as "the 5-hour limit"
    percent: float
    resets_at: str | None  # ISO time
    # Claude's label of the model that a single-model limit is for, such as "Fable": the limit counts only for
    # sessions that use that model (accounts.applies). None: the limit counts for every session.
    model: str | None = None


def _meter(kind: str, label: str | None, percent: object, resets_at: object, model: str | None = None) -> Meter | None:
    if isinstance(percent, bool) or not isinstance(percent, (int, float)):
        return None
    if label:
        name = f"the {'weekly ' if kind.startswith('weekly') else ''}{label} limit"
    else:
        name = NAMES.get(kind, f"the {kind.replace('_', ' ')} limit")
    return Meter(f"{kind}:{label}" if label else kind, name, float(percent),
                 resets_at if isinstance(resets_at, str) else None, model)


def meters(rate_limits: dict) -> list[Meter]:
    """The limits in Claude Code's answer: its `limits` rows, or its older fields when it has no rows."""
    found = []
    rows = rate_limits.get("limits")
    if isinstance(rows, list):
        for row in rows:
            if not isinstance(row, dict):
                continue
            scope = row.get("scope") if isinstance(row.get("scope"), dict) else {}
            model, surface = (str(part["display_name"]) if isinstance(part, dict) and part.get("display_name")
                              else None for part in (scope.get("model"), scope.get("surface")))
            found.append(_meter(str(row.get("kind") or "usage"), model or surface, row.get("percent"),
                                row.get("resets_at"), model))
    else:
        for field, (kind, label) in OLD_FIELDS.items():
            window = rate_limits.get(field)
            if isinstance(window, dict):
                found.append(_meter(kind, label, window.get("utilization"), window.get("resets_at"), label))
    return [m for m in found if m]


def logins(cfg: Config) -> list[str]:
    """The accounts whose limits vahtovik checks."""
    return cfg.account_names() if cfg.claude.auth == "subscription" else []


def _key(name: str, account: str) -> str:
    """The state key of an account."""
    return f"{name}:{account}"


def _of(account: str) -> str:
    return f" of account {account}"


def check(cfg: Config, state: State, claude: Claude, dry_run: bool = False) -> None:
    """For each account, ask Claude Code for the usage once `usage.every` has passed, and warn about the limits
    that passed a level."""
    if not cfg.usage.every:
        return
    for account in logins(cfg):
        check_account(cfg, state, claude, account, dry_run)


def check_account(cfg: Config, state: State, claude: Claude, account: str, dry_run: bool = False,
                  now_anyway: bool = False) -> None:
    """Ask for the account's usage. `now_anyway`: also before `usage.every` has passed, as after a session on it
    failed."""
    now = datetime.now(timezone.utc)
    last = state.get_meta(_key("usage_checked_at", account))
    if last and datetime.fromisoformat(last) + cfg.usage.every > now and not now_anyway:
        return
    state.set_meta(_key("usage_checked_at", account), utc_iso(now))
    try:
        rate_limits, models = claude.plan_usage(account)
    except UsageError as exc:
        if not state.get_meta(_key("usage_error", account)):  # one line until a check works again
            log.error("Failed checking Claude usage%s: %s", _of(account), exc)
        state.set_meta(_key("usage_error", account), str(exc) or "failed")
        return
    if state.get_meta(_key("usage_error", account)):
        log.info("Checked Claude usage%s again after a failure", _of(account))
        state.set_meta(_key("usage_error", account), "")
    if models is not None:  # what each model setting stands for on the account (accounts.families)
        state.set_meta(_key(accounts.MODELS, account), json.dumps(models))
    found = meters(rate_limits) if rate_limits else []
    state.set_meta(_key("usage_last", account),
                   json.dumps({"at": utc_iso(now), "meters": [asdict(m) for m in found]}))
    warnings = _warnings(cfg, state, account, found, now)
    if not warnings:
        return
    targets = cfg.notice_channels()
    if not targets:
        log.warning("Skipped Claude usage warning%s: no channel to send it to; see notices in vahtovik.yaml",
                    _of(account))
    subject = f"{SUBJECT}, account {account}"
    for channel in targets:
        delivery.notice(cfg, state, channel, subject, "\n".join(warnings), dry_run=dry_run)


def check_logins(cfg: Config, state: State, claude: Claude, dry_run: bool = False) -> None:
    """Warn the `notices` channels before the login in an account's folder ends, and when it has ended: once at
    each step. A login lasts about a month, and without it vahtovik cannot see the account's usage. vahtovik looks
    every LOGIN_EVERY."""
    now = datetime.now(timezone.utc)
    for account in logins(cfg) if cfg.usage.every else []:
        last = state.get_meta(_key("login_checked_at", account))
        if last and datetime.fromisoformat(last) + LOGIN_EVERY > now:
            continue
        state.set_meta(_key("login_checked_at", account), utc_iso(now))
        status = claude.login(account)
        if status is None:
            continue  # no answer: the next look tells
        ends = when(status.get("loginExpiresAt"))
        left = (ends - now) if ends else None
        step = next((s for s, span in LOGIN_STEPS if not status.get("loggedIn") or (left is not None and left <= span)),
                    "")
        before = state.get_meta(_key("login_warned", account)) or ""
        state.set_meta(_key("login_warned", account), step)
        order = [s for s, _ in LOGIN_STEPS]
        if not step or (before in order and order.index(before) <= order.index(step)):
            continue  # nothing new to say
        renew = (f"Renew it in your own terminal: `vahtovik account add {account} --login`. Sessions still run on "
                 "the account with its token, but without the login vahtovik cannot see its usage, and leaves the "
                 "account only when a session hits the limit.")
        if step == "ended":
            text = f"The login of Claude account {account} has ended. {renew}"
        else:
            text = (f"The login of Claude account {account} ends {ends.astimezone():%a %d %b at %H:%M}, "
                    f"{_wait(left.total_seconds())}. {renew}")
        log.warning("Claude accounts: %s", text.split(". ")[0])
        for channel in cfg.notice_channels():
            delivery.notice(cfg, state, channel, f"{accounts.SUBJECT}, account {account}", text, dry_run=dry_run)


def _warnings(cfg: Config, state: State, account: str, found: list[Meter], now: datetime) -> list[str]:
    """A line for each limit that passed a level of `usage.warn_at` since its last warning. Keeps the levels."""
    before = json.loads(state.get_meta(_key("usage_warned", account)) or "{}")
    warned, lines = {}, []
    for meter in found:
        level = int((before.get(meter.key) or {}).get("level") or 0)
        reset = when((before.get(meter.key) or {}).get("resets_at"))
        if level and (meter.percent < level or (reset and reset + RESET_MARGIN < now)):
            level = 0  # the limit has reset since its last warning
        passed = [p for p in cfg.usage.warn_at if level < p <= meter.percent]
        if passed:
            level = passed[-1]
            lines.append(text(meter, level, now))
            log.warning("Claude usage%s: %s is at %d%%, past %d%%; %s", _of(account), meter.name,
                        round(meter.percent), level, resets(meter, now))
        warned[meter.key] = {"level": level, "resets_at": meter.resets_at}
    state.set_meta(_key("usage_warned", account), json.dumps(warned))
    return lines


def text(meter: Meter, level: int, now: datetime) -> str:
    """A warning's line, such as "The 5-hour limit is at 91% (past 90%). It resets today at 18:20, in 3 hours 11
    minutes." """
    name = meter.name[0].upper() + meter.name[1:]
    return f"{name} is at {round(meter.percent)}% (past {level}%). It {resets(meter, now)}."


def resets(meter: Meter, now: datetime) -> str:
    """When the limit resets, in local time: "resets today at 18:20, in 3 hours 11 minutes"."""
    at = when(meter.resets_at)
    if at is None:
        return "has no reset time"
    local, today = at.astimezone(), now.astimezone().date()
    days = (local.date() - today).days
    day = {0: "today", 1: "tomorrow", -1: "yesterday"}.get(days) or local.strftime("on %a %d %b")
    if at <= now:
        return f"reset {day} at {local:%H:%M}"  # for `vahtovik status` after an old check
    return f"resets {day} at {local:%H:%M}, {_wait((at - now).total_seconds())}"


def _wait(seconds: float) -> str:
    minutes = max(0, round(seconds / 60))
    days, hours, minutes = minutes // 1440, minutes % 1440 // 60, minutes % 60
    if days:
        parts = [(days, "day"), (hours, "hour")]
    elif hours:
        parts = [(hours, "hour"), (minutes, "minute")]
    else:
        return f"in {minutes} minute{'' if minutes == 1 else 's'}"
    return "in " + " ".join(f"{n} {word}{'' if n == 1 else 's'}" for n, word in parts if n)


def when(value: object) -> datetime | None:
    """A reset time of Claude Code's answer."""
    try:
        at = datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None
    return at if at is None or at.tzinfo else at.replace(tzinfo=timezone.utc)


def last(state: State, account: str) -> tuple[datetime, list[Meter]] | None:
    """The account's limits at its last check that worked."""
    raw = state.get_meta(_key("usage_last", account))
    if not raw:
        return None
    data = json.loads(raw)
    return datetime.fromisoformat(data["at"]), [Meter(**m) for m in data["meters"]]


def used_now(cfg: Config, state: State, account: str, now: datetime) -> list[tuple[Meter, float]] | None:
    """Each limit of the account and the percent it has used, at its last usage check; a limit that has reset
    since then has used nothing. None without fresh numbers, which accounts.level does not count either."""
    found = last(state, account)
    if not found or not found[1] or now - found[0] > max(accounts.STALE, 3 * cfg.usage.every):
        return None
    numbers = []
    for meter in found[1]:
        reset = when(meter.resets_at)
        numbers.append((meter, 0.0 if reset and reset <= now else min(100.0, max(0.0, meter.percent))))
    return numbers


def label(meter: Meter) -> str:
    """A limit's short name: "5-hour", "weekly", "weekly Fable"."""
    if meter.key == "session":
        return "5-hour"
    if meter.key == "weekly_all":
        return "weekly"
    return meter.name.removeprefix("the ").removesuffix(" limit")


def failure(state: State, account: str) -> str:
    """The error of the account's last check, when that check failed."""
    return state.get_meta(_key("usage_error", account)) or ""
