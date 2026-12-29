"""Check the production publication permit using bounded acknowledgment traces."""

from itertools import product

from src.application.publication_gate import (
    AwaitingPublication,
    ConfirmedPublication,
    Stopped,
    allows,
    confirm,
)

_EVENTS = ("acquire", "archive", "old_archive", "publish", "old_publish", "expire", "stop")
_Gate = AwaitingPublication | ConfirmedPublication | Stopped


def _update_gate(gate: _Gate, event: str, generation: int, expires_at: float) -> _Gate:
    if event == "stop":
        return Stopped()
    if isinstance(gate, Stopped):
        return gate
    if event == "acquire":
        return AwaitingPublication(generation)
    if event == "publish" and isinstance(gate, AwaitingPublication):
        return confirm(gate, expires_at)
    return gate


def _contract_allows(trace: tuple[str, ...]) -> bool:
    """Independent reference: both acknowledgments in the current unexpired epoch."""
    if "stop" in trace:
        return False
    start = max((index for index, event in enumerate(trace) if event == "acquire"), default=-1)
    current = trace[start + 1 :]
    last_archive = next((event for event in reversed(current) if event.endswith("archive")), None)
    return last_archive == "archive" and "publish" in current and "expire" not in current


def _production_gate_trace(trace: tuple[str, ...]) -> None:
    gate: _Gate = AwaitingPublication(1)
    generation, archived_generation = 1, 0
    now, expires_at = 0.0, 1.0
    for index, event in enumerate(trace):
        match event:
            case "acquire":
                generation += 1
                expires_at = now + 1.0
            case "archive":
                archived_generation = generation
            case "old_archive":
                archived_generation = generation - 1
            case "expire":
                now = expires_at
        gate = _update_gate(gate, event, generation, expires_at)
        reference = trace[: index + 1]
        assert (
            isinstance(gate, ConfirmedPublication) and allows(gate, archived_generation, now)
        ) == (_contract_allows(reference)), reference


def test_publication_permit_matches_bounded_acknowledgment_model() -> None:
    # All 2,401 length-four traces and their prefixes: two acknowledgment orders,
    # a newer generation, late old callbacks, expiry at the boundary, and stop.
    for trace in product(_EVENTS, repeat=4):
        _production_gate_trace(trace)
