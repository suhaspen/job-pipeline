"""Keeps the whole test suite offline, and proves it.

Catching the attempt is not enough on its own: most callers in this codebase
fail open, so an exception raised at the socket is swallowed and the test still
passes. Every attempt is therefore recorded, and the test fails at teardown
whether or not anything handled the error.

Covers this process and its threads. A subprocess has its own sockets and is
not covered.
"""

from __future__ import annotations

import socket

import pytest

pytest_plugins = ["pytester"]


class NetworkBlocked(RuntimeError):
    """A test tried to use the network."""


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    attempts: list[str] = []

    def blocked(what: str):
        def refuse(*args, **kwargs):
            attempts.append(f"{what}{args!r}")
            raise NetworkBlocked(f"test attempted {what}{args!r}")

        return refuse

    def guard_method(name: str):
        original = getattr(socket.socket, name)
        refuse = blocked(f"socket.{name}")

        def guarded(self, *args, **kwargs):
            # Unix sockets stay on this machine. Loopback does not get a pass:
            # with a proxy configured, that is where outbound traffic goes.
            if self.family == getattr(socket, "AF_UNIX", None):
                return original(self, *args, **kwargs)
            return refuse(*args, **kwargs)

        monkeypatch.setattr(socket.socket, name, guarded)

    for name in ("connect", "connect_ex", "sendto"):
        guard_method(name)
    for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex"):
        monkeypatch.setattr(socket, name, blocked(f"socket.{name}"))

    yield
    assert not attempts, (
        f"test opened a network connection {len(attempts)} time(s), first: "
        f"{attempts[0]}. Stub the caller instead."
    )


@pytest.fixture(autouse=True)
def _links_unreachable(monkeypatch):
    """Default link check for tests that call `run()` without stubbing it.

    `unreachable` is what those tests already got, from a real request to a
    host that does not resolve. A test that cares about link status sets its
    own `jobpipe.runner.check_link`, which replaces this one.
    """
    from jobpipe.linkcheck import LinkResult, LinkStatus

    monkeypatch.setattr(
        "jobpipe.runner.check_link",
        lambda url, **kwargs: LinkResult(LinkStatus.UNREACHABLE, None, None, "offline test"),
    )
