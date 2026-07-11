from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from nextlvl.db.models import Client


def match_client_by_email(session: Session, sender_email: str) -> Client | None:
    if not sender_email:
        return None

    stmt = select(Client).where(func.lower(Client.email) == sender_email.lower())
    return session.execute(stmt).scalar_one_or_none()
