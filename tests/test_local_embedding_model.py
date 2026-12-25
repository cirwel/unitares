"""The search model the default install runs on NumPy (src/local_embedding_model.py).

These use a tiny vocabulary and made-up weights. That the real file gives
sentence-transformers' vectors is checked against stored reference values by
scripts/ci/meaning_search_check.py, where the model has been downloaded.
"""

from __future__ import annotations

import asyncio
import hashlib

import numpy as np
import pytest

from src import local_embedding_model as lem

WORDS = ["[PAD]", "[UNK]", "[CLS]", "[SEP]", "[MASK]", "cafe", "log", "##in", "!", "日", "本", "οδοσ", "x"]


@pytest.fixture
def tokenizer(tmp_path):
    (tmp_path / "vocab.txt").write_text("\n".join(WORDS) + "\n", encoding="utf-8")
    return lem.WordPiece(tmp_path / "vocab.txt")


@pytest.mark.parametrize(("text", "tokens"), [
    ("Café", ["cafe"]),
    ("login!", ["log", "##in", "!"]),
    ("日本", ["日", "本"]),
    ("ΟΔΟΣ", ["οδοσ"]),  # A final sigma stays the ordinary letter.
    ("x\x00\u200bx zzz", ["[UNK]", "[UNK]"]),  # Invisible characters join, not split.
    ("x\tx\n", ["x", "x"]),
    ("x" * 101, ["[UNK]"]),
    ("", []),
    ("x [MASK]!x", ["x", "[MASK]", "!", "x"]),  # The model's own markers.
    ("x [mask]", ["x", "[UNK]", "[UNK]", "[UNK]"]),
])
def test_text_is_split_as_the_model_was_trained(tokenizer, text, tokens):
    assert [WORDS[i] for i in tokenizer.encode(text)] == ["[CLS]", *tokens, "[SEP]"]


def test_long_text_is_cut_and_still_ends_properly(tokenizer):
    ids = tokenizer.encode("x " * 1000)
    assert len(ids) == lem.MAX_TOKENS and WORDS[ids[-1]] == "[SEP]"


@pytest.fixture
def model(tokenizer, monkeypatch):
    rng = np.random.default_rng(0)

    def weights(*shape):
        return rng.normal(0, 0.05, shape).astype(np.float32)

    width = lem.WIDTH
    tensors = {
        "embeddings.word_embeddings.weight": weights(len(WORDS), width),
        "embeddings.position_embeddings.weight": weights(512, width),
        "embeddings.token_type_embeddings.weight": weights(2, width),
    }
    names = {"embeddings.LayerNorm": (width,)}
    for layer in range(lem.LAYERS):
        at = f"encoder.layer.{layer}"
        for part in ("attention.self.query", "attention.self.key", "attention.self.value", "attention.output.dense"):
            names[f"{at}.{part}"] = (width, width)
        names |= {
            f"{at}.attention.output.LayerNorm": (width,), f"{at}.output.LayerNorm": (width,),
            f"{at}.intermediate.dense": (4 * width, width), f"{at}.output.dense": (width, 4 * width),
        }
    for name, shape in names.items():
        tensors[f"{name}.weight"] = weights(*shape)
        tensors[f"{name}.bias"] = weights(shape[0])
    made = object.__new__(lem.MiniLM)
    made._w, made._tokenizer = tensors, tokenizer
    return made


def test_a_text_gets_the_same_unit_vector_alone_or_beside_longer_ones(model):
    texts = ["x", "login! " * 20, "日本"]
    together = model.encode(texts)
    assert together.shape == (3, lem.WIDTH)
    np.testing.assert_allclose(np.linalg.norm(together, axis=1), 1, atol=1e-5)
    np.testing.assert_allclose(together, np.stack([model.encode(text) for text in texts]), atol=1e-5)


class _Reply:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def raise_for_status(self):
        pass

    def iter_bytes(self, _size):
        yield self.body


@pytest.fixture
def unloaded(tmp_path, monkeypatch):
    monkeypatch.setenv(lem.MODEL_DIR_ENV, str(tmp_path / "models"))
    monkeypatch.setattr(lem, "_model", None)
    monkeypatch.setattr(lem, "_state", "not started")


def test_a_download_that_is_not_the_pinned_file_is_thrown_away(unloaded, monkeypatch):
    import httpx

    monkeypatch.setattr(httpx, "stream", lambda *a, **k: _Reply(b"something else"))
    with pytest.raises(RuntimeError, match="does not match its pinned digest"):
        lem.prepare()
    assert not lem.ready()
    assert list(lem.model_directory().iterdir()) == []


def test_a_good_copy_is_not_downloaded_again_and_a_damaged_one_is(unloaded, monkeypatch):
    import httpx

    body = b"the file"
    monkeypatch.setattr(lem, "FILES", {"vocab.txt": hashlib.sha256(body).hexdigest()})
    monkeypatch.setattr(lem, "MiniLM", lambda directory: "model")
    calls = []
    monkeypatch.setattr(httpx, "stream", lambda *a, **k: calls.append(a) or _Reply(body))
    lem.prepare()
    assert lem.ready() and len(calls) == 1
    lem._model = None
    lem.prepare()
    assert len(calls) == 1
    (lem.model_directory() / "vocab.txt").write_bytes(b"cut sho")
    # Left by a server that was stopped during its download.
    (lem.model_directory() / ".vocab.txt.123").write_bytes(b"half")
    lem._model = None
    lem.prepare()
    assert len(calls) == 2
    assert [path.name for path in lem.model_directory().iterdir()] == ["vocab.txt"]


def _http_error(status):
    import httpx

    request = httpx.Request("GET", "https://example.org")
    return httpx.HTTPStatusError("no", request=request, response=httpx.Response(status, request=request))


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "says"), [
    (lambda: __import__("httpx").ConnectError("no route"), lem.NO_NETWORK),
    (lambda: _http_error(503), lem.NO_NETWORK),
    (lambda: _http_error(404), lem.BROKEN),
    (lambda: RuntimeError("does not match its pinned digest"), lem.BROKEN),
    (lambda: KeyError("a tensor"), lem.BROKEN),
])
async def test_a_broken_model_is_not_reported_as_a_network_problem(unloaded, monkeypatch, error, says):
    # scripts/ci/meaning_search_check.py passes on one and fails on the other.
    def fail():
        raise error()

    class Stop(Exception):
        pass

    async def stop(_seconds):
        raise Stop

    monkeypatch.setattr(lem, "prepare", fail)
    monkeypatch.setattr(asyncio, "sleep", stop)
    with pytest.raises(Stop):
        await lem.prepare_with_retries()
    assert lem.failed() and lem.state().startswith(says)


@pytest.mark.asyncio
async def test_no_network_is_said_and_tried_again_for_as_long_as_it_takes(unloaded, monkeypatch):
    waits = []

    def fail_seven_times():
        if len(waits) < 7:
            raise OSError("no route")

    async def wait(seconds):
        assert lem.failed() and "no route" in lem.state()
        waits.append(seconds)

    monkeypatch.setattr(lem, "prepare", fail_seven_times)
    monkeypatch.setattr(asyncio, "sleep", wait)
    await lem.prepare_with_retries()
    assert waits == [*lem.RETRY_DELAYS_S, *[lem.RETRY_DELAYS_S[-1]] * 3]
