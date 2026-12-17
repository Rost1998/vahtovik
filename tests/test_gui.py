import json
import shutil
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from vahtovik import accounts, cli, context_file, gui, workers
from vahtovik.config import ConfigError
from vahtovik.state import State
from vahtovik.util import utc_iso


def _hours_ago(hours: float) -> str:
    return utc_iso(datetime.now(timezone.utc) - timedelta(hours=hours))


def _workers(cfg, state) -> dict:
    """A worker in each status, by key: busy (running), bg (background), later (scheduled), asks (blocked, spawned
    by busy), lazy (idle), fresh (finished an hour ago), and old (finished two days ago, spawned by a poller, with
    HTML in its title). Returns their rows."""
    made = {}
    for key, title, spawned_by in (("busy", "Busy one", "person"), ("bg", "Background one", "person"),
                                   ("later", "Later one", "person"), ("asks", "Asks one", None),
                                   ("lazy", "Lazy one", "person"), ("fresh", "Fresh one", "person"),
                                   ("old", "<b>Old</b> one", "poller:p1")):
        parent = made["busy"]["id"] if spawned_by is None else None
        made[key] = workers.create(cfg, state, "r1", key, title, spawned_by or f"worker:{parent}", parent)
    ids = {key: row["id"] for key, row in made.items()}
    state.prompt_submitted(ids["busy"])
    state.set_summary(ids["busy"], "Reads the changelog.")
    state.set_status(ids["bg"], "background", "waits for the test run")
    state.set_status(ids["later"], "scheduled", "waits for the release")
    state.set_schedule(ids["later"], utc_iso(datetime.now(timezone.utc) + timedelta(hours=1)), "check the release")
    state.set_status(ids["asks"], "blocked", "waiting for a person's answer", questions=["Which chat?", "When?"])
    for key, hours in (("fresh", 1), ("old", 48)):
        state.set_status(ids[key], "finished")
        state.execute("UPDATE workers SET status_at = ? WHERE id = ?", _hours_ago(hours), ids[key])
    return {key: state.worker(worker_id) for key, worker_id in ids.items()}


def _read(cfg, build, *args):
    reader = State.reader(cfg.db_path)
    try:
        return build(cfg, reader, *args)
    finally:
        reader.close()


def _sections(page: str) -> dict[str, str]:
    """The main page's rows, by their label, and the drop-down list as "old"."""
    main, _, old = page.partition('<details id="finished">')
    rows = {}
    for part in main.split("<h2>")[1:]:
        label, _, cards = part.partition("</h2>")
        rows[label] = cards
    return {**rows, "old": old}


def test_the_main_page_shows_a_card_per_worker_in_rows_by_status(project):
    cfg, state, _claude = project.load()
    made = _workers(cfg, state)
    page = _read(cfg, gui.page)
    rows = _sections(page)
    assert list(rows) == ["running · background", "scheduled", "blocked · failed · idle", "finished", "old"]
    assert "Busy one" in rows["running · background"] and "Background one" in rows["running · background"]
    assert "Later one" in rows["scheduled"]
    assert rows["blocked · failed · idle"].index("Asks one") < rows["blocked · failed · idle"].index("Lazy one")
    assert "Fresh one" in rows["finished"] and "Old" not in rows["finished"]
    busy = made["busy"]["id"]
    assert (f'<a class="card" href="/worker/{busy}"><div class="title clamp">Busy one</div>'
            '<div class="doing clamp">Reads the changelog.</div><div class="foot"><span class="role">[r1]</span>'
            '<span class="st s-running">running</span></div></a>') in rows["running · background"]
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    assert ("at " if later.astimezone().date() == datetime.now().astimezone().date() else "") in rows["scheduled"]
    assert '<span class="st s-scheduled">' in rows["scheduled"] and ">scheduled<" not in rows["scheduled"]
    assert "<summary>finished more than 24 hours ago (1)</summary>" in page
    assert '<div class="title clamp">&lt;b&gt;Old&lt;/b&gt; one</div>' in rows["old"] and "<b>Old</b>" not in page
    assert "Follows one product." not in page  # no role descriptions


def test_a_row_without_workers_is_left_out(project):
    cfg, state, _claude = project.load()
    workers.create(cfg, state, "r1", "lazy", "Lazy one", "person")
    assert list(_sections(_read(cfg, gui.page))) == ["blocked · failed · idle", "old"]
    state.execute("DELETE FROM workers")
    assert '<p class="muted">No workers.</p>' in _read(cfg, gui.page)


def test_the_worker_page_shows_all_about_the_worker(project):
    cfg, state, _claude = project.load()
    made = _workers(cfg, state)
    asks, busy = made["asks"], made["busy"]
    state.add_artifact(asks["id"], "a1", "p1", "src-a", "First item", "https://example.com/a1", "poller",
                       "processed", "a1.json")
    state.add_artifact(asks["id"], "a2", "p1", "src-a", "Second item", "javascript:alert(1)", "poller", "new",
                       "a2.json")
    state.add_watch(busy["id"], asks["id"])
    context_file.replace_section(workers.context_md(cfg, asks), "Summary", "The line is at 0.13.4.\n")
    page = _read(cfg, gui.worker_page, asks["id"])
    assert '<a href="/">← all workers</a>' in page
    assert '<h1>Asks one</h1><span><span class="role">[r1]</span> <span class="st s-blocked">blocked</span>' in page
    assert "<dt>Questions</dt><dd>Which chat?<br>When?</dd>" in page
    assert (f'<dt>Parent</dt><dd><a href="/worker/{busy["id"]}">{workers.name(busy)}</a> (running)</dd>') in page
    assert f"<dt>Watched by</dt><dd><a href=\"/worker/{busy['id']}\">" in page
    assert f"<dt>Spawned</dt><dd>by worker {workers.name(busy)} on " in page
    assert f"<dt>Folder</dt><dd>{workers.folder(cfg, asks)}</dd>" in page
    assert page.index("Second item") < page.index("First item")  # the newest artifact first
    assert '<a href="https://example.com/a1">First item</a>' in page
    assert "javascript:" not in page.split("<script>")[0]  # a link only to a web address
    assert '<h2>summary, from its context.md</h2><div class="md"><p>The line is at 0.13.4.</p></div>' in page
    busy_page = _read(cfg, gui.worker_page, busy["id"])
    assert f'<dt>Children</dt><dd><a href="/worker/{asks["id"]}">' in busy_page
    assert "summary, from its context.md" not in busy_page  # it still says "Not processed yet"
    assert _read(cfg, gui.worker_page, "zzzzzz") is None


LONG = ("### State\n\n" + "- **Merged** `api!12`, see https://example.com/mr/12, then waited for the review.\n" * 6
        + "Now it waits for the release of 0.14.0.\n")


def _long_summary(cfg, state, text: str = LONG) -> dict:
    asks = _workers(cfg, state)["asks"]
    context_file.replace_section(workers.context_md(cfg, asks), "Summary", text)
    return asks


def test_a_long_summary_gets_a_short_one_written_in_the_background(project):
    cfg, state, _claude = project.load()
    asks = _long_summary(cfg, state)
    project.queue({"mode": "print", "result": " Waits for the release of\n0.14.0. ", "cost": 0.002})
    digests = gui.Digests(cfg)
    page = _read(cfg, gui.worker_page, asks["id"], None, digests)
    assert '<h2>summary</h2><p class="muted note">writing a short summary...</p>' in page
    assert ('<details id="summary"><summary>the whole summary, from its context.md (9 lines, 1K characters)'
            '</summary><div class="md"><h3>State</h3><ul><li><b>Merged</b> <code>api!12</code>, see '
            '<a href="https://example.com/mr/12">https://example.com/mr/12</a>, then waited') in page
    digests.wait()
    page = _read(cfg, gui.worker_page, asks["id"], None, digests)
    assert '<h2>summary</h2><p class="digest">Waits for the release of 0.14.0.</p><details id="summary">' in page
    [call] = project.calls()
    args = call["args"]
    assert args[args.index("--model") + 1] == "haiku" and args[args.index("--effort") + 1] == "low"
    assert args[args.index("--tools") + 1] == "" and {"--strict-mcp-config", "--disable-slash-commands"} <= set(args)
    assert args[args.index("--permission-mode") + 1] == "dontAsk"
    assert "Answer with 1 to 3 plain sentences" in args[args.index("--system-prompt") + 1]
    assert "--append-system-prompt" not in args and "--add-dir" not in args
    assert "Title: Asks one" in call["prompt"] and "<context-summary>\n### State" in call["prompt"]
    assert call["env"]["VAHTOVIK_ACCOUNT"] == "main"
    assert call["cwd"] == str(cfg.data_dir / "gui")
    row = state.row("SELECT scope, target, cost_usd, ok FROM sessions WHERE stage = 'digest'")
    assert tuple(row) == ("r1", workers.name(asks), 0.002, 1)
    again = gui.Digests(cfg)  # as after the page was started again: the digest is kept in a file
    assert '<p class="digest">Waits for the release of 0.14.0.</p>' in _read(cfg, gui.worker_page, asks["id"],
                                                                              None, again)
    again.wait()
    assert len(project.calls()) == 1
    assert json.loads((cfg.data_dir / "gui" / "digests" / f"{asks['id']}.json").read_text())["text"] == \
        "Waits for the release of 0.14.0."


def test_a_short_summary_gets_no_short_one(project):
    cfg, state, _claude = project.load()
    asks = _long_summary(cfg, state, "The line is at **0.13.4**.\n")
    digests = gui.Digests(cfg)
    page = _read(cfg, gui.worker_page, asks["id"], None, digests)
    digests.wait()
    assert '<h2>summary, from its context.md</h2><div class="md"><p>The line is at <b>0.13.4</b>.</p></div>' in page
    assert "<details" not in page and project.calls() == []


def test_a_changed_summary_gets_a_new_short_one(project, monkeypatch):
    cfg, state, _claude = project.load()
    asks = _long_summary(cfg, state)
    project.queue({"mode": "print", "result": "Waits for the release."})
    digests = gui.Digests(cfg)
    _read(cfg, gui.worker_page, asks["id"], None, digests)
    digests.wait()
    context_file.replace_section(workers.context_md(cfg, asks), "Summary", LONG + "Released.\n")
    page = _read(cfg, gui.worker_page, asks["id"], None, digests)  # too soon after the last one: no new session
    assert ('<p class="digest">Waits for the release.</p>'
            '<p class="muted note">of an earlier summary, a new one comes soon</p>') in page
    monkeypatch.setattr(gui, "DIGEST_AGAIN", timedelta(0))
    project.queue({"mode": "print", "result": "Done: released."})
    page = _read(cfg, gui.worker_page, asks["id"], None, digests)
    assert ('<p class="digest">Waits for the release.</p>'
            '<p class="muted note">of an earlier summary; writing a new short summary...</p>') in page
    digests.wait()
    page = _read(cfg, gui.worker_page, asks["id"], None, digests)
    assert '<p class="digest">Done: released.</p><details' in page and len(project.calls()) == 2


def test_a_short_summary_that_failed_is_tried_again_later(project):
    cfg, state, _claude = project.load()
    asks = _long_summary(cfg, state)
    project.queue({"mode": "print", "is_error": True, "result": "API Error: 500 Internal server error"})
    digests = gui.Digests(cfg)
    _read(cfg, gui.worker_page, asks["id"], None, digests)
    digests.wait()
    page = _read(cfg, gui.worker_page, asks["id"], None, digests)
    digests.wait()
    assert '<p class="muted note">no short summary: API Error: 500 Internal server error</p>' in page
    assert len(project.calls()) == 1  # not again before gui.DIGEST_RETRY
    assert state.row("SELECT ok FROM sessions WHERE stage = 'digest'")["ok"] == 0
    digests.failed[asks["id"]] = (0, "older")  # its time to try again has come
    project.queue({"mode": "print", "result": "Waits for the release."})
    _read(cfg, gui.worker_page, asks["id"], None, digests)
    digests.wait()
    assert '<p class="digest">Waits for the release.</p>' in _read(cfg, gui.worker_page, asks["id"], None, digests)


def test_a_short_summary_waits_for_a_claude_account(project):
    cfg, state, _claude = project.load()
    asks = _long_summary(cfg, state)
    accounts.set_muted(state, "main", True)
    digests = gui.Digests(cfg)
    _read(cfg, gui.worker_page, asks["id"], None, digests)
    digests.wait()
    page = _read(cfg, gui.worker_page, asks["id"], None, digests)
    assert '<p class="muted note">no short summary: waits for a Claude account: every Claude account is muted' in page
    assert project.calls() == []


def test_markdown_of_a_summary():
    html = gui._markdown(
        "### State\n\nThe **fix** is in `api!12` and [its MR](https://example.com/mr/12),\n"
        "<script>alert(1)</script> [bad](javascript:alert(1)) https://example.com/x.\n"
        "- one\n  - two\n    more of two\n1. three\n\n| a | b |\n|---|:--:|\n| 1 | **2** |\n```\n<b>raw</b>\n```\nEnd")
    assert html == (
        "<h3>State</h3><p>The <b>fix</b> is in <code>api!12</code> and "
        '<a href="https://example.com/mr/12">its MR</a>,<br>&lt;script&gt;alert(1)&lt;/script&gt; '
        '[bad](javascript:alert(1)) <a href="https://example.com/x">https://example.com/x</a>.</p>'
        '<ul><li>one</li><li class="sub">two more of two</li><li>three</li></ul>'
        "<table><tr><td>a</td><td>b</td></tr><tr><td>1</td><td><b>2</b></td></tr></table>"
        "<pre>&lt;b&gt;raw&lt;/b&gt;</pre><p>End</p>")


def test_markdown_takes_only_a_line_of_backticks_for_a_code_block():
    assert gui._markdown("```make test``` passes, and ``a`b`` too.\n\n### Next\n- tag it") == (
        "<p><code>make test</code> passes, and <code>a`b</code> too.</p><h3>Next</h3><ul><li>tag it</li></ul>")
    assert gui._markdown("``` python\nx = 1\n```\nEnd") == "<pre>x = 1</pre><p>End</p>"


def test_ctrl_c_drops_the_short_summaries_that_wait(project, monkeypatch):
    cfg, state, _claude = project.load()
    rows = [workers.create(cfg, state, "r1", f"w{i}", f"Worker {i}", "person") for i in range(5)]
    for row in rows:
        context_file.replace_section(workers.context_md(cfg, row), "Summary", LONG)
    gate, started, made = threading.Event(), [], {}

    def slow(cfg, facts, summary):
        started.append(facts["id"])
        gate.wait(10)
        return "Short.", None, gui.DIGEST_RETRY

    class Server:  # a person opens four pages, and presses Ctrl-C while two of them are being summarized
        def serve_forever(self):
            for row in rows[:4]:
                _read(cfg, gui.worker_page, row["id"], None, made["digests"])
            deadline = time.monotonic() + 5
            while len(started) < gui.DIGESTS_AT_ONCE and time.monotonic() < deadline:
                time.sleep(0.01)
            raise KeyboardInterrupt

        def server_close(self):
            pass

    def make_server(cfg, host, port, extensions=None, digests=None):
        made["digests"] = digests
        return Server()

    monkeypatch.setattr(gui, "make_digest", slow)
    monkeypatch.setattr(gui, "make_server", make_server)
    gui.serve(cfg, "127.0.0.1", 0)
    _read(cfg, gui.worker_page, rows[4]["id"], None, made["digests"])  # a request that comes after it
    gate.set()
    made["digests"].pool.shutdown(wait=True)
    assert set(started) == {rows[0]["id"], rows[1]["id"]}  # the two others waited for their turn: they never started


def test_the_digest_stage_settings(project):
    cfg, _state, _claude = project.load()
    assert (cfg.stage("digest").model, cfg.stage("digest").effort, cfg.stage("digest").max_budget_usd) == \
        ("haiku", "low", 0.10)
    project.config(lambda c: c.setdefault("claude", {}).setdefault("stages", {}).update(
        {"digest": {"model": "sonnet", "effort": "medium"}}))
    cfg, _state, _claude = project.load()
    assert (cfg.stage("digest").model, cfg.stage("digest").effort) == ("sonnet", "medium")


def test_the_page_only_reads_the_database(project):
    cfg, state, _claude = project.load()
    _workers(cfg, state)
    reader = State.reader(cfg.db_path)
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        reader.execute("UPDATE workers SET title = 'changed'")
    reader.close()


def _extension(project, name: str, script: str, credentials: str | None = None) -> None:
    folder = project.root / "knowledge" / "skills" / name
    folder.mkdir(parents=True)
    needs = f"credentials: [{name}]\n" if credentials else ""
    (folder / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Adds to the web page.\n{needs}---\nText.\n")
    (folder / "gui").write_text(f"#!{sys.executable}\n{script}")
    (folder / "gui").chmod(0o755)
    if credentials:
        project.credentials(name, credentials)


PRS = """import json, os, sys
worker = json.load(sys.stdin)
if worker["role"] != "r1" or worker["status"] != "running":
    print("{}")
else:
    print(json.dumps({
        "card": ["PR #412 <i>passes</i>", "token " + ("set" if os.environ.get("PRS_TOKEN") else "missing"), "third"],
        "rows": [{"label": "PR", "text": "#412 " + worker["title"], "url": "https://example.com/pr/412"},
                 {"label": "Bad link", "text": "no link", "url": "javascript:alert(1)"}]}))
"""


def test_extensions_add_lines_to_cards_and_rows_to_worker_pages(project):
    _extension(project, "prs", PRS, credentials="PRS_TOKEN=secret\n")
    _extension(project, "failing", "import sys\nsys.exit('it broke')\n")
    project.config(lambda data: data.update(gui={"skills": ["prs", "failing"], "every": "1h"}))
    cfg, state, _claude = project.load()
    made = _workers(cfg, state)
    extensions = gui.Extensions(cfg)
    assert "PR #412" not in _read(cfg, gui.page, extensions)  # the page does not wait for the scripts
    extensions.wait()
    rows = _sections(_read(cfg, gui.page, extensions))
    busy = rows["running · background"].split(f'href="/worker/{made["busy"]["id"]}"')[1].split("</a>")[0]
    assert ('<div class="doing clamp">Reads the changelog.</div>'
            '<div class="extra">PR #412 &lt;i&gt;passes&lt;/i&gt;</div><div class="extra">token set</div>'
            '<div class="foot">') in busy  # at most two lines, under what it does
    assert "extra" not in rows["scheduled"] and "extra" not in rows["old"]
    page = _read(cfg, gui.worker_page, made["busy"]["id"], extensions)
    assert '<dt>PR</dt><dd><a href="https://example.com/pr/412">#412 Busy one</a></dd>' in page
    assert "<dt>Bad link</dt><dd>no link</dd>" in page
    assert '<dt>failing</dt><dd><span class="muted">gui failed: it broke</span></dd>' in page
    assert "secret" not in page


def test_an_extension_runs_again_once_its_answer_is_old(project, monkeypatch):
    _extension(project, "count", "import json, pathlib\npath = pathlib.Path('count.txt')\n"
                                  "n = int(path.read_text()) + 1 if path.exists() else 1\npath.write_text(str(n))\n"
                                  "print(json.dumps({'card': [f'run {n}']}))\n")
    project.config(lambda data: data.update(gui={"skills": ["count"], "every": "1h"}))
    cfg, state, _claude = project.load()
    workers.create(cfg, state, "r1", "lazy", "Lazy one", "person")
    extensions = gui.Extensions(cfg)
    for _ in range(3):
        _read(cfg, gui.page, extensions)
        extensions.wait()
    assert "run 1" in _read(cfg, gui.page, extensions)
    clock = [gui.time.monotonic() + 3601]
    monkeypatch.setattr(gui.time, "monotonic", lambda: clock[0])
    assert "run 1" in _read(cfg, gui.page, extensions)  # the old answer, while the script runs again
    extensions.wait()
    assert "run 2" in _read(cfg, gui.page, extensions)


def test_gui_settings_and_check(project, capsys):
    project.config(lambda data: data.update(gui={"skills": ["nope"], "every": "30s"}))
    cfg, _state, _claude = project.load()
    assert cfg.gui.skills == ["nope"] and cfg.gui.every == timedelta(seconds=30)
    cli.main(["check"])
    assert "problem: gui extension nope: " in capsys.readouterr().out
    project.config(lambda data: data.update(gui={"skils": ["nope"]}))
    with pytest.raises(ConfigError, match="gui: unknown setting skils"):
        project.load()


def test_the_server_serves_the_pages(project):
    cfg, state, _claude = project.load()
    made = _workers(cfg, state)
    server = gui.make_server(cfg, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with urllib.request.urlopen(f"{base}/") as answer:
            assert answer.headers["Content-Type"] == "text/html; charset=utf-8"
            assert "Busy one" in answer.read().decode()
        with urllib.request.urlopen(f"{base}/worker/{made['asks']['id']}") as answer:
            assert "Which chat?" in answer.read().decode()
        for path in ("/worker/zzzzzz", "/other"):
            with pytest.raises(urllib.error.HTTPError, match="404"):
                urllib.request.urlopen(f"{base}{path}")
    finally:
        server.shutdown()
        server.server_close()


def test_a_script_gets_the_worker(project):
    _extension(project, "echo", "import json, sys\nprint(json.dumps({'card': [json.dumps(json.load(sys.stdin))]}))\n")
    cfg, state, _claude = project.load()
    row = workers.create(cfg, state, "r1", "lazy", "Lazy one", "person")
    answer = gui.run_script(cfg, "echo", json.dumps(gui._worker_json(cfg, state, row)))
    worker = json.loads(answer.card[0])
    assert worker["name"] == workers.name(row) and worker["role"] == "r1"
    assert (worker["status"], worker["variant"]) == ("finished", "idle")
    assert worker["folder"] == str(workers.folder(cfg, row)) and worker["context_md"].endswith("context.md")


def _usage(state, account: str, *meters: tuple, hours_ago: float = 0) -> None:
    """An account's last usage check: meters as (key, name, percent, resets_at)."""
    state.set_meta(f"usage_last:{account}", json.dumps({"at": _hours_ago(hours_ago), "meters": [
        {"key": key, "name": name, "percent": percent, "resets_at": resets_at,
         "model": key.split(":")[1] if ":" in key else None} for key, name, percent, resets_at in meters]}))


FIVE_HOUR, WEEKLY, FABLE = ("session", "the 5-hour limit"), ("weekly_all", "the weekly limit for all models"), \
    ("weekly_scoped:Fable", "the weekly Fable limit")


def _limit_rows(page: str) -> dict[str, str]:
    """The rows of the usage limits at the top of a page, by account, and `free`."""
    block = page.split('<div class="limits">')[1].split("</header>")[0]
    rows = {}
    for row in block.split('<span class="who"')[1:]:
        name = row.split(">", 1)[1].split("</span>")[0]
        rows[name] = row.split("</span>", 1)[1].split("</div>")[0]
    return rows


def test_the_pages_show_what_is_left_of_the_usage_limits(project):
    for name in ("work", "spare", "old"):
        project.account(name)
    cfg, state, _claude = project.load()
    row = workers.create(cfg, state, "r1", "lazy", "Lazy one", "person")
    passed = _hours_ago(1)  # this limit has reset since the check: it has used nothing
    _usage(state, "main", (*FIVE_HOUR, 90, None), (*WEEKLY, 57, None), (*FABLE, 20, None))
    _usage(state, "work", (*FIVE_HOUR, 40, passed), (*WEEKLY, 20, None))
    _usage(state, "spare", (*FIVE_HOUR, 25, None), (*WEEKLY, 10, None))
    _usage(state, "old", (*FIVE_HOUR, 5, None), hours_ago=5)  # too old to count
    accounts.set_muted(state, "spare", True)
    for page in (_read(cfg, gui.page), _read(cfg, gui.worker_page, row["id"])):
        rows = _limit_rows(page)
        assert list(rows) == ["free", "main", "old", "spare", "work"]
        # the sums below the 97% line: 5-hour 7 + 97, weekly 40 + 77, Fable 77; spare is muted. Each is coloured
        # by its share of what the accounts could give: 104 of 194, 117 of 194, 77 of 97
        assert rows["free"] == ('5-hour <b style="color:hsl(64,75%,45%)">104%</b> · '
                                'weekly <b style="color:hsl(72,75%,45%)">117%</b> · '
                                'weekly Fable <b style="color:hsl(95,75%,45%)">77%</b>')
        assert rows["main"].startswith('5-hour <b style="color:hsl(12,75%,45%)" title="has no reset time">90% used</b>')
        assert "weekly Fable <b" in rows["main"] and ">20% used</b>" in rows["main"]
        assert '5-hour <b style="color:hsl(120,75%,45%)" title="reset ' in rows["work"] and ">0% used</b>" in rows["work"]
        assert rows["spare"].startswith("muted · 5-hour") and ">25% used</b>" in rows["spare"]
        assert rows["old"] == "no usage numbers"


def test_the_usage_limits_without_numbers_or_accounts(project):
    cfg, state, _claude = project.load()
    assert _limit_rows(_read(cfg, gui.page)) == {"free": "no usage numbers", "main": "no usage numbers"}
    shutil.rmtree(cfg.accounts_dir / "main")
    assert '<div class="limits">' not in _read(cfg, gui.page)
