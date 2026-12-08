import sqlite3
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from vahtovik import gui
from vahtovik.state import State
from vahtovik.util import utc_iso


def _hours_ago(hours: float) -> str:
    return utc_iso(datetime.now(timezone.utc) - timedelta(hours=hours))


def _workers(state) -> None:
    """A worker that waits for a person, one it spawned that runs, one that finished an hour ago, and one, with
    HTML in its title, that a poller spawned and that finished two days ago."""
    state.add_worker("aaaaaa", "r1", "busy", "Busy one", [], "person", None)
    state.add_worker("dddddd", "r1", "child", "Running child", [], "worker:aaaaaa", "aaaaaa")
    state.add_worker("bbbbbb", "r1", "fresh", "Fresh one", [], "person", None)
    state.add_worker("cccccc", "r1", "old", "<b>Old</b> one", [], "poller:p1", None)
    state.set_status("aaaaaa", "waiting", "waiting for a person's answer", questions=["Why?", "When?"])
    state.prompt_submitted("dddddd")
    for worker_id, hours in (("bbbbbb", 1), ("cccccc", 48)):
        state.set_status(worker_id, "finished")
        state.execute("UPDATE workers SET status_at = ? WHERE id = ?", _hours_ago(hours), worker_id)
    for worker_id, hours in (("aaaaaa", 3), ("dddddd", 0), ("bbbbbb", 1), ("cccccc", 48)):  # dddddd changed last
        state.execute("UPDATE workers SET updated_at = ? WHERE id = ?", _hours_ago(hours), worker_id)


def test_the_page_shows_each_worker_with_its_headline_and_status(project):
    cfg, state, _claude = project.load()
    _workers(state)
    reader = State.reader(cfg.db_path)
    page = gui.page(cfg, reader)
    reader.close()
    main, details = page.split("<details>")
    assert '<h2>r1<span class="about">Follows one product.</span></h2>' in main
    assert ('<span class="title">Busy one</span><span class="status s-waiting">waiting</span></div>'
            '<div class="detail">waiting for a person&#x27;s answer, 2 open questions, since ') in main
    assert '<div class="origin">aaaaaa-busy · spawned by the person</div>' in main
    assert '<div class="origin">dddddd-child · spawned by worker aaaaaa-busy</div>' in main  # its parent spawned it
    assert main.index("Busy one") < main.index("Running child") < main.index("Fresh one")  # a person's work first
    assert "Old" not in main
    assert "<summary>Finished more than 24 hours ago (1)</summary>" in details
    assert '<span class="title">&lt;b&gt;Old&lt;/b&gt; one</span>' in details
    assert "cccccc-old · spawned by poller p1" in details
    assert "<b>Old</b>" not in page


def test_the_page_without_workers(project):
    cfg, _state, _claude = project.load()
    reader = State.reader(cfg.db_path)
    page = gui.page(cfg, reader)
    reader.close()
    assert '<p class="none">No workers.</p>' in page and "<details>" not in page


def test_the_page_only_reads_the_database(project):
    cfg, state, _claude = project.load()
    _workers(state)
    reader = State.reader(cfg.db_path)
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        reader.execute("UPDATE workers SET title = 'changed'")
    reader.close()


def test_the_server_serves_the_page(project):
    cfg, state, _claude = project.load()
    _workers(state)
    server = gui.make_server(cfg, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with urllib.request.urlopen(f"{base}/") as answer:
            assert answer.headers["Content-Type"] == "text/html; charset=utf-8"
            assert "Busy one" in answer.read().decode()
        with pytest.raises(urllib.error.HTTPError, match="404"):
            urllib.request.urlopen(f"{base}/other")
    finally:
        server.shutdown()
        server.server_close()
