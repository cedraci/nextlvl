from nextlvl.agent.client_matcher import match_client_by_email
from nextlvl.db.models import Client


def test_match_client_by_email_finds_exact_match(db_session):
    db_session.add(Client(custodian_client_id="C1", display_name="Jane Doe", email="jane@client.com"))
    db_session.commit()

    result = match_client_by_email(db_session, "jane@client.com")

    assert result is not None
    assert result.display_name == "Jane Doe"


def test_match_client_by_email_is_case_insensitive(db_session):
    db_session.add(Client(custodian_client_id="C1", display_name="Jane Doe", email="Jane@Client.com"))
    db_session.commit()

    result = match_client_by_email(db_session, "jane@client.com")

    assert result is not None
    assert result.display_name == "Jane Doe"


def test_match_client_by_email_returns_none_when_no_match(db_session):
    db_session.add(Client(custodian_client_id="C1", display_name="Jane Doe", email="jane@client.com"))
    db_session.commit()

    result = match_client_by_email(db_session, "unknown@company.com")

    assert result is None


def test_match_client_by_email_handles_clients_with_no_email_on_file(db_session):
    db_session.add(Client(custodian_client_id="C1", display_name="No Email Client", email=None))
    db_session.commit()

    result = match_client_by_email(db_session, "")

    assert result is None
