from agent.tools import lookup_policy


def test_lookup_policy_returns_none_for_unknown_id():
    assert lookup_policy("__unknown__") is None
