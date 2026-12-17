from __future__ import annotations

from functools import lru_cache

from features.host_isolation.application.broker import AuthorizationBroker
from features.host_isolation.domain.policy import parse_account_scopes


@lru_cache(maxsize=8)
def get_host_isolation_broker(
    allowed_root: str,
    account_scopes_json: str = "",
    write_scopes_json: str = "",
) -> AuthorizationBroker:
    # Windows-only worker is imported lazily so Linux backends can start and
    # serve every other route without the Windows runtime module.
    from features.host_isolation.infrastructure.appcontainer import AppContainerFileWorker

    worker = AppContainerFileWorker(timeout_seconds=30.0)
    return AuthorizationBroker(
        allowed_root,
        worker,
        account_scopes=parse_account_scopes(account_scopes_json),
        write_scopes=parse_account_scopes(write_scopes_json),
        command_worker=worker,
    )


def reset_host_isolation_for_tests() -> None:
    get_host_isolation_broker.cache_clear()
