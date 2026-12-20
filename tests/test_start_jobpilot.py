"""Local Embedding is ready before the two JobPilot web services launch."""

from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from app.core.errors import AppError
from scripts import start_jobpilot


@pytest.fixture
def local_settings(settings):
    settings.embedding_base_url = "http://127.0.0.1:11435/v1"
    settings.embedding_model = "bge-m3"
    settings.embedding_dimensions = 1024
    settings.embedding_api_key = "ollama"
    return settings


@pytest.mark.parametrize("running", [False, True])
def test_local_embeddings_start_only_when_port_unavailable(local_settings, monkeypatch, running):
    launches, queries = [], []

    def connection(address, timeout):
        assert address == ("127.0.0.1", 11435)
        if not running:
            raise ConnectionRefusedError()
        return nullcontext()

    def launch(command):
        launches.append(command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(start_jobpilot.socket, "create_connection", connection)
    monkeypatch.setattr(start_jobpilot.subprocess, "run", launch)
    monkeypatch.setattr(start_jobpilot.EmbeddingClient, "embed_query", lambda self, query: queries.append(query))
    start_jobpilot.ensure_local_embeddings(local_settings)
    assert len(queries) == 1
    assert len(launches) == (0 if running else 1)
    if launches:
        assert launches[0][-2:] == ["-Port", "11435"]
        assert any(item.endswith("start_local_embeddings.ps1") for item in launches[0])


def test_remote_embedding_is_not_started(local_settings, monkeypatch):
    local_settings.embedding_base_url = "https://embedding.example/v1"

    def unexpected(*args, **kwargs):
        pytest.fail("Remote embedding configuration must not trigger local startup.")

    monkeypatch.setattr(start_jobpilot.socket, "create_connection", unexpected)
    monkeypatch.setattr(start_jobpilot.subprocess, "run", unexpected)
    start_jobpilot.ensure_local_embeddings(local_settings)


def test_local_embedding_must_pass_model_check(local_settings, monkeypatch):
    monkeypatch.setattr(start_jobpilot.socket, "create_connection", lambda *_args, **_kwargs: nullcontext())

    def fail(self, query):
        raise AppError(502, "EMBEDDING_UPSTREAM_ERROR", "模型不可用。")

    monkeypatch.setattr(start_jobpilot.EmbeddingClient, "embed_query", fail)
    with pytest.raises(RuntimeError, match="EMBEDDING_UPSTREAM_ERROR"):
        start_jobpilot.ensure_local_embeddings(local_settings)
