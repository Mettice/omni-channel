"""
Keeps every test on this computer, even when .env holds real keys.

1. The keys of outside services are blanked before retell.config reads .env (it never
   replaces a variable that is already set).
2. Connecting anywhere else is refused, and fails the test that tried. Refusing isn't enough:
   much of our code logs a connection error and carries on, so the test would still pass.

Loaded by `python -m unittest tests.test_x`, and by test_00_offline.py when all tests run.
"""
import os
import socket
import unittest

SERVICES = ("SUPABASE_URL", "SUPABASE_KEY", "SUPABASE_SERVICE_ROLE_KEY", "OPENAI_API_KEY",
            "RETELL_API_KEY", "SLACK_WEBHOOK_URL")
for _name in SERVICES:
    os.environ[_name] = ""

_attempts: list[str] = []
_lookup, _connect, _run = socket.getaddrinfo, socket.socket.connect, unittest.TestCase.run


def _check(host) -> None:
    host = host.decode() if isinstance(host, bytes) else host
    if host and host not in ("localhost", "::1", "0.0.0.0") and not host.startswith("127."):
        _attempts.append(host)
        raise ConnectionRefusedError(f"tests may not connect to {host}")


def _guarded_lookup(host, *args, **kwargs):
    _check(host)
    return _lookup(host, *args, **kwargs)


def _guarded_connect(sock, address):
    if isinstance(address, tuple):
        _check(address[0])
    return _connect(sock, address)


def _guarded_run(test, result=None):
    before = len(_attempts)

    def stayed_here():
        outside = _attempts[before:]
        del _attempts[before:]
        test.assertEqual(outside, [], "this test tried to leave this computer")

    test.addCleanup(stayed_here)  # added first, so it runs last
    return _run(test, result)


socket.getaddrinfo, socket.socket.connect = _guarded_lookup, _guarded_connect
unittest.TestCase.run = _guarded_run
