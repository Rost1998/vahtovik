"""The monitoring queue with real Claude Code sessions, under systemd as the timer runs vahtovik.

A run starts in a oneshot systemd service of its own, as `vahtovik install-timer` sets it up. It queues three
sources and ends at once; the queue's process goes on in its tmux window after the run's service ended. Two
sources are local feeds with one entry each, and their workers get turns as soon as their source is done. The third
source's session runs `sleep 300`, so vahtovik stops it at the monitoring time limit, with the command it started."""

import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml
from installation import HAIKU, Installation, _working_in

from vahtovik import monitor_queue
from vahtovik.util import LockBusy, file_lock

LIMIT = "45s"  # the time limit of monitoring sessions here: a feed's session takes far less
FEED = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>Feed {name}</title><id>urn:feed:{key}</id><updated>2026-12-17T10:00:00Z</updated>
  <entry><title>{name}</title><id>urn:entry:{key}</id><link href="https://example.com/{key}"/>
    <updated>2026-12-17T10:00:00Z</updated><summary>The {key} release.</summary></entry>
</feed>
"""
ROLE = """---
description: A test worker of the real tests. It notes the feed entries it gets.
skills: [file]
model: haiku
effort: low
---

# Work

For each new artifact, add one Work log line with its title. Do nothing else: no reports, no other files.

# How to end a turn

End with `vahtovik turn finished --importance low --summary "Noted the entries."`.
"""
POLLER_MD = """# What to look for

Each feed entry is one artifact.

- Artifact id: the entry's id.
- Title: the entry's title.
- Summary: one sentence from the entry's summary.

# Which worker gets it

Role `feed-reader`. The worker key is the entry's title in lowercase, such as `alpha`, and the worker's title is
the entry's title.
"""
STUCK = """---
name: stuck-source
description: A source of the real tests whose monitoring takes longer than its time limit.
---

# A slow source

Run this command with the Bash tool, in the foreground, not in the background, and wait until it ends:

```bash
sleep 300
```

Only then return no artifacts, with the note "slept".
"""


@pytest.fixture
def installation(request):
    if not shutil.which("systemd-run") or subprocess.run(["systemctl", "--user", "is-system-running"],
                                                         capture_output=True).returncode not in (0, 1):
        pytest.skip("needs a systemd user instance, as `vahtovik install-timer` does")
    made = Installation.build()
    try:
        _feeds(made)
        made.check()
    except pytest.skip.Exception:
        made.close(passed=True)
        raise
    except BaseException:
        made.close(passed=False)
        raise
    yield made
    made.close(passed=request.session.testsfailed == 0)


def _feeds(made: Installation) -> None:
    """A role, a poller with two feeds and the stuck source, and the monitoring time limit."""
    (made.root / "roles" / "feed-reader").mkdir()
    (made.root / "roles" / "feed-reader" / "ROLE.md").write_text(ROLE)
    skill = made.root / "knowledge" / "skills" / "stuck-source"
    skill.mkdir()
    (skill / "SKILL.md").write_text(STUCK)
    feeds = made.root / "feeds"
    feeds.mkdir()
    for key in ("alpha", "beta"):
        (feeds / f"{key}.xml").write_text(FEED.format(name=key.title(), key=key))
    poller = made.root / "pollers" / "feeds"
    poller.mkdir()
    (poller / "poller.yaml").write_text(yaml.safe_dump({
        "interval": "1h", "roles": ["feed-reader"],
        "sources": [{"id": "news-a", "skill": "rss", "scan": "script", "params": {"url": f"file://{feeds}/alpha.xml"}},
                    {"id": "news-b", "skill": "rss", "scan": "script", "params": {"url": f"file://{feeds}/beta.xml"}},
                    {"id": "stuck", "skill": "stuck-source"}]}))
    (poller / "poller.md").write_text(POLLER_MD)
    path = made.root / "vahtovik.yaml"
    config = yaml.safe_load(path.read_text())
    config["claude"]["stages"]["monitor"] = {**HAIKU, "timeout": LIMIT}
    path.write_text(yaml.safe_dump(config))


def run_in_service(made: Installation, number: int) -> float:
    """One `vahtovik run` in a oneshot systemd service of its own, as the timer starts it: when the run ends, systemd
    ends every process left in the service. Returns how many seconds the service took."""
    variables = [arg for key in ("PATH", "HOME", "LANG", "VAHTOVIK_HOME") if made.env.get(key)
                 for arg in ("-E", f"{key}={made.env[key]}")]
    command = ["systemd-run", "--user", "--wait", "--collect", "--quiet", "-p", "Type=oneshot",
               f"--unit=vahtovik-real-run-{made.root.name}-{number}", f"--working-directory={made.root}", *variables,
               sys.executable, "-m", "vahtovik", "run"]
    started = time.monotonic()
    proc = subprocess.run(command, capture_output=True, text=True, timeout=600)
    assert proc.returncode == 0, f"the run's service failed:\n{proc.stdout}{proc.stderr}\n{made.journal_end()}"
    return time.monotonic() - started


def entries(made: Installation) -> list[tuple[str, str]]:
    """(who, message) for each journal line."""
    path = made.root / "data" / "journal.log"
    return [(line[20:39].strip(), line[40:]) for line in path.read_text().splitlines()]


def queue_alive(made: Installation) -> bool:
    try:
        with file_lock(made.root / "data" / monitor_queue.LOCK):
            return False
    except LockBusy:
        return True


def windows(made: Installation) -> list[str]:
    return subprocess.run(["tmux", "-L", made.socket, "list-windows", "-a", "-F", "#{window_name}"],
                          capture_output=True, text=True).stdout.split()


def test_the_queue_process_outlives_the_runs_service_monitors_at_once_and_stops_a_stuck_session(installation):
    made = installation
    seconds = run_in_service(made, 1)
    runs = [m for who, m in entries(made) if who.startswith("run ") and m.startswith("Finished run")]
    assert runs and "3 sources queued for monitoring" in runs[-1], made.journal_end()
    assert seconds < 30, f"the run took {seconds:.0f}s:\n{made.journal_end()}"
    # The run's service has ended, and the queue goes on: its new process takes the queue's lock a moment later.
    made.wait(lambda: queue_alive(made), "the queue's process to take its lock", timeout=20)
    assert "monitoring" in windows(made)
    stuck_dir = made.root / "data" / "pollers" / "feeds" / "sources" / "stuck"
    made.wait(lambda: any("sleep" in _command(pid) for pid in _working_in(stuck_dir)),
              "the stuck source's session to run `sleep 300`", timeout=40)

    time.sleep(1.1)  # a run's id is its start time, to the second
    run_in_service(made, 2)  # while the queue works: it adds nothing, and starts no second process
    last = [m for who, m in entries(made) if who.startswith("run ")][-1]
    assert last.startswith("Nothing due: the monitoring queue monitors "), made.journal_end()

    made.wait(lambda: any(m.startswith("Finished the monitoring queue") for _, m in entries(made)),
              "the monitoring queue to end", timeout=600)
    found = entries(made)
    messages = [m for _, m in found]
    assert len([m for m in messages if m.startswith("Started the monitoring queue queue-")]) == 1
    starts = [i for i, m in enumerate(messages) if m.startswith("feeds/") and ": Started monitoring" in m]
    ends = [i for i, m in enumerate(messages) if m.startswith("feeds/") and (
        ": Finished monitoring" in m or ": Failed monitoring" in m)]
    assert len(starts) == 3 and len(ends) == 3 and max(starts) < min(ends), made.journal_end()  # all three at once
    for source in ("news-a", "news-b"):
        assert any(m.startswith(f"feeds/{source}: Finished monitoring") and "1 found, 1 new" in m for m in messages), \
            made.journal_end()
    stuck = [m for m in messages if m.startswith("feeds/stuck: Failed monitoring after ")]
    assert stuck and stuck[0].endswith(f"vahtovik stopped the session: it ran longer than its time limit, {LIMIT}"), \
        made.journal_end()
    left = {pid: _command(pid) for pid in _working_in(stuck_dir)}
    assert not left, f"processes of the stopped session are still running: {left}"
    assert all(who.startswith("queue-") for who, m in found if m.startswith("feeds/"))

    def done() -> bool:
        workers = made.workers()
        return all(workers.get(f"feed-reader/{key}", {}).get("status") == "finished"
                   and not workers[f"feed-reader/{key}"]["open_turns"] for key in ("alpha", "beta"))

    made.wait(done, "the feed readers to end their turns", timeout=600)
    turns = made.read("SELECT t.run_id FROM turns t JOIN workers w ON w.id = t.worker WHERE w.role = 'feed-reader'")
    assert len(turns) == 2 and all(t["run_id"].startswith("queue-") for t in turns)  # the queue started them
    assert not queue_alive(made) and "monitoring" not in windows(made)
    assert made.read("SELECT * FROM monitor_queue") == []
    print("\n" + made.journal_end(40))


def _command(pid: int) -> str:
    try:
        return (Path("/proc") / str(pid) / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
    except OSError:
        return ""
