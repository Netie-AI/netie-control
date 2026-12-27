"""Shared reads must not leak between tests. Each test mocks its own sources."""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from netie_control import sources

LOOPBACK_CLIENT = ("127.0.0.1", 50000)

# Starlette defaults client=('testclient', 50000), which is not loopback.
# Patch at import time so module-scoped TestClient fixtures see 127.0.0.1.
_ORIG_TESTCLIENT_INIT = TestClient.__init__


def _loopback_testclient_init(self, *args, **kwargs):
    kwargs.setdefault("client", LOOPBACK_CLIENT)
    _ORIG_TESTCLIENT_INIT(self, *args, **kwargs)


TestClient.__init__ = _loopback_testclient_init  # type: ignore[method-assign]


@pytest.fixture(autouse=True)
def _fresh_shared_reads():
    sources.clear_shared_reads()
    yield
    sources.clear_shared_reads()
