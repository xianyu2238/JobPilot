"""Validate upstream embedding boundaries without any real model calls."""

import json
import math
import time

import httpx
import pytest

from app.core.config import Settings
from app.core.embeddings import EmbeddingClient
from app.core.errors import AppError


def configuration(**values):
    return Settings(_env_file=None, embedding_base_url="https://embedding.example/v1",
        embedding_api_key="synthetic-embedding-key", embedding_model="synthetic-model", embedding_dimensions=2, **values)


def test_batch_order_and_normalization():
    requests = []
    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        return httpx.Response(200, json={"data": [
            {"index": index, "embedding": [index + 3, 4]} for index in reversed(range(len(body["input"])))
        ]})
    client = EmbeddingClient(configuration(embedding_batch_size=2), httpx.MockTransport(respond))
    vectors = client.embed_documents(["first", "second", "third"])
    assert [len(body["input"]) for body in requests] == [2, 1]
    assert "dimensions" not in requests[0]
    assert vectors[0] == pytest.approx([0.6, 0.8])
    assert vectors[1] == pytest.approx([1 / math.sqrt(2), 1 / math.sqrt(2)])
    assert all(math.hypot(*vector) == pytest.approx(1.0) for vector in vectors)


@pytest.mark.parametrize("data", [
    [], [{"index": 0, "embedding": [1]}], [{"index": 0, "embedding": [0, 0]}],
    [{"index": 0, "embedding": [True, 1]}], [{"index": 0, "embedding": ["1", 1]}],
    [{"index": 1, "embedding": [1, 0]}], [{"index": False, "embedding": [1, 0]}],
])
def test_invalid_vectors_are_rejected_without_retry(data):
    calls = []
    def respond(request):
        calls.append(request)
        return httpx.Response(200, json={"data": data})
    client = EmbeddingClient(configuration(), httpx.MockTransport(respond))
    with pytest.raises(AppError) as error:
        client.embed_documents(["synthetic text"])
    assert error.value.code == "EMBEDDING_OUTPUT_INVALID" and len(calls) == 1


def test_nonfinite_values_and_duplicate_indices_fail():
    # Deliberately malformed provider JSON; valid APIs must return finite floats.
    client = EmbeddingClient(configuration(), httpx.MockTransport(lambda request:
        httpx.Response(200, content=b'{"data":[{"index":0,"embedding":[NaN,1]}]}')))
    with pytest.raises(AppError, match="EMBEDDING_OUTPUT_INVALID"):
        client.embed_documents(["synthetic"])
    client.transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"data": [
        {"index": 0, "embedding": [1, 0]}, {"index": 0, "embedding": [0, 1]},
    ]}))
    with pytest.raises(AppError, match="EMBEDDING_OUTPUT_INVALID"):
        client.embed_documents(["first", "second"])


@pytest.mark.parametrize("status,code", [(401, "EMBEDDING_AUTH_FAILED"), (429, "EMBEDDING_RATE_LIMIT"), (400, "EMBEDDING_UPSTREAM_ERROR")])
def test_errors_do_not_expose_provider_body_or_key(status, code):
    client = EmbeddingClient(configuration(), httpx.MockTransport(lambda request: httpx.Response(status, text="private provider content")))
    with pytest.raises(AppError) as error:
        client.embed_documents(["synthetic"])
    assert error.value.code == code
    assert "private provider" not in error.value.message and "synthetic-embedding-key" not in error.value.message


def test_timeout_and_deadline_do_not_resubmit():
    calls = []
    def slow(request):
        calls.append(request)
        raise httpx.ReadTimeout("private transport details")
    client = EmbeddingClient(configuration(), httpx.MockTransport(slow))
    with pytest.raises(AppError, match="EMBEDDING_TIMEOUT"):
        client.embed_documents(["synthetic"])
    assert len(calls) == 1
    with pytest.raises(AppError, match="EMBEDDING_TIMEOUT"):
        client.embed_documents(["synthetic"], deadline=time.monotonic() - 1)
    assert len(calls) == 1


def test_chat_key_requires_opt_in_and_same_endpoint():
    settings = Settings(_env_file=None, embedding_base_url="https://same.example/v1", llm_base_url="https://same.example/v1",
        llm_api_key="private-chat-key", embedding_api_key="", embedding_model="synthetic", embedding_dimensions=2)
    client = EmbeddingClient(settings)
    assert not client.configured()
    settings.embedding_reuse_llm_key = True
    assert client.configured() and client.key_source() == "chat_key_same_endpoint"
    settings.embedding_base_url = "https://different.example/v1"
    assert not client.configured()
    with pytest.raises(AppError, match="EMBEDDING_NOT_CONFIGURED"):
        client.embed_documents(["synthetic"])
    assert "private-chat-key" not in repr(settings)


def test_query_instruction_and_optional_dimensions_are_explicit():
    requests = []
    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1, 0]}]})
    client = EmbeddingClient(configuration(embedding_query_instruction="Retrieve passages.", embedding_send_dimensions=True), httpx.MockTransport(respond))
    client.embed_query("question")
    assert requests[0]["input"] == ["Instruct: Retrieve passages.\nQuery: question"]
    assert requests[0]["dimensions"] == 2


def test_empty_dimensions_config_is_optional(tmp_path):
    file = tmp_path / ".env"
    file.write_text("JOBPILOT_EMBEDDING_DIMENSIONS=\n", encoding="utf-8")
    assert Settings(_env_file=file).embedding_dimensions is None


def test_local_embeddings_do_not_use_cloud_proxy(monkeypatch):
    import app.core.embeddings as module
    actual_client = httpx.Client
    proxies = []
    def tracked(**kwargs):
        proxies.append(kwargs.get("proxy"))
        kwargs["proxy"] = None  # Keep mocked requests off the real proxy transport.
        return actual_client(**kwargs)
    monkeypatch.setattr(module.httpx, "Client", tracked)
    settings = Settings(_env_file=None, embedding_base_url="http://127.0.0.1:11434/v1", embedding_api_key="ollama",
                        embedding_model="local", embedding_dimensions=2, llm_proxy="http://127.0.0.1:9999",
                        embedding_proxy="http://127.0.0.1:8888")
    client = EmbeddingClient(settings, httpx.MockTransport(lambda request: httpx.Response(200, json={"data": [{"index": 0, "embedding": [1, 0]}]})))
    assert client.embed_documents(["local document"]) == [[1.0, 0.0]]
    assert proxies == [None]


@pytest.mark.parametrize("dedicated,expected", [("http://127.0.0.1:8888", "http://127.0.0.1:8888"), ("", "http://127.0.0.1:9999")])
def test_cloud_embeddings_proxy_precedence(monkeypatch, dedicated, expected):
    import app.core.embeddings as module
    actual_client = httpx.Client
    proxies = []
    def tracked(**kwargs):
        proxies.append(kwargs.get("proxy"))
        kwargs["proxy"] = None  # Proxy selection is asserted without network I/O.
        return actual_client(**kwargs)
    monkeypatch.setattr(module.httpx, "Client", tracked)
    client = EmbeddingClient(configuration(embedding_proxy=dedicated, llm_proxy="http://127.0.0.1:9999"),
        httpx.MockTransport(lambda request: httpx.Response(200, json={"data": [{"index": 0, "embedding": [1, 0]}]})))
    assert client.embed_documents(["synthetic document"]) == [[1.0, 0.0]]
    assert proxies == [expected]
