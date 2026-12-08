"""The web page of the workers: each one's headline, where it came from, and its status, for a person to look at.

`vahtovik gui` serves it with Python's own web server. Each request reads the database once, only for reading, and
builds the whole page, which has its styles in itself and loads nothing else. A small script in the page loads it
again every few seconds. The page only shows: changes go through the vahtovik agent and vahtovik's commands."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import operations, workers
from .config import Config, ConfigError
from .state import State
from .util import human, plural

REFRESH_SECONDS = 5
NEEDS_PERSON = ("waiting", "maintenance", "failed")  # first in their role: a person has to act
REASON_SHOWN = 300  # a longer status reason is cut

STYLE = """
:root{color-scheme:light dark;--fg:#1d1d1f;--dim:#6e6e73;--line:#dcdce1;--bg:#fff}
@media (prefers-color-scheme:dark){:root{--fg:#ececf0;--dim:#9a9aa3;--line:#38383e;--bg:#161618}}
body{margin:0 auto;max-width:56rem;padding:.5rem 1rem 2rem;font:15px/1.4 system-ui,sans-serif;color:var(--fg);
background:var(--bg)}
header{display:flex;justify-content:space-between;align-items:baseline;border-bottom:1px solid var(--line)}
h1{font-size:1.2rem;margin:.5rem 0}
h2{font-size:1rem;margin:1.5rem 0 .2rem}
.about{font-weight:normal;color:var(--dim);margin-left:.6rem}
ul{list-style:none;margin:0;padding:0}
li{padding:.5rem 0;border-bottom:1px solid var(--line)}
.head{display:flex;justify-content:space-between;align-items:start;gap:1rem}
.title{font-weight:600}
.detail,.origin,.time,.none{color:var(--dim);font-size:.85rem}
.status{font-size:.8rem;padding:0 .5rem;border-radius:.6rem;white-space:nowrap;background:#8883}
.s-running{background:#2f6fde;color:#fff}
.s-waiting,.s-maintenance{background:#e3a300;color:#000}
.s-failed{background:#d93025;color:#fff}
.s-finished{background:#2e9d4f;color:#fff}
details{margin-top:2rem}
summary{cursor:pointer;color:var(--dim)}
.offline .time::after{content:" · not up to date: the page could not load again";color:#d93025}
"""

SCRIPT = """
setInterval(async () => {
  if (document.hidden) return;
  try {
    const answer = await fetch(location.pathname, {cache: "no-store"});
    if (!answer.ok) throw new Error(answer.status);
    const next = new DOMParser().parseFromString(await answer.text(), "text/html").getElementById("page");
    const open = document.querySelector("#page details"), more = next.querySelector("details");
    if (open && more) more.open = open.open;
    document.getElementById("page").replaceWith(next);
    document.body.classList.remove("offline");
  } catch (error) {
    document.body.classList.add("offline");
  }
}, %d);
""" % (REFRESH_SECONDS * 1000)


def page(cfg: Config, state: State) -> str:
    """The whole page: the workers by role, and at the bottom, in a drop-down list, the ones that finished more
    than operations.FINISHED_SHOWN ago. Archived workers are left out."""
    rows = state.workers(None if cfg.scope is None else cfg.scope)
    current, old = [], []
    for row in rows:
        (old if operations.finished_long_ago(row) else current).append(row)
    body = _roles(cfg, state, current) or '<p class="none">No workers.</p>'
    if old:
        hours = operations.FINISHED_SHOWN // timedelta(hours=1)
        body += (f"<details><summary>Finished more than {hours} hours ago ({len(old)})</summary>"
                 f"{_roles(cfg, state, old)}</details>")
    return ('<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1"><title>vahtovik</title>'
            f'<link rel="icon" href="data:,"><style>{STYLE}</style></head><body><main id="page">'
            f'<header><h1>vahtovik</h1><span class="time">{datetime.now():%H:%M:%S}</span></header>'
            f"{body}</main><script>{SCRIPT}</script></body></html>")


def _roles(cfg: Config, state: State, rows: list) -> str:
    """The workers grouped by role, each role with its description. In a role, the workers that need a person
    come first, then the rest, the most recently changed first."""
    by_role: dict[str, list] = {}
    for row in rows:  # State.workers gives the most recently changed first
        by_role.setdefault(row["role"], []).append(row)
    parts = []
    for name, members in sorted(by_role.items()):
        role = cfg.roles.get(name)
        about = role.description if role else "its ROLE.md is gone"
        members.sort(key=lambda r: r["status"] not in NEEDS_PERSON)
        parts.append(f'<section><h2>{escape(name)}<span class="about">{escape(about)}</span></h2><ul>'
                     + "".join(_worker(state, r) for r in members) + "</ul></section>")
    return "".join(parts)


def _worker(state: State, row) -> str:
    """One worker: its title as the headline, its status, what goes with the status, and where it came from."""
    status, detail = row["status"], _detail(row)
    origin = [workers.name(row), f"spawned by {workers.describe_spawner(state, row['spawned_by'])}"]
    if row["parent"] and row["spawned_by"] != f"worker:{row['parent']}":
        parent = state.worker(row["parent"])
        origin.append(f"parent {workers.name(parent) if parent else row['parent']}")
    return (f'<li><div class="head"><span class="title">{escape(row["title"])}</span>'
            f'<span class="status s-{escape(status)}">{escape(status)}</span></div>'
            + (f'<div class="detail">{escape(detail)}</div>' if detail else "")
            + f'<div class="origin">{escape(" · ".join(origin))}</div></li>')


def _detail(row) -> str:
    """What goes with the status: its reason, the open questions, the next scheduled turn, and since when."""
    reason = " ".join((row["status_reason"] or "").split())
    parts = [reason[:REASON_SHOWN - 3].rstrip() + "..." if len(reason) > REASON_SHOWN else reason]
    if row["status"] == "waiting":
        questions = json.loads(row["questions"] or "[]")
        parts.append(plural(len(questions), "open question") if questions else "")
    if row["scheduled_at"]:
        parts.append(f"next turn {human(datetime.fromisoformat(row['scheduled_at']))}")
    if row["status_at"]:
        parts.append(f"since {human(datetime.fromisoformat(row['status_at']))}")
    return ", ".join(filter(None, parts))


def serve(cfg: Config, host: str, port: int) -> None:
    """Serve the page at http://host:port/ until Ctrl-C. The database must exist: open it with State() first."""
    server = make_server(cfg, host, port)
    print(f"The workers page is at http://{host}:{port}/ · Ctrl-C stops it", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def make_server(cfg: Config, host: str, port: int) -> ThreadingHTTPServer:
    """The web server of the page, listening and ready to serve; port 0 takes a free one."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.split("?")[0] != "/":
                self.send_error(404)
                return
            try:
                state = State.reader(cfg.db_path)
                try:
                    body = page(cfg, state).encode()
                finally:
                    state.close()
            except Exception as exc:  # noqa: BLE001 - the page says what failed, and the server goes on
                self.send_error(500, explain=f"{type(exc).__name__}: {exc}")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args) -> None:  # no line on the terminal for every request
            pass

    try:
        return ThreadingHTTPServer((host, port), Handler)
    except OSError as exc:
        raise ConfigError(f"cannot serve the page at {host}:{port}: {exc.strerror or exc}") from None
