"""Keep third-party workflow actions pinned to immutable commits."""

import re
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"


def unpinned_actions(content: str) -> list[str]:
    refs = re.findall(r"^\s*(?:-\s*)?uses:\s*([^\s#]+)", content, re.MULTILINE)
    return [ref for ref in refs if not re.fullmatch(r"[^@]+@[0-9a-f]{40}", ref)]


def test_workflow_actions_are_pinned() -> None:
    workflows = list(WORKFLOWS.glob("*.yml")) + list(WORKFLOWS.glob("*.yaml"))
    assert workflows
    for workflow in workflows:
        assert not unpinned_actions(workflow.read_text()), workflow


def test_unpinned_action_is_rejected() -> None:
    assert unpinned_actions("steps:\n  - uses: actions/checkout@v7\n") == ["actions/checkout@v7"]
