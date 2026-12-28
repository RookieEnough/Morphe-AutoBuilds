"""Offline tests: FlareSolverr retries and the fallbacks that depend on them.

FlareSolverr frequently answers HTTP 500 under load. APKMirror is the only
source for some apps (Meta's exact Facebook upload) and reaches it only through
FlareSolverr, so a single failed solve must not lose the app.

Run with: python tests/test_flaresolverr.py
"""

import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from src import flaresolverr  # noqa: E402


def test_solve_retries_and_succeeds():
    calls = []

    def fake_once(url, timeout):
        calls.append(url)
        return {"html": "<html>ok</html>"} if len(calls) >= 2 else None

    with mock.patch.object(flaresolverr, "_is_available", lambda: True), \
         mock.patch.object(flaresolverr, "_solve_once", fake_once), \
         mock.patch.object(flaresolverr.time, "sleep", lambda *_: None):
        result = flaresolverr.solve("https://example.test/page")

    assert result and result["html"] == "<html>ok</html>"
    assert len(calls) == 2, "a failed solve must be retried"


def test_solve_gives_up_after_the_configured_attempts():
    calls = []

    def always_fail(url, timeout):
        calls.append(url)
        return None

    with mock.patch.object(flaresolverr, "_is_available", lambda: True), \
         mock.patch.object(flaresolverr, "_solve_once", always_fail), \
         mock.patch.object(flaresolverr.time, "sleep", lambda *_: None):
        assert flaresolverr.solve("https://example.test/page", attempts=3) is None
    assert len(calls) == 3


def test_unavailable_service_is_not_retried():
    calls = []

    def fake_once(url, timeout):
        calls.append(url)
        return None

    with mock.patch.object(flaresolverr, "_is_available", lambda: False), \
         mock.patch.object(flaresolverr, "_solve_once", fake_once):
        assert flaresolverr.solve("https://example.test/page") is None
    assert calls == [], "no point sleeping when the service is simply absent"


def test_circuit_breaker_stops_repeated_failed_solves():
    flaresolverr._reset_circuit_breaker()
    calls = []

    def always_fail(url, timeout):
        calls.append(url)
        return None

    with mock.patch.object(flaresolverr, "_is_available", lambda: True), \
         mock.patch.object(flaresolverr, "_solve_once", always_fail), \
         mock.patch.object(flaresolverr.time, "sleep", lambda *_: None):
        assert flaresolverr.solve("https://example.test/one") is None
        assert len(calls) == 2
        assert flaresolverr.solve("https://example.test/two") is None
    assert len(calls) == 2, "the second URL must short-circuit while the breaker is open"
    flaresolverr._reset_circuit_breaker()


def test_get_with_bypass_returns_a_response_like_object():
    solved = {"html": "<html>page</html>", "cookies": {"cf": "1"}, "url": "https://x.test/"}

    def fake_solve(url, timeout=60, attempts=3):
        return solved

    with mock.patch.object(flaresolverr, "solve", fake_solve):
        response = flaresolverr.get_with_bypass("https://x.test/")
    assert response is not None
    assert response.status_code == 200
    assert response.text == "<html>page</html>"
    assert response.cookies == {"cf": "1"}


def main():
    tests = [
        value
        for name, value in sorted(globals().items())
        if name.startswith("test_") and callable(value)
    ]
    for test in tests:
        flaresolverr._reset_circuit_breaker()
        test()
        print(f"ok  {test.__name__}")
    print(f"\n{len(tests)} tests passed")


if __name__ == "__main__":
    main()
