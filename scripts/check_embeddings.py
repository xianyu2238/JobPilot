"""Opt-in real embedding check on three synthetic strings, never on PDF content."""

import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import Settings
from app.core.embeddings import EmbeddingClient
from app.core.errors import AppError


def main():
    settings = Settings()
    client = EmbeddingClient(settings)
    try:
        documents = client.embed_documents([
            "RAG通过检索知识库中的相关文档，为语言模型回答提供依据。",
            "制作面包需要面粉、酵母和水，发酵后放入烤箱。",
        ])
        query = client.embed_query("检索增强生成如何利用知识库回答问题？")
        similarities = [sum(left * right for left, right in zip(query, document)) for document in documents]
        passed = similarities[0] > similarities[1]
        print(json.dumps({"model": settings.embedding_model, "dimensions": len(query), "key_source": client.key_source(),
            "synthetic_documents": 2, "synthetic_queries": 1,
            "similarities": [round(value, 6) for value in similarities], "semantic_smoke_test_passed": passed}, ensure_ascii=True, indent=2))
        print("Synthetic connectivity check only; not a corpus retrieval quality evaluation. No PDF data or database rows processed.")
        return 0 if passed else 2
    except AppError as exc:
        print(exc.code + ": " + exc.message)
        return 1


if __name__ == "__main__":
    sys.exit(main())
