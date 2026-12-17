"""Operations for the person, the vahtovik agent and the workers: the `vahtovik worker ...`, `artifact add` and
`tell` commands.

They change workers only through the database and vahtovik's own file helpers. Merging, splitting and archiving
hold the locks of the workers they change, so no turn, window or other command uses those workers meanwhile."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import jsonschema

from . import artifacts, context_file, inbox, statuses, workers
from .config import Config, ConfigError, check_effort, parse_interval, parse_moment
from .stages.worker_turn import MAX_ATTEMPTS
from .state import State
from .tmux import Tmux
from .util import LockBusy, headings_down, human, load_schema, plural, utc_iso, write_atomic

log = logging.getLogger(__name__)


def _sender(env: Mapping[str, str]) -> str:
    """Who a message comes from: the worker the command runs in, or the person (also through a channel)."""
    return f"worker:{env['VAHTOVIK_WORKER']}" if env.get("VAHTOVIK_WORKER") else "person"


# spawning and seeing workers

def spawn(cfg: Config, state: State, ref: str, skills: list[str] = (), title: str | None = None,
          message: str | None = None, watch: bool = False, env: Mapping[str, str] = os.environ,
          model: str | None = None, effort: str | None = None) -> list[str]:
    """Spawn a worker, <role>/<key>. Inside a worker, that worker is its parent, and with `watch` it watches the
    new worker. With a model or an effort, the new worker has that one over its role's; the model may be several,
    separated by commas (workers.models_of). With a message, the new worker starts with it at the next run;
    without one, it waits for artifacts or messages."""
    role, key = workers.parse_new(ref)
    spawned_by, parent = workers.spawned_by_env(env)
    if watch and parent is None:
        raise ConfigError("--watch makes the spawner watch the new worker, and only a worker can watch: spawn from "
                          "inside one, or run `vahtovik worker watch <worker> --watcher <worker>` afterwards")
    row = workers.create(cfg, state, role, key, title or "", spawned_by, parent, list(skills), model, effort)
    if watch:
        state.add_watch(parent, row["id"])
    own = " and ".join(f"{k} {row[k]}" for k in ("model", "effort") if row[k])
    lines = [f"spawned worker {workers.name(row)} ({role}/{key})" + (f", with its own {own}" if own else "")]
    if message and message.strip():
        inbox.send(state, row, _sender(env), message)
        lines.append("it starts with the message at the next run")
    else:
        lines.append("it waits for artifacts or a message")
    if watch:
        lines.append(f"you watch it: {WATCH}")
    return lines


# a worker's own model and effort

def settings_text(cfg: Config, state: State, row) -> str:
    """The model and effort of the worker's session, and which of them are its own. For a worker with several
    models: all of them, and the one that a session would start with now."""
    settings, models = workers.settings_of(cfg, state, row), workers.models_of(cfg, row)
    own = " (its own)" if row["model"] else ""
    model = f"model {settings.model}{own}" if len(models) == 1 else (
        f"models {', '.join(models)}{own}, now {settings.model}")
    return f"{model}; effort {settings.effort or 'not set'}" + (" (its own)" if row["effort"] else "")


def set_settings(cfg: Config, state: State, ref: str, model: str | None = None, effort: str | None = None,
                 env: Mapping[str, str] = os.environ) -> list[str]:
    """Give a worker its own model or effort, over its role's; the value `role` gives it its role's again. The
    model may be several, separated by commas (workers.models_of). Claude Code takes both when a session starts,
    so the change counts from the next start of the worker's session; until then no messages are typed into its
    open window (workers.has_changes)."""
    if model is None and effort is None:
        raise ConfigError(f"give --model, --effort or both; the value `{ROLE_SETTING}` gives the worker its role's "
                          "again")
    row = workers.resolve(cfg, state, ref)
    new = {"model": row["model"], "effort": row["effort"]}
    if model is not None:
        if not model.strip():
            raise ConfigError(f"--model: give a model, or `{ROLE_SETTING}` for the role's")
        new["model"] = None if model.strip() == ROLE_SETTING else workers.own_models(model)
    if effort is not None:
        new["effort"] = None if effort.strip() == ROLE_SETTING else check_effort(effort.strip(), "--effort")
    state.set_worker_settings(row["id"], new["model"], new["effort"])
    row = state.worker(row["id"])
    text = settings_text(cfg, state, row)
    who = workers.describe_spawner(state, workers.spawned_by_env(env)[0])
    log.info("%s: Model and effort set by %s: %s", workers.label(row), who, text)
    return [f"{workers.name(row)}: {text}",
            "it counts from the next start of its session: a turn that works now keeps the earlier ones, and so "
            "does an open window, whose messages wait for the worker's next turn"]


# watching: a watcher hears each time the worker it watches stops working (worker_status.notify_watchers)

ROLE_SETTING = "role"  # as a model or an effort of `worker set`: the worker's role's again
WATCH = "vahtovik tells you each time it ends a turn, needs a person, or fails for good"


def _watcher(cfg: Config, state: State, watcher: str | None, env: Mapping[str, str]):
    """The worker that watches: the one named, or the one the command runs in."""
    if watcher:
        return workers.resolve(cfg, state, watcher)
    row = state.worker(env["VAHTOVIK_WORKER"]) if env.get("VAHTOVIK_WORKER") else None
    if row is None or row["archived_at"]:
        raise ConfigError("name the worker that watches with --watcher <worker>")
    return row


def watch(cfg: Config, state: State, refs: list[str], watcher: str | None = None,
          env: Mapping[str, str] = os.environ) -> list[str]:
    """Make a worker watch other workers: the worker the command runs in, or the one named by `watcher`. Refuses a
    watch that would close a loop, in which each end of a turn would give the next worker a turn, forever."""
    who = _watcher(cfg, state, watcher, env)
    lines = []
    for ref in refs:
        row = workers.resolve(cfg, state, ref)
        if row["id"] == who["id"]:
            raise ConfigError(f"{workers.name(who)} cannot watch itself")
        path = state.watch_path(row["id"], who["id"])
        if path:
            chain = " watches ".join(workers.name(state.worker(i)) for i in path)
            raise ConfigError(f"{workers.name(who)} cannot watch {workers.name(row)}: {chain} already, so they would "
                              "wake each other without end")
        state.add_watch(who["id"], row["id"])
        log.info("%s: Watches %s now", workers.label(who), workers.name(row))
        lines.append(f"{workers.name(who)} watches {workers.name(row)} now: {WATCH}")
        lines.append(f"  it is {status_text(row, REASON_SHOWN)} now: {doing(state, row)[:300]}")
    return lines


def unwatch(cfg: Config, state: State, refs: list[str], watcher: str | None = None,
            env: Mapping[str, str] = os.environ) -> list[str]:
    """End watches of a worker: the worker the command runs in, or the one named by `watcher`."""
    who = _watcher(cfg, state, watcher, env)
    lines = []
    for ref in refs:
        row = workers.resolve(cfg, state, ref)
        if state.remove_watch(who["id"], row["id"]):
            log.info("%s: Stopped watching %s", workers.label(who), workers.name(row))
            lines.append(f"{workers.name(who)} does not watch {workers.name(row)} any more")
        else:
            lines.append(f"{workers.name(who)} did not watch {workers.name(row)}")
    return lines


REASON_SHOWN = 80  # the characters of a status reason that a list shows; `worker show` and `status -v` show all


def _ago(value: str | None) -> str:
    return human(datetime.fromisoformat(value)) if value else "never"


def status_with_reason(row, limit: int | None = None) -> str:
    """A worker's status and, in brackets, its reason: what the worker waits for, or what is wrong with it.
    "scheduled (waiting for the merge request)". `limit` cuts a long reason."""
    reason = " ".join((row["status_reason"] or "").split())
    if limit and len(reason) > limit:
        reason = reason[:limit - 3].rstrip() + "..."
    return statuses.shown(row) + (f" ({reason})" if reason else "")


def status_text(row, limit: int | None = None) -> str:
    """A worker's status for people: "scheduled (waiting for the merge request), next turn 2026-11-24 18:00",
    "blocked (waiting for a person's answer), 2 questions", "failed (...)"."""
    text = status_with_reason(row, limit)
    questions = len(json.loads(row["questions"] or "[]")) if row["status"] == "blocked" else 0
    if questions:  # a person's own status like `blocked` may have none
        text += f", {plural(questions, 'question')}"
    if row["scheduled_at"]:
        text += f", next turn {_ago(row['scheduled_at'])}"
    if row["archived_at"]:
        text = f"archived {_ago(row['archived_at'])}: {row['archive_reason']}"
    return text


FINISHED_SHOWN = timedelta(days=1)  # status and the web page show a finished worker this long among the others


def finished_long_ago(row) -> bool:
    """Whether a worker finished more than FINISHED_SHOWN ago: `vahtovik status` leaves it out, unless --all, and
    the web page puts it in its drop-down list. An `idle` worker never finished: it stays."""
    since = utc_iso(datetime.now(timezone.utc) - FINISHED_SHOWN)
    return (row["status"] == "finished" and row["variant"] != "idle"
            and (row["status_at"] or row["updated_at"]) < since)


@dataclass(frozen=True)
class Fact:
    """A fact about a worker for people, as `vahtovik gui` and `vahtovik board` show it."""
    label: str
    text: str  # plain text; lines apart by newlines
    workers: tuple[str, ...] = ()  # the ids of the workers it names, which the text lists as "name (status)"


def facts(cfg: Config, state: State, row) -> list[Fact]:
    """All that vahtovik knows about a worker, a fact with nothing to say left out."""
    found = [Fact("Doing", doing(state, row))]
    status = status_with_reason(row)
    if row["status_at"]:
        status += f", since {human(datetime.fromisoformat(row['status_at']))}"
    found.append(Fact("Status", status))
    if row["archived_at"]:
        found.append(Fact("Archived", f"{human(datetime.fromisoformat(row['archived_at']))}: "
                                      f"{row['archive_reason']}"))
    if row["merged_into"]:
        found.append(_workers_fact(state, "Merged into", [row["merged_into"]]))
    questions = json.loads(row["questions"] or "[]") if row["status"] == "blocked" else []
    if questions:
        found.append(Fact("Questions", "\n".join(questions)))
    if row["scheduled_at"]:
        found.append(Fact("Next turn", f"{human(datetime.fromisoformat(row['scheduled_at']))}"
                                       + (f": {row['scheduled_reason']}" if row["scheduled_reason"] else "")))
    turn = state.latest_turn(row["id"])
    if turn:
        how = "not finished" if not turn["finished_at"] else ("finished" if turn["ok"] else f"failed: {turn['error']}")
        about = (f"{plural(len(json.loads(turn['artifact_ids'] or '[]')), 'artifact')}, "
                 f"{plural(len(json.loads(turn['message_ids'] or '[]')), 'message')}"
                 + (", scheduled" if turn["scheduled_for"] else ""))
        found.append(Fact("Turn", f"started {human(datetime.fromisoformat(turn['started_at']))}, for {about}, {how}"))
    try:
        found.append(Fact("Model", settings_text(cfg, state, row)))
    except Exception:  # noqa: BLE001 - its role is gone, or the account choice would write: leave it out
        pass
    found.append(Fact("Spawned", f"by {workers.describe_spawner(state, row['spawned_by'])} on "
                                 f"{human(datetime.fromisoformat(row['created_at']))}"))
    if row["parent"]:
        found.append(_workers_fact(state, "Parent", [row["parent"]]))
    for label, rows in (("Children", state.children(row["id"])), ("Watches", state.watched(row["id"])),
                        ("Watched by", state.watchers(row["id"]))):
        if rows:
            found.append(_workers_fact(state, label, [r["id"] for r in rows]))
    messages = state.inbox_counts(row["id"])
    if messages:
        found.append(Fact("Messages", ", ".join(f"{n} {s}" for s, n in sorted(messages.items()))))
    window = state.window_record(row["id"])
    session = row["session_id"] or "none yet"
    if window and window["account"]:
        session += f" · Claude account {window['account']}"
    found.append(Fact("Session", session))
    found.append(Fact("Folder", str(workers.folder(cfg, row))))
    return found


def _workers_fact(state: State, label: str, ids: list[str]) -> Fact:
    names = []
    for worker_id in ids:
        other = state.worker(worker_id)
        names.append(f"{workers.name(other)} ({statuses.shown(other)})" if other else worker_id)
    return Fact(label, ", ".join(names), tuple(ids))


def doing(state: State, row) -> str:
    """What a worker does, in one line: the summary of its last ended turn, or, before its first turn has ended,
    the task it was spawned with."""
    if row["summary"]:
        return " ".join(row["summary"].split())
    task = state.row("SELECT text FROM inbox WHERE worker = ? ORDER BY id LIMIT 1", row["id"])
    return f"task: {' '.join(task['text'].split())}" if task else "(no turn has ended yet)"


def list_workers(cfg: Config, state: State, role: str | None = None, status: str | None = None,
                 tree: bool = False, archived: bool = False) -> list[str]:
    """Two lines per worker: its name, role, status, who spawned it (a worker that spawned it is its parent) and
    title; then what it does."""
    if role:
        cfg.role(role)
    roles = [role] if role else (None if cfg.scope is None else cfg.scope)
    rows = [r for r in state.workers(roles, archived) if not status or statuses.shown(r) == status]
    if not rows:
        return ["no workers" + (f" of role {role}" if role else "") + (f" with status {status}" if status else "")]
    by_id = {r["id"]: r for r in rows}

    def lines_for(row, depth: int) -> list[str]:
        head = (f"{'  ' * depth}{workers.name(row)} · {row['role']} · {status_text(row, REASON_SHOWN)} · "
                f"spawned by {workers.describe_spawner(state, row['spawned_by'])} · {row['title']}")
        return [head, f"{'  ' * depth}  {doing(state, row)[:300]}"]

    if not tree:
        return [line for row in rows for line in lines_for(row, 0)]
    lines: list[str] = []

    def walk(row, depth: int) -> None:
        lines.extend(lines_for(row, depth))
        for child in rows:
            if child["parent"] == row["id"]:
                walk(child, depth + 1)

    for row in rows:
        if row["parent"] not in by_id:  # a root here: no parent, or its parent is not listed
            walk(row, 0)
    return lines


def show(cfg: Config, state: State, ref: str) -> list[str]:
    """All about one worker, also an archived one."""
    row = workers.resolve(cfg, state, ref, archived=True)
    parent = state.worker(row["parent"]) if row["parent"] else None
    children = state.children(row["id"])
    counts = {r["status"]: r["n"] for r in state.rows(
        "SELECT status, COUNT(*) AS n FROM artifacts WHERE worker = ? GROUP BY status", row["id"])}
    messages = state.inbox_counts(row["id"])
    turn = state.latest_turn(row["id"])
    lines = [
        f"worker {workers.name(row)}: {row['title']}",
        f"  role: {row['role']}; key: {row['key']}; id: {row['id']}",
        f"  status: {status_text(row)}",
    ]
    questions = json.loads(row["questions"] or "[]") if row["status"] == "blocked" else []
    lines += [f"  open question: {q}" for q in questions]
    if row["scheduled_at"]:
        lines.append(f"  scheduled turn: {_ago(row['scheduled_at'])}: {row['scheduled_reason']}")
    try:
        lines.append(f"  {settings_text(cfg, state, row)}")
    except ConfigError:  # its role is not in the config any more
        pass
    lines.append(f"  what it does: {doing(state, row)}")
    lines.append(f"  spawned by {workers.describe_spawner(state, row['spawned_by'])} on {_ago(row['created_at'])}; "
                 f"parent: {workers.name(parent) if parent else 'none'}")
    lines.append("  children: " + (", ".join(f"{workers.name(c)} ({statuses.shown(c)})" for c in children)
                                   or "none"))
    watched = state.watched(row["id"])
    lines.append("  watches: " + (", ".join(f"{workers.name(w)} ({statuses.shown(w)})" for w in watched) or "nobody")
                 + "; watched by: " + (", ".join(workers.name(w) for w in state.watchers(row["id"])) or "nobody"))
    lines.append("  artifacts: " + (", ".join(f"{n} {s}" for s, n in sorted(counts.items())) or "none")
                 + "; messages: " + (", ".join(f"{n} {s}" for s, n in sorted(messages.items())) or "none"))
    if turn:
        how = "not finished" if not turn["finished_at"] else ("finished" if turn["ok"] else f"failed: {turn['error']}")
        about = (f"{plural(len(json.loads(turn['artifact_ids'] or '[]')), 'artifact')}, "
                 f"{plural(len(json.loads(turn['message_ids'] or '[]')), 'message')}"
                 + (", scheduled" if turn["scheduled_for"] else ""))
        lines.append(f"  latest turn: {turn['id']}, started {_ago(turn['started_at'])}, for {about}, {how}")
    window = state.window_record(row["id"])
    account = f"; Claude account of its latest window: {window['account']}" if window and window["account"] else ""
    lines.append(f"  session: {row['session_id'] or 'none yet'}{account}; updated {_ago(row['updated_at'])}")
    if row["merged_into"]:
        target = state.worker(row["merged_into"])
        lines.append(f"  merged into: {workers.name(target) if target else row['merged_into']}")
    lines.append(f"  folder: {workers.folder(cfg, row)}")
    lines.append(f"  record: {workers.context_md(cfg, row)}")
    return lines


# scheduling and archiving

def schedule(cfg: Config, state: State, ref: str, after: str | None = None, at: str | None = None,
             off: bool = False, reason: str | None = None) -> list[str]:
    """Schedule the worker's next turn, `after` a while or `at` a time, or cancel it with `off`."""
    if [after is not None, at is not None, off].count(True) != 1:
        raise ConfigError("give one of --after, --at and --off")
    row = workers.resolve(cfg, state, ref)
    ref = workers.name(row)
    done = row["status"] in ("finished", "scheduled")
    if off:
        state.set_schedule(row["id"], None)
        if row["status"] == "scheduled":
            state.set_status(row["id"], "finished", variant=None if state.latest_turn(row["id"]) else "idle")
        log.info("%s: Cancelled the next scheduled turn", workers.label(row))
        return [f"{ref}: next scheduled turn: none"]
    try:
        when = parse_moment(at) if at is not None else datetime.now(timezone.utc) + parse_interval(after)
    except ConfigError as exc:
        raise ConfigError(f"{'--at' if at is not None else '--after'}: {exc}") from None
    why = (reason or "").strip() or "a check the person scheduled"
    state.set_schedule(row["id"], utc_iso(when), why)
    if done:
        state.set_status(row["id"], "scheduled", why)
    log.info("%s: Scheduled a turn for %s: %s", workers.label(row), human(when), why)
    lines = [f"{ref}: next scheduled turn: {human(when)} ({why})"]
    if not done:
        lines.append(f"{ref} is {statuses.shown(row)} now: the scheduled turn starts once it is done. If its agent "
                     "ends with `finished`, that cancels the scheduled turn.")
    return lines


@contextmanager
def _hold(cfg: Config, state: State, tmux: Tmux, rows: list):
    """Hold the locks of the workers. Refuse if one has its window open, is busy, or has an unfinished turn."""
    with ExitStack() as stack:
        for row in rows:
            name = workers.name(row)
            if tmux.window(row["id"]):
                raise ConfigError(f"{name} has its session window open; wait until vahtovik closes it, or close it")
            try:
                stack.enter_context(workers.lock(workers.folder(cfg, row)))
            except LockBusy:
                raise ConfigError(f"{name} is busy; try again in a moment") from None
            turn = state.latest_turn(row["id"])
            if turn and turn["finished_at"] is None:
                raise ConfigError(f"{name} has an unfinished turn; the watchdog ends it at the next run, try then")
        yield


def _move_folder(cfg: Config, state: State, row) -> None:
    """Move an archived worker's folder into data/archive/<role>/."""
    before = cfg.workers_dir / row["role"] / workers.name(row)
    after = workers.folder(cfg, state.worker(row["id"]))
    if before.is_dir():
        after.parent.mkdir(parents=True, exist_ok=True)
        before.rename(after)


def archive(cfg: Config, state: State, tmux: Tmux, ref: str, reason: str) -> list[str]:
    """Archive a worker: it gets no more turns, its folder goes to data/archive/<role>/, and lists leave it out.
    Its key is free for a new worker."""
    reason = reason.strip()
    if not reason:
        raise ConfigError("give --reason: why the worker is archived")
    row = workers.resolve(cfg, state, ref)
    with _hold(cfg, state, tmux, [row]):
        state.archive_worker(row["id"], reason)
    _move_folder(cfg, state, row)
    log.info("%s: Archived: %s", workers.label(row), reason)
    return [f"archived {workers.name(row)}; its folder is {workers.folder(cfg, state.worker(row['id']))}"]


# merging and splitting

def _move_file(cfg: Config, row, filename: str, target) -> None:
    """Move an artifact file to the target worker, with the target's name in it."""
    source = workers.folder(cfg, row) / "artifacts" / filename
    destination = workers.folder(cfg, target) / "artifacts" / filename
    if not source.is_file():
        return
    if not destination.exists():  # the same file name means the same artifact id: the target keeps its own
        data = json.loads(source.read_text())
        data.update(worker=workers.name(target), role=target["role"])
        destination.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(destination, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    source.unlink()


def _merged_entry(row, context) -> str:
    name = workers.name(row)
    parts = [f"### {human()} · merged {name}",
             f"vahtovik merged worker `{name}` (role `{row['role']}`, \"{row['title']}\") into this worker. Its "
             "artifacts are in the Artifacts section now, and its record follows.",
             f"**Summary of `{name}`:**\n\n{headings_down(context_file.section_text(context, 'Summary')) or '_None._'}"]
    questions = context_file.section_text(context, "Open questions")
    if questions and questions != "_None._":
        parts.append(f"**Open questions of `{name}`:**\n\n{questions}")
    work = headings_down(context_file.section_text(context, "Work log")) or "_None._"
    parts.append(f"**Work log of `{name}`:**\n\n{work}")
    return "\n\n".join(parts)


def merge(cfg: Config, state: State, tmux: Tmux, refs: list[str], into: str) -> list[str]:
    """Merge workers into the worker `into`, which keeps its role. Each merged worker's artifacts, turns, costs,
    waiting messages and watches move there, its record goes into the target's Work log, it is archived, and its
    key leads to the target from now on, so monitoring never brings it back."""
    target = workers.resolve(cfg, state, into)
    rows = []
    for ref in refs:
        row = workers.resolve(cfg, state, ref)
        if row["id"] == target["id"]:
            raise ConfigError(f"{ref} cannot be merged into itself")
        if row["id"] not in {r["id"] for r in rows}:
            rows.append(row)
    if not rows:
        raise ConfigError("name at least one worker to merge")
    target_context = workers.context_md(cfg, target)
    lines = []
    with _hold(cfg, state, tmux, [target, *rows]):
        for row in rows:
            items = state.worker_artifacts(row["id"])
            had = {r["id"] for r in state.worker_artifacts(target["id"])}
            context = workers.context_md(cfg, row)
            context_file.append(target_context, "Work log", _merged_entry(row, context))
            with state.transaction():
                state.merge_worker(row["id"], target["id"], f"merged into {workers.name(target)}")
            for item in items:
                _move_file(cfg, row, item["file"], target)
            _move_folder(cfg, state, row)
            moved = sum(r["id"] not in had for r in items)
            where = workers.folder(cfg, state.worker(row["id"]))
            log.info("%s: Merged into %s: %s moved, %d there already; the old folder is %s", workers.label(row),
                     workers.name(target), plural(moved, "artifact"), len(items) - moved, where)
            lines.append(f"merged {workers.name(row)} into {workers.name(target)}: {plural(moved, 'artifact')} moved, "
                         f"{len(items) - moved} there already; the old folder is {where}")
        context_file.write_artifacts(target_context, state.worker_artifacts(target["id"]))
        state.touch_worker(target["id"])
    waiting = len(state.pending_artifacts(target["id"], MAX_ATTEMPTS))
    if waiting:
        lines.append(f"{plural(waiting, 'artifact')} {'waits' if waiting == 1 else 'wait'} for the next turn of "
                     f"{workers.name(target)}")
    return lines


def split(cfg: Config, state: State, tmux: Tmux, ref: str, ids: list[str], into: str, title: str | None = None,
          env: Mapping[str, str] = os.environ) -> list[str]:
    """Move some artifacts of a worker to another worker: an existing one, or a new one given as <role>/<key>.
    There they wait for its next turn."""
    row = workers.resolve(cfg, state, ref)
    items = {r["id"]: r for r in state.worker_artifacts(row["id"])}
    ids = list(dict.fromkeys(ids))
    missing = [i for i in ids if i not in items]
    if not ids or missing:
        raise ConfigError(f"not artifacts of {workers.name(row)}: {', '.join(missing)}" if missing
                          else "name the artifacts to move")
    try:
        target, created = workers.resolve(cfg, state, into), False
    except ConfigError:
        if "/" not in into:
            raise
        role, key = workers.parse_new(into)
        target, created = None, True
    if target is not None and target["id"] == row["id"]:
        raise ConfigError("the artifacts are in that worker already")
    with _hold(cfg, state, tmux, [row]), ExitStack() as stack:
        if created:
            spawned_by, parent = workers.spawned_by_env(env)
            target = workers.create(cfg, state, role, key, title or "", spawned_by, parent)
        stack.enter_context(_hold(cfg, state, tmux, [target]))
        with state.transaction():
            for artifact_id in ids:
                state.move_artifact(artifact_id, row["id"], target["id"])
        for artifact_id in ids:
            _move_file(cfg, row, items[artifact_id]["file"], target)
        titles = "; ".join(f"\"{items[i]['title'] or i}\"" for i in ids)
        source_context, target_context = workers.context_md(cfg, row), workers.context_md(cfg, target)
        summary = headings_down(context_file.section_text(source_context, "Summary")) or "_None._"
        context_file.append(target_context, "Work log", "\n\n".join([
            f"### {human()} · split from {workers.name(row)}",
            f"vahtovik moved {plural(len(ids), 'artifact')} here from worker `{workers.name(row)}` "
            f"(\"{row['title']}\"): {titles}.",
            f"**Summary of `{workers.name(row)}` at that time:**\n\n{summary}"]))
        context_file.append(source_context, "Work log", "\n\n".join([
            f"### {human()} · split into {workers.name(target)}",
            f"vahtovik moved {plural(len(ids), 'artifact')} to worker `{workers.name(target)}`: {titles}."]))
        for each, context in ((row, source_context), (target, target_context)):
            context_file.write_artifacts(context, state.worker_artifacts(each["id"]))
            state.touch_worker(each["id"])
    log.info("%s: Moved %s to %s%s", workers.label(row), plural(len(ids), "artifact"), workers.name(target),
             " (a new worker)" if created else "")
    return [f"moved {plural(len(ids), 'artifact')} from {workers.name(row)} to {workers.name(target)}"
            + (" (a new worker)" if created else "")
            + f"; {'it waits' if len(ids) == 1 else 'they wait'} for the next turn of {workers.name(target)}"]


# artifacts from the person and from workers

def add_artifacts(cfg: Config, state: State, refs: list[str], text: str,
                  env: Mapping[str, str] = os.environ) -> list[str]:
    """Add artifacts, given as JSON (one object or a list, by schemas/artifact.json), to each worker named; inside
    a worker, to that worker by default. A worker's artifacts for itself count as processed: it found them while
    working. An artifact a worker has already is skipped there."""
    own = env.get("VAHTOVIK_WORKER")
    if not refs:
        if not own:
            raise ConfigError("name at least one worker with --worker")
        refs = [own]
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"the artifacts are not JSON: {exc}") from None
    items = data if isinstance(data, list) else [data]
    schema = load_schema("artifact")
    for number, item in enumerate(items, 1):
        try:
            jsonschema.validate(item, schema)
        except jsonschema.ValidationError as exc:
            raise ConfigError(f"artifact {number}: {exc.message}") from None
    targets = []
    for ref in refs:
        row = workers.resolve(cfg, state, ref)
        if row["id"] not in {t["id"] for t in targets}:
            targets.append(row)
    origin = "worker" if own else "person"
    lines = []
    for item in items:
        for row in targets:
            mine = row["id"] == own
            added = artifacts.save(cfg, state, row, item, str(item.get("source_id") or origin), origin=origin,
                                   status="processed" if mine else "new")
            if added:
                log.info("%s: Added artifact \"%s\" from %s", workers.label(row), item["title"],
                         inbox.sender_text(state, _sender(env)))
            when = ", for its next turn" if row["status"] != "failed" else \
                ", for its next turn: it is failed, and waits until a person's message releases it (vahtovik tell)"
            lines.append(f"{'added' if added else 'there already'}: {item['id']} in {workers.name(row)}"
                         + ("" if mine or not added else when))
    return lines


# passing messages to workers

def tell(cfg: Config, state: State, tmux: Tmux, refs: list[str], message: str,
         env: Mapping[str, str] = os.environ) -> list[str]:
    """Pass a message to workers: into their inbox, and typed into an open window at once if its agent is idle and
    nobody is looking at it. Otherwise the worker gets it in its next turn."""
    message = message.strip()
    if not message:
        raise ConfigError("give the message with --message, or on stdin")
    targets = []
    for ref in refs:
        row = workers.resolve(cfg, state, ref)
        if row["id"] == env.get("VAHTOVIK_WORKER"):
            raise ConfigError("that is you: tell other workers, not yourself")
        if row["id"] not in {t["id"] for t in targets}:
            targets.append(row)
    lines = []
    for row in targets:
        inbox.send(state, row, _sender(env), message)
        window = tmux.window(row["id"])
        if row["status"] == "failed":  # vahtovik leaves it alone until a person's message comes
            lines.append(f"{workers.name(row)}: queued: it is failed, " + (
                "and waits until a person's message releases it" if _sender(env).startswith("worker:")
                else f"and its window is open: open it (vahtovik open {workers.name(row)}); vahtovik types nothing "
                     "into a failed worker's window" if window
                else "and your message releases it: it gets a turn at the next run, with all that waited"))
        elif window and inbox.deliver_typed(cfg, state, tmux, row, window):
            lines.append(f"{workers.name(row)}: typed the message into its open window")
        elif window and window.clients:
            lines.append(f"{workers.name(row)}: queued: a person is looking at its window; vahtovik types the "
                         "message in once they leave")
        elif window and workers.has_changes(cfg, state, row):
            lines.append(f"{workers.name(row)}: queued: its rules, skills, memory, model or effort changed, so it "
                         "gets the message in its next turn, which tells it what changed")
        elif window:
            lines.append(f"{workers.name(row)}: queued: its window is busy or just started; vahtovik types the "
                         "message in at a later run")
        else:
            lines.append(f"{workers.name(row)}: queued: it gets the message in a turn at the next run")
    return lines
