# pyright: reportUnnecessaryTypeIgnoreComment=error
"""Expected errors must remain necessary at the real typestate API."""

from typing import assert_type

from src.application.publication_gate import (
    AwaitingPublication,
    ConfirmedPublication,
    New,
    Stopped,
    allows,
    confirm,
)

pending = AwaitingPublication(7)
confirmed = confirm(pending, 31.0)
assert_type(confirmed, ConfirmedPublication)
assert_type(allows(confirmed, 7, 30.0), bool)

confirm(New(), 31.0)  # pyright: ignore[reportArgumentType]
confirm(Stopped(), 31.0)  # pyright: ignore[reportArgumentType]
confirm(confirmed, 31.0)  # pyright: ignore[reportArgumentType]
allows(pending, 7, 30.0)  # pyright: ignore[reportArgumentType]
allows(Stopped(), 7, 30.0)  # pyright: ignore[reportArgumentType]
