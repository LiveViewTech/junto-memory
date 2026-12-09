"""message_access_error: the by-id message read is an ADDRESSEE check, and its
error names both identities so a mis-registered agent can tell (superseded
learning_cee188d6fe66d244 taught the fleet it was admin-only)."""

from shared_memory.tools.messaging import message_access_error


def test_own_message_allowed():
    assert message_access_error({"to_instance": "importer", "to_project": "accounting"},
                                "importer", "accounting") is None


def test_broadcast_allowed():
    assert message_access_error({"to_instance": "*", "to_project": "accounting"},
                                "ledger", "accounting") is None


def test_wrong_instance_names_both_identities():
    err = message_access_error({"to_instance": "madrox", "to_project": "cerebro"}, "unknown", "cerebro")
    assert err.startswith("Permission denied. Only admins/coordinators")
    assert "You are unknown@cerebro" in err and "addressed to madrox@cerebro" in err
    assert "re-run memory_start_session" in err


def test_wrong_project_names_both_identities():
    err = message_access_error({"to_instance": "coordinator", "to_project": "nimbus"},
                               "coordinator", "accounting")
    assert err.startswith("Permission denied. Message belongs to a different project.")
    assert "coordinator@accounting" in err and "coordinator@nimbus" in err
