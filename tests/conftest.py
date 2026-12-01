"""Test-wide guard: any attempt to open a network connection fails the test."""

from __future__ import annotations

import socket

import pytest


class NetworkAccessError(AssertionError):
    pass


def _blocked(*args, **kwargs):
    raise NetworkAccessError(f"network access attempted in a test: {args!r}")


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket.socket, "connect_ex", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(socket, "getaddrinfo", _blocked)
    monkeypatch.setattr(socket, "gethostbyname", _blocked)
    yield
