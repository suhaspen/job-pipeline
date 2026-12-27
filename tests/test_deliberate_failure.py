"""Temporary: shows that a failing test turns the check red. Reverted next."""


def test_deliberate_failure():
    assert False, "deliberate failure"
