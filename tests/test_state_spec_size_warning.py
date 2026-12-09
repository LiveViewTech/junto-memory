"""_state_spec_size_warning: advisory for oversized state:* specs
(interface:state-spec-write-guard-v0, size advisory)."""

from shared_memory.config import MAX_CONTENT_SIZE, STATE_SPEC_WARN_CHARS
from shared_memory.tools.specs import _state_spec_size_warning


def test_under_threshold_is_silent():
    assert _state_spec_size_warning("x" * STATE_SPEC_WARN_CHARS) is None


def test_over_threshold_warns_with_cap_distance():
    body = "x" * (STATE_SPEC_WARN_CHARS + 1)
    w = _state_spec_size_warning(body)
    assert w["chars"] == STATE_SPEC_WARN_CHARS + 1
    assert w["threshold_chars"] == STATE_SPEC_WARN_CHARS
    assert w["bytes_to_hard_cap"] == MAX_CONTENT_SIZE - len(body)
    assert "force=True" in w["note"]


def test_cap_distance_counts_utf8_bytes_not_chars():
    body = "é" * (STATE_SPEC_WARN_CHARS + 1)  # 2 bytes each
    w = _state_spec_size_warning(body)
    assert w["bytes_to_hard_cap"] == MAX_CONTENT_SIZE - 2 * len(body)
