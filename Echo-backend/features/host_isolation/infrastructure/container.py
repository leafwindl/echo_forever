from __future__ import annotations

from functools import lru_cache

from features.host_isolation.application.broker import AuthorizationBroker
from features.host_isolation.infrastructure.appcontainer import AppContainerFileWorker


@lru_cache(maxsize=4)
def get_host_isolation_broker(allowed_root: str) -> AuthorizationBroker:
    return AuthorizationBroker(allowed_root, AppContainerFileWorker(timeout_seconds=30.0))


def reset_host_isolation_for_tests() -> None:
    get_host_isolation_broker.cache_clear()
