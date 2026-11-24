from agent.data import policy_data


def lookup_policy(policy_id: str) -> dict | None:
    """Tool wrapper for policy lookups."""
    return policy_data.get_policy(policy_id)


def lookup_check(check_id: str) -> dict | None:
    """Tool wrapper for check lookups."""
    return policy_data.get_check(check_id)
