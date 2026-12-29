"""Exercise the production acquisition and publication stages directly."""

from typing import assert_never

from src.monitor import MonitorDaemon, PollResult
from src.sampler_handoff import Invalid, Missing, Valid


def poll_once(daemon: MonitorDaemon) -> PollResult:
    item = daemon._acquire()
    if isinstance(item, Valid):
        return daemon._publish(item)
    if isinstance(item, (Invalid, Missing)):
        raise item.error
    assert_never(item)


def run_poll_iteration(daemon: MonitorDaemon) -> tuple[bool, bool]:
    return daemon._process_acquisition(daemon._acquire())
