"""The offline guard has to fail tests, not just refuse connections."""

from __future__ import annotations

from pathlib import Path

import pytest

ROOT_CONFTEST = Path(__file__).resolve().parents[1] / "conftest.py"


@pytest.mark.parametrize(
    "attempt",
    [
        "socket.create_connection(('example.invalid', 443))",
        "socket.socket().connect(('127.0.0.1', 9))",
        "requests.get('https://example.invalid', timeout=1)",
        "run_in_thread(lambda: socket.socket().connect(('127.0.0.1', 9)))",
    ],
)
def test_a_swallowed_connection_attempt_still_fails(pytester, attempt):
    pytester.makeconftest(ROOT_CONFTEST.read_text(encoding="utf-8"))
    pytester.makepyfile(
        f"""
        import socket
        from concurrent.futures import ThreadPoolExecutor

        import requests

        def run_in_thread(fn):
            with ThreadPoolExecutor(1) as pool:
                pool.submit(fn).result()

        def test_swallows():
            try:
                {attempt}
            except Exception:
                pass
        """
    )
    result = pytester.runpytest_inprocess()
    # The test body passes; the guard's teardown is what turns it red.
    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines(["*test opened a network connection*"])


def test_a_test_that_stays_offline_passes(pytester):
    pytester.makeconftest(ROOT_CONFTEST.read_text(encoding="utf-8"))
    pytester.makepyfile("def test_fine(): assert True")
    pytester.runpytest_inprocess().assert_outcomes(passed=1)
