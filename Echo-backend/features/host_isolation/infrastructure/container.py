from __future__ import annotations

from functools import lru_cache

from features.host_isolation.application.broker import AuthorizationBroker
from features.host_isolation.domain.policy import parse_account_scopes


@lru_cache(maxsize=8)
def get_host_isolation_broker(allowed_root: str, account_scopes_json: str = "") -> AuthorizationBroker:
    # Windows-only worker is imported lazily so Linux backends can start and
    # serve every other route without the Windows runtime module.
    from features.host_isolation.infrastructure.appcontainer import AppContainerFileWorker

    return AuthorizationBroker(
        allowed_root,
        AppContainerFileWorker(timeout_seconds=30.0),
        account_scopes=parse_account_scopes(account_scopes_json),
    )


def reset_host_isolation_for_tests() -> None:
    get_host_isolation_broker.cache_clear()
