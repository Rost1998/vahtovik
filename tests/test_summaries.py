import json
import threading
import time
from datetime import timedelta

from vahtovik import summaries


def _until(check, seconds: float = 5) -> None:
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def test_the_pool_runs_at_most_its_size_at_once_the_lowest_priority_first():
    pool = summaries.Pool(2, "test")
    gate, lock = threading.Event(), threading.Lock()
    order, now, most = [], [0], [0]

    def job(name):
        def run():
            with lock:
                now[0] += 1
                most[0] = max(most[0], now[0])
                order.append(name)
            gate.wait(5)
            with lock:
                now[0] -= 1
        return run

    pool.submit(job("first"), 5)
    pool.submit(job("second"), 5)
    _until(lambda: len(order) == 2)
    for name, priority in (("late", 9), ("soon", 1), ("middle", 4), ("also late", 9)):
        pool.submit(job(name), priority)
    gate.set()
    pool.shutdown(wait=True)
    assert most[0] == 2
    assert order == ["first", "second", "soon", "middle", "late", "also late"]


def test_the_pool_drops_the_jobs_that_wait_when_it_is_shut_down():
    pool, gate, ran = summaries.Pool(1, "test"), threading.Event(), []
    pool.submit(lambda: (ran.append(1), gate.wait(5)))
    _until(lambda: ran)
    pool.submit(lambda: ran.append(2))
    pool.shutdown(wait=False, cancel_futures=True)
    pool.submit(lambda: ran.append(3))
    gate.set()
    pool.shutdown(wait=True)
    assert ran == [1]


def test_a_text_is_written_once_per_input_and_kept_in_a_file(project):
    cfg, _state, _claude = project.load()
    texts = summaries.Summaries(cfg, "notes", summaries.Pool(2, "test"))
    gate, calls = threading.Event(), []

    def write():
        calls.append(1)
        gate.wait(5)
        return "One.", None, summaries.RETRY

    assert texts.progress("w1") == ("", None)
    assert texts.ask("w1", "key-1", write)
    _until(lambda: texts.progress("w1")[0] == "running")
    assert not texts.ask("w1", "key-2", write)  # one is on its way
    gate.set()
    texts.wait()
    assert texts.get("w1").text == "One." and texts.progress("w1") == ("", None)
    assert not texts.ask("w1", "key-1", write)  # it has one of this input
    assert json.loads((cfg.data_dir / "gui" / "notes" / "w1.json").read_text())["of"] == "key-1"
    again = summaries.Summaries(cfg, "notes", summaries.Pool(2, "test"))  # as after a restart
    assert again.get("w1").text == "One." and not again.ask("w1", "key-1", write)
    assert not again.ask("w1", "key-2", write, again=timedelta(minutes=5))  # too soon after the last one
    assert again.ask("w1", "key-2", write)
    again.wait()
    assert len(calls) == 2


def test_a_text_that_failed_is_tried_again_after_its_wait(project):
    cfg, _state, _claude = project.load()
    texts = summaries.Summaries(cfg, "notes", summaries.Pool(1, "test"))
    texts.ask("w1", "k", lambda: (None, "API Error: 500", summaries.RETRY))
    texts.wait()
    assert texts.progress("w1") == ("failed", "API Error: 500") and texts.get("w1") is None
    assert not texts.ask("w1", "k", lambda: ("Two.", None, summaries.RETRY))
    texts.failed["w1"] = (0, "older")  # its time to try again has come
    assert texts.ask("w1", "k", lambda: ("Two.", None, summaries.RETRY))
    texts.wait()
    assert texts.get("w1").text == "Two."


def test_a_text_whose_writing_raises_counts_as_failed(project):
    cfg, _state, _claude = project.load()
    texts = summaries.Summaries(cfg, "notes", summaries.Pool(1, "test"))

    def broken():
        raise ValueError("bad")

    texts.ask("w1", "k", broken)
    texts.wait()
    assert texts.progress("w1") == ("failed", "ValueError: bad")


def test_after_close_no_text_starts(project):
    cfg, _state, _claude = project.load()
    texts = summaries.Summaries(cfg, "notes", summaries.Pool(1, "test"))
    texts.close()
    assert not texts.ask("w1", "k", lambda: ("One.", None, summaries.RETRY))


def test_the_oldest_wait_is_of_the_text_that_waits_longest_for_its_turn(project):
    cfg, _state, _claude = project.load()
    texts = summaries.Summaries(cfg, "notes", summaries.Pool(1, "test"))
    gate = threading.Event()
    assert texts.oldest_wait() is None
    texts.ask("w1", "k", lambda: (gate.wait(5), ("One.", None, summaries.RETRY))[1])
    _until(lambda: texts.progress("w1")[0] == "running")
    assert texts.oldest_wait() is None  # being written: it waits no more
    texts.ask("w2", "k", lambda: ("Two.", None, summaries.RETRY))
    time.sleep(0.05)
    assert texts.oldest_wait() >= 0.05
    gate.set()
    texts.wait()
    assert texts.oldest_wait() is None
