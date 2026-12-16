"""Small application with an intentionally unsafe counter."""

import time


class Counter:
    """A counter whose increment is vulnerable to concurrent updates."""

    def __init__(self) -> None:
        self.value = 0

    def increment(self) -> None:
        current = self.value
        time.sleep(0.001)
        self.value = current + 1


def main() -> None:
    counter = Counter()
    counter.increment()
    print(f"Counter value: {counter.value}")


if __name__ == "__main__":
    main()
