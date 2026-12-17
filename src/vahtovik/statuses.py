"""Worker statuses: the built-in ones, which vahtovik decides everything by, and the variants, which work like one of
them and differ only in their name and in what people and workers read.

The database keeps the built-in status in `workers.status`, and a variant's name in `workers.variant`. Every place
that decides (which worker gets a turn, the hooks, the watchdog, notices) reads `status`; every place that shows a
status shows `shown(row)`.

Built-in variants:

    idle         like finished: the worker has had no turn yet
"""

from __future__ import annotations

VARIANTS = {"idle": "finished"}  # the built-in variants: name -> the built-in status it works like


def shown(row) -> str:
    """The status that people and workers see: the variant's name, or else the built-in status."""
    return row["variant"] or row["status"]
