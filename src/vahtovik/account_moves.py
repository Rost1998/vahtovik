"""Keep sessions off a Claude account that is full (accounts.py).

- A worker whose session window is open on an account at 100 percent, or whose session stopped at a limit, is
  moved: vahtovik closes the window and opens the session again on another account, with a fixed message to go on.
  The conversation is the same, and a move is not a failed attempt. A worker that is idle and done only has its
  window closed: its next turn takes an account as any turn does.
- A worker with several models (workers.models_of) whose model no account can take goes on the same way with the
  next of its models that an account can take: that may be the same account, when only the limit of the one
  model is full.
- A session of vahtovik's own that fails for its account's reasons runs again at once on another account.
- When no account can take new work, vahtovik says so once, and moves the stopped workers as soon as one can.

What says that an account is full: its usage numbers, which vahtovik asks for at once when a session on the account
fails. No error text is parsed. Claude Code names the kind of a failed request (the `StopFailure` hook of worker
sessions, and the HTTP status of a print-mode session); vahtovik uses it only for an account without usage numbers,
and for a rejected token.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

from . import accounts, delivery, knowledge, usage_limits, windows, workers
from .claude_session import Claude, SessionResult, SessionSpec
from .config import Config, ConfigError
from .state import State
from .tmux import Tmux, TmuxError, Window

log = logging.getLogger(__name__)

LIMIT_ERRORS = ("rate_limit", "billing_error")  # Claude Code's names for a request that a plan's limits refused
TOKEN_ERRORS = ("authentication_failed",)  # and for a login that was rejected
STATUS_ERRORS = {429: "rate_limit", 402: "billing_error", 401: "authentication_failed"}  # the same, in print mode
STOPPED = "stopped at a limit"  # a window's failure once vahtovik found that its account could not go on
DONE = ("finished", "scheduled", "waiting")  # statuses of an agent that is done, once it is idle
CLOSE_WAIT = 10.0  # seconds for a closed window to let go of its worker
GO_ON = ("Nothing else changed: your conversation, your folder and your task are the same. Go on where you "
         "stopped. If a command or background work was running, check what became of it first. Then finish by your "
         "rules, and end with `vahtovik turn finished`, `vahtovik turn scheduled`, `vahtovik turn waiting --question "
         "\"...\"` or `vahtovik turn background --reason \"...\"`.")
MOVED = ("vahtovik: your session runs on another Claude account now, because the usage limit of the earlier one is "
         "full. " + GO_ON)
MOVED_MODEL = ("vahtovik: your session runs with the model `{model}` now, because the usage limit of the model "
               "`{before}` is full. " + GO_ON)


def full(cfg: Config, state: State, name: str, model: str | None = None, now: datetime | None = None) -> bool:
    """Whether the account can take no session with this model setting now: a limit that counts for it is at 100
    percent, or the account rests after a limit."""
    percent = accounts.level(cfg, state, name, model, now)
    return accounts.held(state, name, now) or (percent is not None and percent >= 100)


def cannot_go_on(cfg: Config, state: State, claude: Claude, name: str, error: str | None,
                 model: str | None = None) -> bool:
    """A session with this model setting failed on the account, with Claude Code's name for the failed request, if
    it gave one. Ask for the account's usage now, and say whether such sessions cannot go on with the account."""
    usage_limits.check_account(cfg, state, claude, name, now_anyway=True)
    if error in TOKEN_ERRORS:
        accounts.hold(state, name)
        log.error("Claude accounts: Claude rejected the token of account %s; it rests for %s. If this goes on, make "
                  "a new token: `vahtovik account add %s --token`", name, _hours(accounts.HOLD), name)
        return True
    percent = accounts.level(cfg, state, name, model)
    if percent is not None:
        return percent >= 100
    if error in LIMIT_ERRORS:  # no numbers, as after its login ended: Claude Code's word counts
        accounts.hold(state, name)
        log.warning("Claude accounts: a session on account %s hit a usage limit, and the account has no usage "
                    "numbers; it rests for %s", name, _hours(accounts.HOLD))
        return True
    return False


def _hours(span) -> str:
    hours = span.total_seconds() / 3600
    return f"{hours:g} hour{'' if hours == 1 else 's'}"


def run_session(cfg: Config, state: State, claude: Claude, spec: SessionSpec, raw_dir: Path,
                reserve: bool = False) -> SessionResult:
    """Run a print-mode session. If it fails and its account turns out to be full, run it again on another one."""
    result = claude.run(spec, raw_dir)
    if result.ok or not spec.account or result.schema_error or result.session_missing or result.timed_out:
        return result
    model = spec.settings.model
    if not cannot_go_on(cfg, state, claude, spec.account, STATUS_ERRORS.get(result.api_error_status), model):
        return result
    other = accounts.pick(cfg, state, reserve, model)
    if other in (None, spec.account):
        return result
    log.warning("%s: Ran the session again on Claude account %s: account %s cannot go on (%s)", spec.scope, other,
                spec.account, result.error)
    spec.account = other
    again = claude.run(spec, raw_dir)
    again.cost_usd += result.cost_usd
    again.duration_s += result.duration_s
    return again


def move_workers(cfg: Config, state: State, tmux: Tmux, claude: Claude) -> int:
    """Move every worker whose open session window is on an account that is full for the session's model, or
    whose session stopped at a limit. Returns how many windows were closed for it."""
    if cfg.claude.auth != "subscription":
        return 0
    verdicts: dict[tuple, bool] = {}
    moved = 0
    for window in tmux.windows():
        record, row = state.window_record(window.worker), state.worker(window.worker)
        if not record or not row or not record["account"] or record["ended_at"] or row["role"] not in cfg.roles:
            continue
        account, failure, model = record["account"], record["failure"], record["model"]
        if failure and failure != STOPPED:  # Claude Code ended the agent's turn with an error: was it the account?
            if (account, model) not in verdicts:
                verdicts[account, model] = cannot_go_on(cfg, state, claude, account, failure, model)
            failure = STOPPED if verdicts[account, model] else None  # None: the watchdog looks after the session
            state.window_failed(window.worker, failure)
        if failure != STOPPED and not full(cfg, state, account, model):
            continue
        if window.clients:
            continue  # a person is looking: vahtovik never takes a window away from them
        moved += move(cfg, state, tmux, claude, row, window, account)
    return moved


def stopped_at_limit(cfg: Config, state: State, tmux: Tmux, claude: Claude, row, window: Window) -> bool:
    """The watchdog saw the worker's session stand at a usage limit. Returns whether the session was moved."""
    record = state.window_record(row["id"])
    account = record["account"] if record else None
    if not account:
        return False
    usage_limits.check_account(cfg, state, claude, account, now_anyway=True)
    if accounts.level(cfg, state, account, record["model"]) is None:  # no numbers: the screen counts
        accounts.hold(state, account)
    state.window_failed(row["id"], STOPPED)
    return bool(move(cfg, state, tmux, claude, row, window, account))


def move(cfg: Config, state: State, tmux: Tmux, claude: Claude, row, window: Window, account: str) -> int:
    """Close the worker's window, and open its session again unless its agent was done: on another account, or
    with the next of the worker's models that an account can take (workers.settings_of). Returns 1 if the window
    was closed, 0 if the worker has to wait."""
    with windows.starting(cfg):
        return _move(cfg, state, tmux, claude, row, window, account)


def _move(cfg: Config, state: State, tmux: Tmux, claude: Claude, row, window: Window, account: str) -> int:
    label, record = workers.label(row), state.window_record(row["id"])
    done = bool(row["idle"]) and row["status"] in DONE
    if not done and workers.waits(cfg, state, row):
        return 0  # no account can take a session with any of its models now: a later run moves it
    if not done and not claude.session_exists(row["session_id"]):
        return 0  # its session has not taken its first prompt yet, so there is no conversation to go on with
    tmux.close(window.id)
    deadline = time.monotonic() + CLOSE_WAIT
    while workers.is_busy(cfg, row) and time.monotonic() < deadline:
        time.sleep(0.1)
    if done:
        log.info("%s: Closed the session window: its Claude account %s is full, and the agent was done", label,
                 account)
        return 1
    try:
        spec, note = workers.spec_for(cfg, claude, state, row)
        before, model = record["model"], spec.settings.model
        other = bool(before) and accounts.setting(before) != accounts.setting(model)
        moved = MOVED_MODEL.format(model=model, before=before) if other else MOVED
        spec.prompt = f"{note}\n\n{moved}" if note else moved
        turn = state.latest_turn(row["id"])
        if turn and not turn["finished_at"]:
            spec.env["VAHTOVIK_TURN"] = turn["id"]  # the agent ends the same turn
            if other and turn["snapshot"]:  # the agent knows its model now: its next turn names only a change
                state.set_turn_snapshot(turn["id"], {**json.loads(turn["snapshot"]),
                                                     "settings": workers.settings_key(spec.settings)})
        window_id = windows.launch(cfg, state, tmux, claude, spec, record["purpose"] or "resume", record["turn_id"])
    except (ConfigError, knowledge.SkillError, TmuxError) as exc:
        log.error("%s: Closed the session window on the full Claude account %s, but could not open the session "
                  "again: %s; the watchdog will", label, account, exc)
        return 1
    if other:
        log.warning("%s: Went on in the same turn with the model `%s`, since no Claude account can take its "
                    "session on `%s`: %s, tmux window %s", label, model, before, workers.describe(spec, note),
                    window_id)
    else:
        log.warning("%s: Moved the session from Claude account %s, which is full, to account %s: %s, tmux window "
                    "%s", label, account, spec.account, workers.describe(spec, note), window_id)
    return 1


def announce(cfg: Config, state: State, tmux: Tmux, models: list[str], dry_run: bool = False) -> dict[str, str]:
    """Which work waits now for a Claude account: model setting -> why. `models`: the model settings of the work
    that is due, the monitoring and the worker turns; the workers that stopped at a limit count too. When work on
    a model starts to wait, and when it can start again, the journal gets a line and the `notices` channels a
    message."""
    before = _waiting(state)
    for window in tmux.windows() if cfg.claude.auth == "subscription" else []:
        record = state.window_record(window.worker)
        if record and record["failure"] == STOPPED and record["model"]:
            models = [*models, record["model"]]
    asked = dict.fromkeys([*before, *(accounts.setting(m) for m in models)])
    waiting = {m: reason for m in asked if (reason := accounts.waits(cfg, state, model=m))}
    if waiting == before:
        return waiting
    state.set_meta(accounts.WAITING, json.dumps(waiting))
    started, ended = [m for m in waiting if m not in before], [m for m in before if m not in waiting]
    lines = []
    for model in started:
        log.error("Claude accounts: new work waits for sessions on `%s`: %s", model, waiting[model])
        lines.append(f"New work waits for sessions on `{model}`: {waiting[model]}.")
    if started:
        lines += [*_lines(cfg, state), "Worker turns and monitoring start again when an account can take them. "
                                       "Channel answers and the watchdog go on while an account is below 100%."]
    for model in ended:
        log.info("Claude accounts: new work on `%s` starts again, on account %s", model,
                 accounts.current(state, model))
        lines.append(f"New work on `{model}` starts again, on account {accounts.current(state, model)}.")
    for channel in cfg.notice_channels() if lines else []:
        delivery.notice(cfg, state, channel, accounts.SUBJECT, "\n".join(lines), dry_run=dry_run)
    return waiting


def _waiting(state: State) -> dict[str, str]:
    try:
        found = json.loads(state.get_meta(accounts.WAITING) or "{}")
    except ValueError:  # from before waiting was per model
        return {}
    return found if isinstance(found, dict) else {}


def waiting_text(state: State) -> list[str]:
    """What waits now, for `vahtovik status` and the journal."""
    return [f"sessions on `{model}`: {reason}" for model, reason in _waiting(state).items()]


def _lines(cfg: Config, state: State) -> list[str]:
    """One line per account: its limits at the line for new work, and when each resets."""
    now, lines = datetime.now(timezone.utc), []
    for name in accounts.names(cfg):
        if not accounts.token(cfg, name):
            lines.append(f"- {name}: no token")
            continue
        found = usage_limits.last(state, name)
        meters = found[1] if found and accounts.level(cfg, state, name, now=now) is not None else []
        high = [m for m in meters if m.percent >= cfg.usage.switch_at
                and not ((reset := usage_limits.when(m.resets_at)) and reset <= now)]
        text = "; ".join(f"{m.name} is at {round(m.percent)}%, {usage_limits.resets(m, now)}" for m in high) or (
            f"no limit at {cfg.usage.switch_at}%" if meters else "usage unknown")
        lines.append(f"- {name}: {text}" + ("; it rests after a limit" if accounts.held(state, name, now) else ""))
    return lines
