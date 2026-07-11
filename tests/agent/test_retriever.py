from datetime import date

from sqlalchemy import select

from nextlvl.agent.retriever import fetch_latest_holdings, holdings_to_dicts, search_content
from nextlvl.db.models import Account, Client, Document, DocumentChunk, HoldingsSnapshot


class _FakeEmbedder:
    def __init__(self, vector):
        self._vector = vector

    def embed_batch(self, texts):
        return [self._vector for _ in texts]


def _seed_client_with_accounts(db_session):
    client = Client(custodian_client_id="C1", display_name="Jane Doe", email="jane@client.com")
    db_session.add(client)
    db_session.flush()

    account = Account(client_id=client.client_id, custodian_account_id="A1", account_name="Main", currency="USD")
    db_session.add(account)
    db_session.flush()
    return client, account


def test_fetch_latest_holdings_returns_only_most_recent_date_per_account(db_session):
    client, account = _seed_client_with_accounts(db_session)

    db_session.add_all(
        [
            HoldingsSnapshot(
                account_id=account.account_id, as_of_date=date(2026, 7, 1), instrument_id="I1",
                instrument_name="Old Position", quantity=10, price=100, market_value=1000, currency="USD",
            ),
            HoldingsSnapshot(
                account_id=account.account_id, as_of_date=date(2026, 7, 10), instrument_id="I1",
                instrument_name="New Position", quantity=20, price=110, market_value=2200, currency="USD",
            ),
        ]
    )
    db_session.commit()

    result = fetch_latest_holdings(db_session, client.client_id)

    assert len(result) == 1
    assert result[0].instrument_name == "New Position"


def test_fetch_latest_holdings_returns_each_accounts_own_latest_date(db_session):
    client = Client(custodian_client_id="C1", display_name="Jane Doe", email="jane@client.com")
    db_session.add(client)
    db_session.flush()

    account_a = Account(client_id=client.client_id, custodian_account_id="A1", account_name="A", currency="USD")
    account_b = Account(client_id=client.client_id, custodian_account_id="A2", account_name="B", currency="USD")
    db_session.add_all([account_a, account_b])
    db_session.flush()

    db_session.add_all(
        [
            # Account A was last ingested on 2026-07-01; account B on 2026-07-10.
            # A client-wide global max (2026-07-10) would incorrectly drop
            # account A's row entirely, since it has no snapshot on that date.
            HoldingsSnapshot(
                account_id=account_a.account_id, as_of_date=date(2026, 6, 20), instrument_id="I1",
                instrument_name="A Old", quantity=1, price=100, market_value=100, currency="USD",
            ),
            HoldingsSnapshot(
                account_id=account_a.account_id, as_of_date=date(2026, 7, 1), instrument_id="I1",
                instrument_name="A New", quantity=2, price=100, market_value=200, currency="USD",
            ),
            HoldingsSnapshot(
                account_id=account_b.account_id, as_of_date=date(2026, 7, 10), instrument_id="I2",
                instrument_name="B New", quantity=3, price=100, market_value=300, currency="USD",
            ),
        ]
    )
    db_session.commit()

    result = fetch_latest_holdings(db_session, client.client_id)

    names_by_account = {r.account_id: r.instrument_name for r in result}
    assert names_by_account == {account_a.account_id: "A New", account_b.account_id: "B New"}


def test_fetch_latest_holdings_returns_empty_list_for_client_with_no_holdings(db_session):
    client, _account = _seed_client_with_accounts(db_session)

    result = fetch_latest_holdings(db_session, client.client_id)

    assert result == []


def test_holdings_to_dicts_serializes_expected_fields(db_session):
    client, account = _seed_client_with_accounts(db_session)
    db_session.add(
        HoldingsSnapshot(
            account_id=account.account_id, as_of_date=date(2026, 7, 10), instrument_id="I1",
            instrument_name="Acme Corp", quantity=5, price=200, market_value=1000, currency="USD",
        )
    )
    db_session.commit()

    snapshots = fetch_latest_holdings(db_session, client.client_id)
    result = holdings_to_dicts(snapshots)

    assert result == [
        {
            "account_id": account.account_id,
            "as_of_date": "2026-07-10",
            "instrument_id": "I1",
            "instrument_name": "Acme Corp",
            "quantity": 5.0,
            "price": 200.0,
            "market_value": 1000.0,
            "currency": "USD",
        }
    ]


def test_search_content_ranks_matching_chunk_first(db_session):
    doc = Document(source_type="sharepoint_file", source_item_id="file-1", source_owner="site-1", content_hash="h1")
    db_session.add(doc)
    db_session.flush()

    db_session.add_all(
        [
            DocumentChunk(document_id=doc.id, chunk_index=0, content="mandate management fee is 1.5% per annum", embedding=[0.9] * 1024),
            DocumentChunk(document_id=doc.id, chunk_index=1, content="unrelated content about office holidays", embedding=[0.1] * 1024),
        ]
    )
    db_session.commit()

    embedder = _FakeEmbedder([0.9] * 1024)
    result = search_content(db_session, embedder, "what is the management fee", top_k=5)

    assert len(result) == 2
    assert "management fee" in result[0].content


def test_search_content_vector_similarity_alone_determines_ranking(db_session):
    # Both chunks have IDENTICAL text content, so ts_rank_cd is equal for
    # both -- if this test's ranking assertion passed, it could only be the
    # vector-similarity term doing the work. The two embeddings are
    # orthogonal to each other (not scalar multiples), so cosine similarity
    # genuinely differs between them, unlike [0.9]*1024 vs [0.1]*1024 (which
    # are collinear and therefore have IDENTICAL cosine similarity to any
    # query -- a false positive that this test replaces/supplements).
    doc = Document(source_type="sharepoint_file", source_item_id="file-3", source_owner="site-1", content_hash="h3")
    db_session.add(doc)
    db_session.flush()

    query_embedding = [1.0] + [0.0] * 1023
    close_embedding = [1.0] + [0.0] * 1023  # identical direction to the query -> cosine similarity 1
    far_embedding = [0.0, 1.0] + [0.0] * 1022  # orthogonal to the query -> cosine similarity 0

    db_session.add_all(
        [
            DocumentChunk(document_id=doc.id, chunk_index=0, content="identical shared text", embedding=close_embedding),
            DocumentChunk(document_id=doc.id, chunk_index=1, content="identical shared text", embedding=far_embedding),
        ]
    )
    db_session.commit()

    embedder = _FakeEmbedder(query_embedding)
    result = search_content(db_session, embedder, "identical shared text", top_k=5)

    assert len(result) == 2
    stored_embeddings = db_session.execute(
        select(DocumentChunk).where(DocumentChunk.id == result[0].chunk_id)
    ).scalar_one().embedding
    assert list(stored_embeddings) == close_embedding


def test_search_content_excludes_soft_deleted_documents(db_session):
    doc = Document(
        source_type="sharepoint_file", source_item_id="file-2", source_owner="site-1", content_hash="h2",
    )
    db_session.add(doc)
    db_session.flush()
    db_session.add(
        DocumentChunk(document_id=doc.id, chunk_index=0, content="deleted document content", embedding=[0.9] * 1024)
    )
    db_session.commit()

    from datetime import datetime, timezone
    doc.deleted_at = datetime.now(timezone.utc)
    db_session.commit()

    embedder = _FakeEmbedder([0.9] * 1024)
    result = search_content(db_session, embedder, "deleted document content", top_k=5)

    assert result == []


def test_search_content_returns_empty_list_when_index_is_empty(db_session):
    embedder = _FakeEmbedder([0.5] * 1024)

    result = search_content(db_session, embedder, "anything", top_k=5)

    assert result == []
