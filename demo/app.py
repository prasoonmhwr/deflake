"""Small application with an intentionally unsafe counter and a slow cache miss."""

import random
import time

CACHE_MISS_RATE = 0.2
CACHE_MISS_DELAY_SECONDS = 0.05


class Counter:
    """A counter whose increment is vulnerable to concurrent updates."""

    def __init__(self) -> None:
        self.value = 0

    def increment(self) -> None:
        current = self.value
        time.sleep(0.001)
        self.value = current + 1


def get_cached_value(key: str) -> str:
    """Return a value, taking a blocking slow path on simulated cache misses."""
    if random.random() < CACHE_MISS_RATE:
        time.sleep(CACHE_MISS_DELAY_SECONDS)
        return f"{key}:recomputed"
    return f"{key}:cached"


def main() -> None:
    counter = Counter()
    counter.increment()
    print(f"Counter value: {counter.value}")


if __name__ == "__main__":
    main()
