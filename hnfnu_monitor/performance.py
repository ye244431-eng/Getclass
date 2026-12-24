"""Fixed-size, session-local latency and outcome samples. No request contents."""
from collections import Counter, deque
from math import ceil
from time import monotonic


class Performance:
    def __init__(self, limit: int = 256) -> None:
        self.limit = limit
        self._samples: dict[str, deque[float]] = {}
        self.outcomes: deque[str] = deque(maxlen=limit)

    def add(self, name: str, milliseconds: float) -> None:
        if name not in self._samples:
            self._samples[name] = deque(maxlen=self.limit)
        self._samples[name].append(round(milliseconds, 2))

    def elapsed(self, name: str, start: float) -> None:
        self.add(name, (monotonic() - start) * 1000)

    def latest(self, name: str) -> float:
        return self._samples[name][-1] if name in self._samples else 0.0

    def snapshot(self) -> dict:
        timings = {}
        for name, values in self._samples.items():
            ordered = sorted(values)
            timings[name] = {
                "last": values[-1], "count": len(values),
                **{f"p{p}": ordered[ceil(len(ordered) * p / 100) - 1] for p in (50, 95, 99)},
            }
        return {"limit": self.limit, "timings": timings, "outcomes": dict(Counter(self.outcomes))}
