import pytest

from scripts.empirical import Features, predict, summarize


def test_empty_training_has_no_prediction() -> None:
    assert predict([(0, 12.0, 20.0)], []) is None


def test_summary_uses_trailing_window() -> None:
    features = summarize([(0, 13.0, 10.0), (30, 12.0, 20.0), (60, 11.0, 30.0)])
    assert features.voltage == pytest.approx(11.0)
    assert features.voltage_change == pytest.approx(-1.0)


def test_prediction_uses_five_nearest_median_drops_and_shifts_with_voltage() -> None:
    training = [
        (Features(12.0, 20.0, 0.0, 60.0), 12.0 - drop) for drop in (0.1, 0.2, 0.3, 0.4, 0.5)
    ]
    training.append((Features(12.0, 100.0, 0.0, 60.0), 10.0))
    assert predict([(60, 12.0, 20.0)], training) == pytest.approx(11.7)
    assert predict([(60, 13.0, 20.0)], training) == pytest.approx(12.7)
