"""Results kept in the API's memory (server/cache.py)."""

import threading

import pytest

from server import cache
from server.cache import Briefly, keep


@pytest.fixture
def clock(monkeypatch):
    """A clock the test moves itself: clock[0] is the time in seconds."""
    time = [0.0]
    monkeypatch.setattr(cache, "now", lambda: time[0])
    return time


def test_a_result_is_kept_until_its_time_is_over(clock):
    calls = []

    @keep(60)
    def load(x):
        calls.append(x)
        return x * 2

    assert (load(1), load(1)) == (2, 2)
    assert calls == [1]
    clock[0] = 61
    load(1)
    assert calls == [1, 1]


def test_each_argument_has_its_own_result():
    @keep(60)
    def load(x):
        return x * 2

    assert (load(1), load(2)) == (2, 4)


def test_a_failure_is_tried_again_after_half_a_minute_not_at_once(clock):
    """A source that is down (or says "too many requests") is not asked by every visitor."""
    calls = []

    @keep(3600)
    def load():
        calls.append(1)
        if len(calls) == 1:
            raise ValueError("down")
        return "fine"

    for _ in range(3):
        with pytest.raises(ValueError, match="down"):
            load()
    assert len(calls) == 1
    clock[0] = 31
    assert load() == "fine"


def test_only_so_many_results_are_kept():
    calls = []

    @keep(60, entries=2)
    def load(x):
        calls.append(x)
        return x

    for x in (1, 2, 3, 1):  # 3 pushes out 1, the oldest
        load(x)
    assert calls == [1, 2, 3, 1]


def test_visitors_at_the_same_moment_share_one_load():
    calls, inside, go_on = [], threading.Event(), threading.Event()

    @keep(60)
    def load():
        calls.append(1)
        inside.set()
        go_on.wait(5)
        return "done"

    results = []
    threads = [threading.Thread(target=lambda: results.append(load())) for _ in range(5)]
    for t in threads:
        t.start()
    assert inside.wait(5)
    go_on.set()
    for t in threads:
        t.join(5)
    assert results == ["done"] * 5
    assert len(calls) == 1


def test_an_incomplete_result_is_kept_only_briefly(clock):
    answers = [Briefly("most of it"), Briefly("a bit more", 30), "all of it"]

    @keep(3600)
    def load():
        return answers.pop(0)

    assert (load(), load()) == ("most of it", "most of it")
    clock[0] = 301
    assert load() == "a bit more"
    clock[0] = 332
    assert load() == "all of it"
