"""The embedding model is loaded at startup, not by the first search."""

import asyncio
import logging
import sys
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

import src.background_tasks as background_tasks
import src.embeddings as embeddings
import src.knowledge_graph as knowledge_graph


@pytest.fixture
def service(monkeypatch):
    """A server whose operator named a model on a backend that uses it."""
    fake = MagicMock()
    fake.embed = AsyncMock(return_value=[0.0])
    monkeypatch.setattr(embeddings, "embedding_model_requested", lambda: True)
    monkeypatch.setattr(embeddings, "embeddings_available", lambda: True)
    monkeypatch.setattr(embeddings, "get_embeddings_service", AsyncMock(return_value=fake))
    monkeypatch.setattr(knowledge_graph, "backend_supports_semantic_search", lambda: True)
    monkeypatch.setattr(background_tasks.asyncio, "sleep", AsyncMock())
    return fake


@pytest.mark.asyncio
async def test_warmup_encodes_once(service):
    await background_tasks.search_model_warmup_task()
    service.embed.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("module, check", [
    (embeddings, "embedding_model_requested"),
    (embeddings, "embeddings_available"),
    (knowledge_graph, "backend_supports_semantic_search"),
])
async def test_nothing_is_loaded_without_a_use_for_it(service, monkeypatch, module, check):
    monkeypatch.setattr(module, check, lambda: False)
    await background_tasks.search_model_warmup_task()
    embeddings.get_embeddings_service.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failed_load_is_logged_and_does_not_raise(service, caplog):
    service.embed.side_effect = OSError("model files missing")
    with caplog.at_level(logging.WARNING):
        await background_tasks.search_model_warmup_task()
    assert "model files missing" in caplog.text


@pytest.mark.asyncio
async def test_a_search_during_the_load_shares_it(monkeypatch):
    """The first search joins a load in progress instead of starting another."""
    loads = []

    class Model:
        def __init__(self, *args, **kwargs):
            loads.append(args)
            time.sleep(0.05)

    module = MagicMock(SentenceTransformer=Model)
    monkeypatch.setitem(sys.modules, "sentence_transformers", module)
    monkeypatch.setattr(embeddings, "SENTENCE_TRANSFORMERS_AVAILABLE", True)
    real = embeddings.EmbeddingsService()
    await asyncio.gather(real._ensure_model(), real._ensure_model())
    assert len(loads) == 1


@pytest.mark.asyncio
async def test_startup_launches_the_warmup(monkeypatch):
    names = []

    def record(coro, *, name=None):
        coro.close()
        names.append(name)

    monkeypatch.setattr(background_tasks, "_supervised_create_task", record)
    background_tasks.start_all_background_tasks(set_ready=lambda: None)
    assert "search_model_warmup" in names
