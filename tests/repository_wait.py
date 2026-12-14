"""Wait for the storage worker in deterministic integration tests."""

import time


def wait_idle(repository, timeout: float, *, ready: bool = True) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with repository._queue.all_tasks_done:
            idle = not repository._queue.unfinished_tasks
        if idle and (not ready or repository.learning_allowed):
            return True
        time.sleep(0.01)
    return False
