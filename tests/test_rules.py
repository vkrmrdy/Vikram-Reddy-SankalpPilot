from agent.rules import applicable_policy, evaluate_check


def test_applicable_policy_accepts_active_policy():
    assert applicable_policy({"active": "true"})


def test_evaluate_check_matches_required_answer():
    assert evaluate_check({"required_answer": "yes"}, " yes ")
