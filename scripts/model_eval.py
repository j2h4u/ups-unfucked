"""Evaluate five-minute voltage projections on recorded, closed blackouts."""

import argparse
import json
import math
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from statistics import mean

from scripts.empirical import Example, Reading, predict, summarize
from src.adapters.battery_history import canonical_timestamp
from src.adapters.jsonl_errors import EventStoreError
from src.adapters.minimal_event_file import TelemetrySample, read
from src.adapters.model_owner import ModelOwner
from src.adapters.model_state_schema import DEFAULT_IR_K_V_PER_PP, TargetModelStateError
from src.battery_math.lut import soc_from_voltage
from src.battery_math.peukert import PeukertParameters, runtime_minutes
from src.domain.model_feedback import (
    IRObservation,
    LearningEvidence,
    extract_ir_observation,
    pooled_ir_estimate,
)
from src.domain.values import MAX_IR_K, MIN_IR_K, FrozenModelSnapshot, status_flags
from src.ema_filter import EMAFilter
from src.monitor_config import STATE_DIR

GRID = (0.005, 0.010, 0.015, 0.020, 0.025, 0.030, 0.035, 0.040)


@dataclass(frozen=True)
class Pair:
    start: datetime
    end: datetime
    origin: TelemetrySample
    target: TelemetrySample
    samples: tuple[TelemetrySample, ...] = ()


def _time(row: TelemetrySample) -> datetime:
    return datetime.fromisoformat(row["at"].replace("Z", "+00:00"))


def _history(path: Path) -> dict[str, str]:
    content = path.read_text()
    if content and not content.endswith("\n"):
        raise ValueError("history has a torn tail")
    kinds: dict[str, str] = {}
    for line in content.splitlines():
        record = json.loads(line)
        if not isinstance(record, dict):
            raise ValueError("history record is not an object")
        if record.get("kind") in {"blackout", "self_test"}:
            at = record.get("at")
            if not isinstance(at, str):
                raise ValueError("invalid history timestamp")
            key = canonical_timestamp(at)
            kind = str(record["kind"])
            if key in kinds:
                raise ValueError("duplicate or conflicting episode classification")
            kinds[key] = kind
    return kinds


def _valid(row: TelemetrySample) -> bool:
    battery_v, load_pct = row["battery_v"], row["load_pct"]
    return (
        battery_v is not None
        and math.isfinite(battery_v)
        and battery_v > 0
        and load_pct is not None
        and math.isfinite(load_pct)
        and 0 < load_pct <= 100
    )


def _pair(rows: list[TelemetrySample]) -> Pair | None:
    start = _time(rows[0])
    prefix: list[TelemetrySample] = []
    for row in rows:
        flags = status_flags(row["status"])
        if "OB" not in flags or "CAL" in flags or not _valid(row):
            break
        if prefix and (_time(row) - _time(prefix[-1])).total_seconds() > 15:
            break
        prefix.append(row)
    origin = next((row for row in prefix if (_time(row) - start).total_seconds() >= 60), None)
    if origin is None or (_time(origin) - start).total_seconds() > 71:
        return None
    target = next(
        (row for row in prefix if (_time(row) - _time(origin)).total_seconds() >= 300), None
    )
    if target is None or (_time(target) - _time(origin)).total_seconds() > 311:
        return None
    return Pair(start, _time(rows[-1]), origin, target, tuple(prefix))


def _pairs(
    records: tuple[TelemetrySample, ...], kinds: dict[str, str]
) -> tuple[list[Pair], Counter[str], list[tuple[datetime, IRObservation]]]:
    pairs: list[Pair] = []
    observations: list[tuple[datetime, IRObservation]] = []
    counts: Counter[str] = Counter()
    active: list[TelemetrySample] = []
    previous: datetime | None = None
    for row in records:
        at = _time(row)
        if previous is not None and at < previous:
            raise ValueError("telemetry chronology goes backwards")
        duplicate = previous is not None and at == previous
        previous = at
        flags = status_flags(row["status"])
        if "OB" in flags or "CAL" in flags:
            if duplicate and active:
                raise ValueError("duplicate timestamp inside an episode")
            active.append(row)
        elif active:
            if "OL" not in flags:
                counts["not closed online"] += 1
            else:
                key = canonical_timestamp(active[0]["at"])
                if kinds.get(key) != "blackout":
                    counts["not classified blackout"] += 1
                else:
                    _collect_episode([*active, row], pairs, counts, observations)
            active = []
    if active:
        counts["not closed online"] += 1
    return pairs, counts, observations


def _collect_episode(
    episode: list[TelemetrySample],
    pairs: list[Pair],
    counts: Counter[str],
    observations: list[tuple[datetime, IRObservation]],
) -> None:
    evidence = [
        LearningEvidence(r["at"], r["battery_v"], r["load_pct"], r["status"]) for r in episode
    ]
    observation = extract_ir_observation(evidence)
    if observation is not None:
        observations.append((_time(episode[-1]), observation))
    pair = _pair(episode)
    if pair is None:
        counts["insufficient contiguous data"] += 1
    else:
        pairs.append(pair)


def project(
    voltage: float,
    load: float,
    k: float,
    snapshot: FrozenModelSnapshot,
    elapsed_seconds: float = 300,
) -> float:
    return _project_loads(voltage, (load, load), [(load, elapsed_seconds)], k, snapshot)


def _project_loads(
    voltage: float,
    endpoint_loads: tuple[float, float],
    intervals: list[tuple[float, float]],
    k: float,
    snapshot: FrozenModelSnapshot,
) -> float:
    correction = k * (endpoint_loads[0] - snapshot.ir_reference_load_percent)
    soc = soc_from_voltage(voltage + correction, snapshot.lut)
    parameters = PeukertParameters(
        snapshot.rated_capacity_ah,
        snapshot.peukert_exponent,
        snapshot.nominal_voltage_v,
        snapshot.nominal_power_watts,
    )
    drain = sum(
        seconds / 60.0 / runtime_minutes(1.0, load, parameters) for load, seconds in intervals
    )
    future = max(0.0, soc - drain)
    correction = k * (endpoint_loads[1] - snapshot.ir_reference_load_percent)
    for upper, lower in zip(snapshot.lut, snapshot.lut[1:], strict=False):
        if upper.soc >= future >= lower.soc:
            fraction = (future - lower.soc) / (upper.soc - lower.soc)
            return lower.voltage_v + fraction * (upper.voltage_v - lower.voltage_v) - correction
    return (
        snapshot.lut[0].voltage_v if future > snapshot.lut[0].soc else snapshot.lut[-1].voltage_v
    ) - correction


def _errors(pair: Pair, snapshot: FrozenModelSnapshot, k: float, mode: str = "constant") -> float:
    voltage, load, target = (
        pair.origin["battery_v"],
        pair.origin["load_pct"],
        pair.target["battery_v"],
    )
    assert voltage is not None and load is not None and target is not None
    elapsed = (_time(pair.target) - _time(pair.origin)).total_seconds()
    if mode == "constant":
        projection = project(voltage, load, k, snapshot, elapsed)
    else:
        samples = pair.samples
        origin_index = samples.index(pair.origin)
        selected = (
            samples[: origin_index + 1]
            if mode == "causal"
            else samples[origin_index : samples.index(pair.target) + 1]
        )
        intervals = [
            (a["load_pct"], (_time(b) - _time(a)).total_seconds())
            for a, b in zip(selected, selected[1:], strict=False)
        ]
        assert intervals and all(value is not None for value, _ in intervals)
        loads = [(float(value), seconds) for value, seconds in intervals if value is not None]
        if mode == "causal":
            duration = sum(seconds for _, seconds in loads)
            target_load = sum(value * seconds for value, seconds in loads) / duration
            loads = [(value, seconds * elapsed / duration) for value, seconds in loads]
        else:
            target_load = pair.target["load_pct"]
            assert target_load is not None
        projection = _project_loads(voltage, (load, target_load), loads, k, snapshot)
    return abs(projection - target)


def _pooled_report(
    pairs: list[Pair],
    observations: list[tuple[datetime, IRObservation]],
    snapshot: FrozenModelSnapshot,
) -> list[str]:
    pooled = pooled_ir_estimate([observation for _, observation in observations])
    value = f"{pooled:.6f}" if pooled is not None else "unavailable"
    lines = [f"Pooled regression: {len(observations)} episodes with evidence; full-data k={value}."]
    scores: dict[str, list[tuple[float, float]]] = {mode: [] for mode in ("constant", "replay")}
    for pair in pairs:
        past = [observation for end, observation in observations if end < pair.start]
        past_k = pooled_ir_estimate(past)
        if past_k is None or not MIN_IR_K <= past_k <= MAX_IR_K:
            lines.append(
                f"Pooled held-out skipped for {pair.start.isoformat()}: insufficient evidence or unsupported k"
            )
            continue
        for mode in scores:
            scores[mode].append(
                (
                    _errors(pair, snapshot, snapshot.ir_k_v_per_pp, mode),
                    _errors(pair, snapshot, past_k, mode),
                )
            )
    for mode, values in scores.items():
        if values:
            lines.append(
                f"Pooled held-out events: {len(values)}; {mode} MAE V saved={mean(row[0] for row in values):.3f} pooled={mean(row[1] for row in values):.3f}"
            )
        else:
            lines.append(f"Pooled held-out events: 0; {mode} comparison unavailable")
    return lines


def _event_minima(
    pair: Pair, snapshot: FrozenModelSnapshot, training: list[Example]
) -> tuple[dict[str, list[float]], list[Example]]:
    readings: list[Reading] = []
    for row in pair.samples:
        voltage, load = row["battery_v"], row["load_pct"]
        assert voltage is not None and load is not None
        readings.append(((_time(row) - pair.start).total_seconds(), voltage, load))
    event: dict[str, list[float]] = {name: [] for name in ("empirical", "saved", "persistence")}
    examples: list[Example] = []
    anchor = 60
    while anchor <= readings[-1][0]:
        index = next((i for i, row in enumerate(readings) if row[0] >= anchor), None)
        if index is None:
            break
        end = next(
            (
                i
                for i in range(index + 1, len(readings))
                if readings[i][0] - readings[index][0] >= 300
            ),
            None,
        )
        if end is None:
            break
        if readings[end][0] - readings[index][0] <= 311:
            history = readings[: index + 1]
            actual = min(row[1] for row in readings[index + 1 : end + 1])
            examples.append((summarize(history), actual))
            prediction = predict(history, training)
            if prediction is not None:
                ema = EMAFilter()
                for _, voltage, load in history:
                    ema.add_sample(voltage, load)
                assert ema.voltage is not None and ema.load is not None
                forecasts = (
                    prediction,
                    project(
                        ema.voltage,
                        ema.load,
                        snapshot.ir_k_v_per_pp,
                        snapshot,
                        readings[end][0] - readings[index][0],
                    ),
                    readings[index][1],
                )
                for name, forecast in zip(event, forecasts, strict=True):
                    event[name].append(round(forecast - actual, 10))
        anchor += 60
    return event, examples


def _minimum_report(pairs: list[Pair], snapshot: FrozenModelSnapshot) -> list[str]:
    training: list[Example] = []
    results: dict[str, list[list[float]]] = {
        name: [] for name in ("empirical", "saved", "persistence")
    }
    for pair in pairs:
        event, examples = _event_minima(pair, snapshot, training)
        for name in results:
            if event[name]:
                results[name].append(event[name])
        training.extend(examples)
    lines = ["Exploratory five-minute minimum voltage evaluation; not for shutdown decisions."]
    for name, events in results.items():
        errors = [error for event in events for error in event]
        if errors:
            lines.append(
                f"  {name}: events={len(events)} windows={len(errors)} "
                f"equal-event MAE={mean(mean(abs(e) for e in event) for event in events):.3f} V "
                f"mean overprediction={mean(mean(max(e, 0) for e in event) for event in events):.3f} V "
                f"over >0.1 V={sum(e > 0.1 for e in errors)} under >0.1 V={sum(e < -0.1 for e in errors)}"
            )
        else:
            lines.append(f"  {name}: events=0 windows=0; comparison unavailable")
    return lines


def evaluate(state_dir: Path) -> str:
    snapshot = ModelOwner(state_dir / "model.json").current_snapshot()
    pairs, counts, observations = _pairs(
        read(state_dir / "telemetry.jsonl").records, _history(state_dir / "history.jsonl")
    )
    lines = [
        "Five-minute voltage projection, not a historic daemon prediction.",
        f"Saved k: {snapshot.ir_k_v_per_pp:.3f} V per load percentage point.",
        f"Eligible closed blackouts: {len(pairs)}; exclusions: {dict(counts)}",
    ]
    modes = ("constant", "causal", "replay")
    scores: dict[str, list[tuple[float, float, float]]] = {mode: [] for mode in modes}
    for index, pair in enumerate(pairs):
        origin, target = pair.origin["battery_v"], pair.target["battery_v"]
        assert origin is not None and target is not None
        elapsed = (_time(pair.target) - _time(pair.origin)).total_seconds()
        context = (
            f"{pair.start.isoformat()}: elapsed={elapsed:.0f}s voltage={origin:.2f}->{target:.2f}V "
            f"load={pair.origin['load_pct']}% target_load={pair.target['load_pct']}%"
        )
        if not index:
            lines.append(f"{context} training only")
            continue
        training = [earlier for earlier in pairs[:index] if earlier.end < pair.start]
        if len(training) != index:
            raise ValueError("overlapping episodes would leak future evidence")
        lines.append(context)
        for mode in modes:
            best = min(
                GRID,
                key=lambda k: (
                    round(mean(_errors(p, snapshot, k, mode) for p in training), 10),
                    abs(k - DEFAULT_IR_K_V_PER_PP),
                    k,
                ),
            )
            score = (
                abs(origin - target),
                _errors(pair, snapshot, snapshot.ir_k_v_per_pp, mode),
                _errors(pair, snapshot, best, mode),
            )
            scores[mode].append(score)
            lines.append(
                f"  {mode} k={best:.3f} absolute error V persistence={score[0]:.3f} "
                f"saved={score[1]:.3f} fitted={score[2]:.3f}"
            )
    if scores["constant"]:
        for mode in modes:
            averages = [mean(row[i] for row in scores[mode]) for i in range(3)]
            lines.append(
                f"Common held-out events: {len(scores[mode])}; {mode} MAE V "
                f"persistence={averages[0]:.3f} saved={averages[1]:.3f} fitted={averages[2]:.3f}"
            )
    else:
        lines.append(
            "Insufficient data: at least two eligible events are needed for held-out evaluation."
        )
    lines.extend(_pooled_report(pairs, observations, snapshot))
    lines.append(
        "Limitations: causal forecast assumes the first-minute load distribution continues; "
        "replay uses future measured load and is not a forecast. "
        "Current model snapshot applied retrospectively; "
        "no capacity inference or automatic changes. Voltage readings are quantized; "
        "grid differences below 0.1 V do not identify k."
    )
    lines.extend(_minimum_report(pairs, snapshot))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state_dir", nargs="?", type=Path, default=STATE_DIR)
    args = parser.parse_args(argv)
    try:
        print(evaluate(args.state_dir))
    except (OSError, ValueError, EventStoreError, TargetModelStateError) as error:
        print(f"model-eval: {error}", file=sys.stderr)
        raise SystemExit(2) from error


if __name__ == "__main__":
    main()
