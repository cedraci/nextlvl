from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    database_url: str
    graph_tenant_id: str
    graph_client_id: str
    graph_client_secret: str
    custodian_mailbox: str
    ops_alert_email: str

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            database_url=_require_env("DATABASE_URL"),
            graph_tenant_id=_require_env("GRAPH_TENANT_ID"),
            graph_client_id=_require_env("GRAPH_CLIENT_ID"),
            graph_client_secret=_require_env("GRAPH_CLIENT_SECRET"),
            custodian_mailbox=_require_env("CUSTODIAN_MAILBOX"),
            ops_alert_email=_require_env("OPS_ALERT_EMAIL"),
        )


def _require_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value
