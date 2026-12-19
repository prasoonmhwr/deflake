"""Small application with an intentionally unsafe counter and a real cache."""

import random
import threading
import time

SLOW_COMPUTE_RATE = 0.2
SLOW_COMPUTE_DELAY_SECONDS = 0.05


class Cache:
    """In-memory cache.

    ``refresh`` holds the cache lock during the slow recompute while ``get``
    takes the same lock, so a slow refresh blocks readers.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: dict[str, str] = {}

    def clear(self) -> None:
        with self._lock:
            self._values.clear()

    def get(self, key: str) -> str:
        with self._lock:
            if key not in self._values:
                self._values[key] = _compute_value(key)
            return self._values[key]

    def refresh(self, key: str) -> str:
        with self._lock:
            value = _compute_value(key)
            self._values[key] = value
            return value


_DEFAULT_CACHE = Cache()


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
    """Clear the default in-memory cache."""
    _DEFAULT_CACHE.clear()


def _compute_value(key: str) -> str:
    """Compute a missing value, taking a blocking slow path 20% of the time."""
    if random.random() < SLOW_COMPUTE_RATE:
        time.sleep(SLOW_COMPUTE_DELAY_SECONDS)
    return f"{key}:recomputed"


def get_cached_value(key: str) -> str:
    """Return a cached value from the default cache, computing on a miss."""
    return _DEFAULT_CACHE.get(key)


def refresh_cached_value(key: str) -> str:
    """Recompute and store a value in the default cache."""
    return _DEFAULT_CACHE.refresh(key)


def main() -> None:
    counter = Counter()
    counter.increment()
    print(f"Counter value: {counter.value}")


if __name__ == "__main__":
    main()
