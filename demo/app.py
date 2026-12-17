"""Small application with an intentionally unsafe counter and a real cache."""

import random
import threading
import time

SLOW_COMPUTE_RATE = 0.2
SLOW_COMPUTE_DELAY_SECONDS = 0.05
_CACHE: dict[str, str] = {}


class Counter:
    """A counter safe for concurrent updates."""

    def __init__(self) -> None:
        self.value = 0
        self._lock = threading.Lock()

    def increment(self) -> None:
        with self._lock:
            current = self.value
            time.sleep(0.001)
            self.value = current + 1


def clear_cache() -> None:
    """Clear the in-memory cache."""
    _CACHE.clear()


def _compute_value(key: str) -> str:
    """Compute a missing value, taking a blocking slow path 20% of the time."""
    if random.random() < SLOW_COMPUTE_RATE:
        time.sleep(SLOW_COMPUTE_DELAY_SECONDS)
    return f"{key}:recomputed"


def get_cached_value(key: str) -> str:
    """Return a cached value, computing and storing it on a cache miss."""
    if key in _CACHE:
        return _CACHE[key]
    value = _compute_value(key)
    _CACHE[key] = value
    return value


def main() -> None:
    counter = Counter()
    counter.increment()
    print(f"Counter value: {counter.value}")


if __name__ == "__main__":
    main()
