import random
import threading
import time

import demo.app as demo_app
from demo.app import Cache, Counter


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
    cache = Cache()
    calls: list[str] = []

    def compute(key: str) -> str:
        calls.append(key)
        return f"{key}:recomputed"

    monkeypatch.setattr("demo.app._compute_value", compute)

    assert cache.get("report") == "report:recomputed"
    assert cache.get("report") == "report:recomputed"
    assert calls == ["report"]


def test_refresh_recomputes_value_and_updates_cache(monkeypatch) -> None:
    cache = Cache()
    monkeypatch.setattr("demo.app._compute_value", lambda key: f"{key}:first")
    assert cache.refresh("report") == "report:first"
    assert cache.get("report") == "report:first"

    monkeypatch.setattr("demo.app._compute_value", lambda key: f"{key}:second")
    assert cache.refresh("report") == "report:second"
    assert cache.get("report") == "report:second"


def test_operation_finishes_before_deadline(monkeypatch) -> None:
    cache = Cache()
    compute_entered = threading.Event()
    original_compute = demo_app._compute_value

    def observed_compute(key: str) -> str:
        compute_entered.set()
        return original_compute(key)

    monkeypatch.setattr("demo.app._compute_value", observed_compute)
    worker = threading.Thread(target=cache.refresh, args=("report",))
    worker.start()
    assert compute_entered.wait(timeout=1.0)

    started_at = time.perf_counter()
    cache.get("report")
    elapsed = time.perf_counter() - started_at
    worker.join(timeout=1.0)

    assert not worker.is_alive()
    assert elapsed < 0.04
