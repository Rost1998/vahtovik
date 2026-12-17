"""Worker statuses: the built-in ones, which vahtovik decides everything by, and the variants, which work like one of
them and differ only in their name and in what people and workers read.

The database keeps the built-in status in `workers.status`, and a variant's name in `workers.variant`. Every place
that decides (which worker gets a turn, the hooks, the watchdog, notices) reads `status`; every place that shows a
status shows `shown(row)`.

Built-in variants:

    idle         like finished: the worker has had no turn yet
    retrying     like scheduled: a turn broke, and the next run tries it again (stages/worker_turn.fail)
"""

from __future__ import annotations

VARIANTS = {"idle": "finished", "retrying": "scheduled"}  # the built-in variants: name -> the status it works like


def shown(row) -> str:
    """The status that people and workers see: the variant's name, or else the built-in status."""
    return row["variant"] or row["status"]


def shows_time(row) -> bool:
    """Whether the board and the web page show when the worker's scheduled turn comes, in place of its status. Not
    for `retrying`: its next try comes at the next run, whatever its scheduled turn."""
    return row["status"] == "scheduled" and bool(row["scheduled_at"]) and row["variant"] != "retrying"
