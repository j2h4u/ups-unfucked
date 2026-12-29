"""Typed publication acknowledgement used to authorize self-tests."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class New:
    pass


@dataclass(frozen=True, slots=True)
class AwaitingPublication:
    generation: int


@dataclass(frozen=True, slots=True)
class ConfirmedPublication:
    generation: int
    expires_at: float


@dataclass(frozen=True, slots=True)
class Stopped:
    pass


PublicationGate = New | AwaitingPublication | ConfirmedPublication | Stopped


def confirm(state: AwaitingPublication, expires_at: float) -> ConfirmedPublication:
    return ConfirmedPublication(state.generation, expires_at)


def allows(state: ConfirmedPublication, generation: int, now: float) -> bool:
    return state.generation == generation and now < state.expires_at
