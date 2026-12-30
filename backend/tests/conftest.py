import socket

import pytest

from app import sanitizer


@pytest.fixture
def sample_public_dns(monkeypatch):
    """In-memory examples must not depend on local split DNS. Keep checks on every hop."""
    original = socket.getaddrinfo

    def resolve(host, port, *args, **kwargs):
        if host in {"example.com", "www.dailymotion.com", "cdn.dailymotion.com"}:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
        return original(host, port, *args, **kwargs)

    monkeypatch.setattr(sanitizer, "_DNS_OK_CACHE", {})
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
