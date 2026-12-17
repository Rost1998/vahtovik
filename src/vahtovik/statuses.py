"""Worker statuses: the built-in ones, which vahtovik decides everything by, and the variants, which work like one of
them and differ only in their name and in what people and workers read.

The database keeps the built-in status in `workers.status`, and a variant's name in `workers.variant`. Every place
that decides (which worker gets a turn, the hooks, the watchdog, notices) reads `status`; every place that shows a
status shows `shown(row)`.

Built-in variants:

    idle         like finished: the worker has had no turn yet
    retrying     like scheduled: a turn broke, and the next run tries it again (stages/worker_turn.fail)

The person's own variants are `statuses` in vahtovik.yaml (config.Status): each works like `finished`, `scheduled`
or `blocked`, and sets its own group, colour, rules and notices. A worker reports one with `vahtovik turn <name>`
(worker_status.declare); its CLAUDE.md says when (workers.statuses_text).
"""

from __future__ import annotations

from datetime import timedelta

from .config import Config, Status

BUILT_IN = ("running", "background", "finished", "scheduled", "blocked", "failed")
VARIANTS = {"idle": "finished", "retrying": "scheduled"}  # the built-in variants: name -> the status it works like
# The colours of the terminal list; the web page has its own, in its CSS (gui.py). Without one: dim.
BOARD_COLORS = {"running": "#4f8ff7", "background": "#a66bd9", "blocked": "#d9a21b", "failed": "#e5534b",
                "retrying": "#db6d28", "finished": "#3fb950"}


def shown(row) -> str:
    """The status that people and workers see: the variant's name, or else the built-in status."""
    return row["variant"] or row["status"]


def shows_time(row) -> bool:
    """Whether the board and the web page show when the worker's scheduled turn comes. Not for `retrying`: its
    next try comes at the next run, whatever its scheduled turn."""
    return row["status"] == "scheduled" and bool(row["scheduled_at"]) and row["variant"] != "retrying"


def own(cfg: Config, row) -> Status | None:
    """The person's own status that the worker is in, if it is in one that vahtovik.yaml still defines."""
    return cfg.statuses.get(row["variant"] or "")


def board_style(cfg: Config, row) -> str:
    """The style of the worker's status on the terminal list: its own colour, or its built-in status's."""
    status = own(cfg, row)
    if status is not None and status.color:
        color = status.color
    elif row["variant"] in VARIANTS:
        color = BOARD_COLORS.get(row["variant"])
    else:  # a built-in status, or a person's own status without a colour, or one that vahtovik.yaml no longer has
        color = BOARD_COLORS.get(row["status"])
    return f"bold {color}" if color else "dim"


def grouped(cfg: Config, base: list[tuple[str, tuple[str, ...]]],
            known: dict[str, str] | None = None) -> list[tuple[str, tuple[str, ...]]]:
    """The groups `base` (a title, and the statuses in it, top to bottom), with the person's statuses added: each
    to its `group` when that is one of them, or to a new group with that title, right after the group of its `like`
    status and the new ones before it there; without a `group`, to the group of its `like` status. `known` names
    the base titles of the board's groups (the web page's rows have their own)."""
    groups = [(title, list(names)) for title, names in base]
    new: set[str] = set()

    def holding(name: str) -> int:
        return next((i for i, (_, names) in enumerate(groups) if name in names), 0)

    for status in cfg.statuses.values():
        title = (known or {}).get(status.group or "", status.group)
        at = next((i for i, (t, _) in enumerate(groups) if t == title), None) if title else holding(status.like)
        if at is None:
            at = holding(status.like) + 1
            while at < len(groups) and groups[at][0] in new:
                at += 1
            groups.insert(at, (title, []))
            new.add(title)
        groups[at][1].append(status.name)
    return [(title, tuple(names)) for title, names in groups]


def group_of(groups: list[tuple[str, tuple[str, ...]]], row) -> str:
    """The title of the group that the worker is in: by the status people see, else by its built-in status; a
    status of no group goes to the first."""
    for name in (shown(row), row["status"]):
        found = next((title for title, names in groups if name in names), None)
        if found is not None:
            return found
    return groups[0][0]


def notice_times(cfg: Config, row) -> tuple[timedelta, timedelta] | None:
    """When the person hears of a worker in its status: how long after the status began the first notice comes,
    and how often it repeats (0: never); None for no notice. A person's own status has its `notify`, or else the
    times of its `like` status. A blocked worker reports its questions itself, so its notice is a reminder."""
    status = own(cfg, row)
    if status is not None and status.notify is not None:
        return status.notify
    if row["status"] == "blocked":
        return cfg.watchdog.notify_blocked_after, cfg.watchdog.notify_blocked_every
    if row["status"] == "failed":
        return timedelta(0), cfg.watchdog.notify_every
    return None
