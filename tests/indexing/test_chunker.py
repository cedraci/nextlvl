from nextlvl.indexing.chunker import chunk_text


def test_chunk_text_returns_single_chunk_for_short_text():
    chunks = chunk_text("Hello world.", chunk_size=1000, overlap=150)

    assert len(chunks) == 1
    assert chunks[0].index == 0
    assert chunks[0].content == "Hello world."


def test_chunk_text_returns_empty_list_for_blank_text():
    assert chunk_text("   ") == []


def test_chunk_text_splits_on_paragraph_boundaries_when_exceeding_chunk_size():
    text = "\n\n".join(
        ["Paragraph one is here.", "Paragraph two is here.", "Paragraph three is here."]
    )

    chunks = chunk_text(text, chunk_size=40, overlap=0)

    assert len(chunks) > 1
    combined = " ".join(c.content for c in chunks)
    assert "Paragraph one" in combined
    assert "Paragraph two" in combined
    assert "Paragraph three" in combined
    for c in chunks:
        assert len(c.content) <= 40


def test_chunk_text_includes_overlap_between_consecutive_chunks():
    text = "\n\n".join(["A" * 30, "B" * 30, "C" * 30])

    chunks = chunk_text(text, chunk_size=35, overlap=10)

    assert len(chunks) >= 2
    tail = chunks[0].content[-10:]
    assert chunks[1].content.startswith(tail)
    for c in chunks:
        assert len(c.content) <= 35


def test_chunk_text_hard_splits_an_oversized_non_first_paragraph():
    text = "\n\n".join(["A" * 20, "B" * 300, "C" * 20])

    chunks = chunk_text(text, chunk_size=40, overlap=10)

    assert len(chunks) > 1
    for c in chunks:
        assert len(c.content) <= 40
    assert chunks[0].content == "A" * 20
    assert chunks[-1].content == "C" * 20
    assert any(c.content == "B" * 40 for c in chunks)


def test_chunk_text_hard_splits_a_single_paragraph_longer_than_chunk_size():
    text = "X" * 100

    chunks = chunk_text(text, chunk_size=40, overlap=10)

    assert len(chunks) > 1
    for c in chunks:
        assert len(c.content) <= 40
    assert "".join(c.content[:30] for c in chunks).count("X") > 0


def test_chunk_text_indexes_are_sequential_from_zero():
    text = "\n\n".join(["Para one.", "Para two.", "Para three."])

    chunks = chunk_text(text, chunk_size=15, overlap=0)

    assert [c.index for c in chunks] == list(range(len(chunks)))
