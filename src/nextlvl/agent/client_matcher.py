from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.exc import MultipleResultsFound
from sqlalchemy.orm import Session

from nextlvl.db.models import Client


def match_client_by_email(session: Session, sender_email: str) -> Client | None:
    if not sender_email:
        return None

    stmt = select(Client).where(func.lower(Client.email) == sender_email.lower())
    try:
        return session.execute(stmt).scalar_one_or_none()
    except MultipleResultsFound:
        # Client.email has no uniqueness constraint. Two clients sharing an
        # address (a data-entry duplicate, a shared household contact) must
        # not resolve to an arbitrary guess -- treat it the same as "no
        # confident match" so the caller falls back to asking a human to
        # confirm, rather than silently disclosing one client's data based
        # on a coin flip between two ambiguous rows.
        return None
