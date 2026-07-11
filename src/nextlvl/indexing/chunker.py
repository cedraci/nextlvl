from __future__ import annotations

from dataclasses import dataclass

DEFAULT_CHUNK_SIZE = 1000
DEFAULT_OVERLAP = 150


@dataclass(frozen=True)
class Chunk:
    index: int
    content: str


def chunk_text(
    text: str, *, chunk_size: int = DEFAULT_CHUNK_SIZE, overlap: int = DEFAULT_OVERLAP
) -> list[Chunk]:
    if not text.strip():
        return []

    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]

    chunks: list[str] = []
    current = ""
    for para in paragraphs:
        candidate = f"{current}\n\n{para}" if current else para

        if len(candidate) <= chunk_size:
            current = candidate
            continue

        if current:
            chunks.append(current)
            overlap_text = current[-overlap:] if overlap > 0 else ""
            pending = f"{overlap_text}\n\n{para}".strip() if overlap_text else para
        else:
            pending = para

        if len(pending) <= chunk_size:
            current = pending
        else:
            step = max(chunk_size - overlap, 1)
            for start in range(0, len(pending), step):
                chunks.append(pending[start : start + chunk_size])
            current = ""

    if current:
        chunks.append(current)

    return [Chunk(index=i, content=c) for i, c in enumerate(chunks)]
