"""Shared keyword ranking and reciprocal rank fusion for knowledge retrieval."""

from collections import Counter
import math
import re

from sqlalchemy import select

from app.models.knowledge import KnowledgeChunk, KnowledgeDocument


CANDIDATES = 24
FUSION_K = 60
RERANK_INPUT = 16
TOKEN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+|[a-z0-9][a-z0-9+#._-]*")


def tokens(text):
    for word in TOKEN.findall(text.casefold()):
        if "\u3400" <= word[0] <= "\u9fff" and len(word) > 1:
            yield from (word[i:i + 2] for i in range(len(word) - 1))
        else:
            yield word


def bm25(rows, query, limit=CANDIDATES):
    """Rank matching chunks using corpus-wide document frequency and mean length."""
    terms = set(tokens(query))
    matches, frequencies, total_length, corpus_size = [], Counter(), 0, 0
    for chunk_id, path, content in rows:
        counts = Counter(tokens(" ".join([*path, content])))
        length = sum(counts.values())
        corpus_size += 1
        total_length += length
        hits = {term: counts[term] for term in sorted(terms & counts.keys())}
        if hits:
            frequencies.update(hits.keys())
            matches.append((chunk_id, length, hits))
    if not matches:
        return []
    average = total_length / corpus_size
    inverse = {term: math.log1p((corpus_size - df + 0.5) / (df + 0.5)) for term, df in frequencies.items()}
    scores = []
    for chunk_id, length, hits in matches:
        norm = 1.2 * (0.25 + 0.75 * length / average)
        score = sum(inverse[term] * count * 2.2 / (count + norm) for term, count in hits.items())
        scores.append((score, chunk_id))
    return [chunk_id for _, chunk_id in sorted(scores, key=lambda row: (-row[0], row[1]))[:limit]]


def reciprocal_rank_fusion(*rankings):
    scores = Counter()
    for ranking in rankings:
        for rank, key in enumerate(dict.fromkeys(ranking), 1):
            scores[key] += 1 / (FUSION_K + rank)
    return sorted(scores, key=lambda key: (-scores[key], key))


def keyword_corpus(filters):
    chunk, document = KnowledgeChunk, KnowledgeDocument
    return (
        select(chunk.id, chunk.section_path, chunk.content)
        .join(document, document.id == chunk.document_id)
        .where(*filters, chunk.chunk_type != "parent")
    )
