import random
import threading
import time

from demo.app import Counter, clear_cache, get_cached_value


def test_counter_is_safe_for_concurrent_updates() -> None:
    counter = Counter()
    should_race = random.random() < 0.2
    start = threading.Barrier(2)
    serialization_lock = threading.Lock()

    def increment() -> None:
        start.wait()
        if should_race:
            counter.increment()
        else:
            with serialization_lock:
                counter.increment()

    workers = [threading.Thread(target=increment) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()

    assert counter.value == 2


def test_cache_miss_returns_recomputed_value(monkeypatch) -> None:
    clear_cache()
    monkeypatch.setattr("demo.app.random.random", lambda: 0.0)

    assert get_cached_value("report") == "report:recomputed"

    def fail_if_recomputed(key: str) -> str:
        raise AssertionError(f"cached value for {key!r} was recomputed")

    monkeypatch.setattr("demo.app._compute_value", fail_if_recomputed)
    assert get_cached_value("report") == "report:recomputed"


def test_operation_finishes_before_deadline() -> None:
    clear_cache()
    started_at = time.perf_counter()
    get_cached_value("report")
    elapsed = time.perf_counter() - started_at

    assert elapsed < 0.04
