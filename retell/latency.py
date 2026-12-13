"""
How long a caller waits for an answer. Logged for each reply and once per call, in milliseconds.

The clock starts when Retell asks for a reply and stops when our text leaves the server. What the
caller feels also includes Retell noticing that they finished, the voice and the network: that
number comes from Retell after the call.
"""
import math
import time


def percentile(values: list[float], p: int) -> float:
    """Nearest rank: always a wait that really happened. With few values, p95 is simply the slowest."""
    return sorted(values)[math.ceil(p / 100 * len(values)) - 1]


class ReplyClock:
    """
    ready:       history loaded, the caller's words saved; the search and the model can start
    first words: the first sentence was sent, which may be only "One moment, let me check that."
    answer:      the first sentence of the real answer was sent
    done:        everything was sent
    """

    def __init__(self, now=time.perf_counter):
        self._now, self._start = now, now()
        self.ms: dict[str, float] = {}

    def mark(self, step: str) -> None:
        """Only the first time counts."""
        self.ms.setdefault(step, (self._now() - self._start) * 1000)

    def __str__(self):
        return ", ".join(f"{step} {ms:.0f} ms" for step, ms in self.ms.items())


def summary(replies: list[dict[str, float]]) -> str:
    """One line for a whole call."""
    parts = [f"{len(replies)} replies"]
    for step in ("first words", "answer"):
        values = [r[step] for r in replies if step in r]
        if values:
            parts.append(f"{step} p50 {percentile(values, 50):.0f}, p95 {percentile(values, 95):.0f}, "
                         f"max {max(values):.0f} ms")
    return "; ".join(parts)
