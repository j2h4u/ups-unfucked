"""Empirical voltage prediction from previous outage observations."""

from collections.abc import Sequence
from statistics import mean, median, pstdev
from typing import NamedTuple

Reading = tuple[float, float, float]


class Features(NamedTuple):
    voltage: float
    load: float
    voltage_change: float
    elapsed: float


Example = tuple[Features, float]


def summarize(history: Sequence[Reading]) -> Features:
    """Summarize a nonempty, chronologically ordered history."""
    elapsed = history[-1][0]
    current = [reading for reading in history if elapsed - 30 < reading[0] <= elapsed]
    previous = [reading for reading in history if elapsed - 60 < reading[0] <= elapsed - 30]
    voltage = mean(reading[1] for reading in current)
    change = voltage - mean(reading[1] for reading in previous) if previous else 0.0
    return Features(voltage, mean(reading[2] for reading in current), change, elapsed)


def predict(history: Sequence[Reading], training: Sequence[Example]) -> float | None:
    """Predict the minimum voltage in the next five minutes."""
    if not training:
        return None
    features = summarize(history)

    def vector(item: Features) -> tuple[float, float, float, float]:
        return item.voltage, item.load, item.voltage_change, item.elapsed

    scales = [
        pstdev(values) for values in zip(*(vector(item) for item, _ in training), strict=True)
    ]

    def distance(example: Example) -> float:
        return sum(
            ((current - previous) / scale) ** 2
            for current, previous, scale in zip(
                vector(features), vector(example[0]), scales, strict=True
            )
            if scale
        )

    neighbors = sorted(training, key=distance)[:5]
    return features.voltage - median(feature.voltage - label for feature, label in neighbors)
