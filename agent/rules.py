def applicable_policy(policy: dict | None) -> bool:
    return bool(policy and policy.get("active", "").lower() in {"true", "yes", "1"})


def evaluate_check(check: dict | None, answer: str) -> bool:
    if not check:
        return False
    required = check.get("required_answer", "")
    return bool(required) and answer.strip().lower() == required.strip().lower()
