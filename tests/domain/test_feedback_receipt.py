import pytest

from src.domain.feedback_receipt import IR_FIELD, ir_update_cutoff


def test_ir_cutoff_only_consumes_ir_evidence_and_canonicalizes_time():
    assert ir_update_cutoff({"changes": {"other": {}}, "evidence_at": "bad"}) is None
    assert (
        ir_update_cutoff({"changes": {IR_FIELD: {}}, "evidence_at": "2026-01-01T01:00:00.5+01:00"})
        == "2026-01-01T00:00:00Z"
    )
    with pytest.raises(ValueError, match="evidence timestamp"):
        ir_update_cutoff({"changes": {IR_FIELD: {}}})
