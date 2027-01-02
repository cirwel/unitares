"""all-MiniLM-L6-v2 on NumPy, for zero-extension semantic search on PostgreSQL.

Searches findings by meaning without PyTorch or pgvector: this runs the same
model file sentence-transformers does, through NumPy, and returns the same
vectors (scripts/ci/meaning_search_check.py compares them). The model is
fetched in the background on first start and checked against the pinned digests
below. Until it is there, search uses words only.

Why not a package: sentence-transformers needs PyTorch, onnxruntime has no
wheel for Intel Macs, and tokenizers 1.0 replaced the calls that other
packages still use. This model and its vocabulary do not change.

Selected by ``UNITARES_EMBEDDING_RUNTIME=numpy``. All four install surfaces
configure this explicitly (``uvx`` via ``src/local_install.py``, Homebrew via
``scripts/install/homebrew_services.py``, Docker Compose via
``docker-compose.yml``, and Glama via ``docker/glama/supervise.py``); leaving
the variable unset keeps the runtime off on bare checkouts and test runs so
tests never trigger model downloads.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import json
import math
import os
import re
import struct
import threading
import unicodedata
from pathlib import Path
from typing import Any, Optional, Sequence

import numpy as np

from src.logging_utils import get_logger

logger = get_logger(__name__)

RUNTIME_ENV = "UNITARES_EMBEDDING_RUNTIME"
MODEL_DIR_ENV = "UNITARES_EMBEDDING_MODEL_DIR"

MODEL_NAME = "sentence-transformers/all-MiniLM-L6-v2"
# Pinned: vectors from another revision must not be compared with stored ones.
REVISION = "c9745ed1d9f207416be6d2e6f8de32d1f16199bf"
FILES = {
    "vocab.txt": "07eced375cec144d27c900241f3e339478dec958f92fddbc551f295c992038a3",
    "model.safetensors": "53aa51172d142c89d9012cce15ae4d6cc0ca6895895114379cacb4fab128d9db",
}
# What a stored vector is labelled with, so that a new pin replaces old vectors.
VECTOR_LABEL = f"{MODEL_NAME}@{REVISION[:12]}"
BASE_URL = f"https://huggingface.co/{MODEL_NAME}/resolve/{REVISION}"

LAYERS, HEADS, WIDTH = 6, 12, 384
MAX_TOKENS = 256  # The model's own limit; longer text is cut, as sentence-transformers does.
RETRY_DELAYS_S = (60, 300, 1800, 7200)  # The last one repeats.
DOWNLOADING = "downloading the search model"
NO_NETWORK = "could not download the search model"
BROKEN = "could not use the search model"


def on_private_database() -> bool:
    """True for the `unitares` command, where no other embedding model is used."""
    return os.getenv("UNITARES_EMBEDDED_DATABASE", "").strip() == "1"


def local_runtime_selected() -> bool:
    """True when the pure-NumPy local MiniLM runtime is enabled.

    Supported on every PostgreSQL install (embedded ``unitares`` command,
    Homebrew, Docker, or managed Postgres) via ``UNITARES_EMBEDDING_RUNTIME=numpy``.
    """
    return os.getenv(RUNTIME_ENV, "").strip().lower() == "numpy"


def local_runtime_active() -> bool:
    """True when the pure-NumPy local MiniLM runtime is enabled and active.

    Applies to all PostgreSQL installs (including the deprecated
    ``UNITARES_KNOWLEDGE_BACKEND=age`` alias), unless an explicit non-MiniLM
    embedding model (such as ``bge-m3``) is requested on a non-embedded install.
    """
    if not local_runtime_selected():
        return False
    if on_private_database():
        return True
    backend = os.getenv("UNITARES_KNOWLEDGE_BACKEND", "auto").strip().lower()
    if backend not in ("", "auto", "postgres", "age"):
        return False
    model = os.getenv("UNITARES_EMBEDDING_MODEL", "").strip().lower()
    return model in ("", "minilm")


def _read_safetensors(path: Path) -> dict[str, np.ndarray]:
    raw = path.read_bytes()
    size = struct.unpack("<Q", raw[:8])[0]
    header = json.loads(raw[8:8 + size])
    tensors = {}
    for name, entry in header.items():
        if name == "__metadata__" or entry["dtype"] != "F32":
            continue
        start, end = entry["data_offsets"]
        tensors[name] = np.frombuffer(
            raw, "<f4", count=(end - start) // 4, offset=8 + size + start
        ).reshape(entry["shape"])
    return tensors


def _gelu(x: np.ndarray) -> np.ndarray:
    # erf by Abramowitz & Stegun 7.1.26, error below 1.5e-7: float32 precision.
    z = np.abs(x) / np.float32(math.sqrt(2))
    t = 1 / (1 + np.float32(0.3275911) * z)
    poly = ((((1.061405429 * t - 1.453152027) * t + 1.421413741) * t - 0.284496736) * t + 0.254829592) * t
    erf = np.sign(x) * (1 - poly * np.exp(-z * z))
    return (x * 0.5 * (1 + erf)).astype(np.float32)


def _is_cjk(char: str) -> bool:
    """The ideographs `tokenizers` splits into single characters, its 0x2B920 included."""
    code = ord(char)
    return any(low <= code <= high for low, high in (
        (0x4E00, 0x9FFF), (0x3400, 0x4DBF), (0x20000, 0x2A6DF), (0x2A700, 0x2B73F),
        (0x2B740, 0x2B81F), (0x2B920, 0x2CEAF), (0xF900, 0xFAFF), (0x2F800, 0x2FA1F),
    ))


def _is_punctuation(char: str) -> bool:
    code = ord(char)
    ascii_symbol = 33 <= code <= 47 or 58 <= code <= 64 or 91 <= code <= 96 or 123 <= code <= 126
    return ascii_symbol or unicodedata.category(char).startswith("P")


class WordPiece:
    """BERT's uncased tokenizer, as in this model's tokenizer.json.

    Ids match the `tokenizers` package except around characters newer than its
    Unicode tables.
    """

    _SPECIAL = re.compile(r"(\[(?:PAD|UNK|CLS|SEP|MASK)\])")

    def __init__(self, vocabulary: Path):
        lines = vocabulary.read_text(encoding="utf-8").split("\n")
        self._ids = {token: number for number, token in enumerate(lines) if token}
        self._unknown, self._start, self._end = (self._ids[name] for name in ("[UNK]", "[CLS]", "[SEP]"))

    @staticmethod
    def _words(text: str) -> list[str]:
        cleaned = []
        for char in text:
            if char in "\t\n\r":
                cleaned.append(" ")
            elif char == "\ufffd" or unicodedata.category(char) in ("Cc", "Cf", "Co", "Cs"):
                continue
            elif char.isspace():
                cleaned.append(" ")
            else:
                cleaned.append(f" {char} " if _is_cjk(char) else char)
        # Lowered one character at a time: str.lower() turns a final Greek sigma
        # into another letter, which the model's tokenizer does not.
        plain = "".join(
            char.lower() for char in unicodedata.normalize("NFD", "".join(cleaned))
            if unicodedata.category(char) != "Mn"
        )
        return "".join(f" {char} " if _is_punctuation(char) else char for char in plain).split()

    def _pieces(self, word: str) -> list[int]:
        if len(word) > 100:
            return [self._unknown]
        pieces, start = [], 0
        while start < len(word):
            for end in range(len(word), start, -1):
                piece = self._ids.get(("##" if start else "") + word[start:end])
                if piece is not None:
                    break
            else:
                return [self._unknown]
            pieces.append(piece)
            start = end
        return pieces

    def encode(self, text: str) -> list[int]:
        ids: list[int] = []
        # The model's own markers count as such when they appear in the text.
        for number, part in enumerate(self._SPECIAL.split(text)):
            if number % 2:
                ids.append(self._ids.get(part, self._unknown))
                continue
            for word in self._words(part):
                ids += self._pieces(word)
                if len(ids) >= MAX_TOKENS - 2:
                    break
        return [self._start, *ids[:MAX_TOKENS - 2], self._end]


class MiniLM:
    """The model itself. ``encode`` takes what SentenceTransformer.encode takes here."""

    def __init__(self, directory: Path):
        self._w = _read_safetensors(directory / "model.safetensors")
        self._tokenizer = WordPiece(directory / "vocab.txt")

    def _linear(self, x: np.ndarray, name: str) -> np.ndarray:
        return x @ self._w[f"{name}.weight"].T + self._w[f"{name}.bias"]

    def _norm(self, x: np.ndarray, name: str) -> np.ndarray:
        mean = x.mean(-1, keepdims=True)
        variance = ((x - mean) ** 2).mean(-1, keepdims=True)
        return (x - mean) / np.sqrt(variance + 1e-12) * self._w[f"{name}.weight"] + self._w[f"{name}.bias"]

    def _forward(self, texts: Sequence[str]) -> np.ndarray:
        encoded = [self._tokenizer.encode(text) for text in texts]
        batch, length = len(encoded), max(map(len, encoded))
        ids = np.zeros((batch, length), dtype=np.int64)
        mask = np.zeros((batch, length), dtype=np.float32)
        for row, tokens in enumerate(encoded):
            ids[row, :len(tokens)] = tokens
            mask[row, :len(tokens)] = 1
        w = self._w
        x = self._norm(
            w["embeddings.word_embeddings.weight"][ids]
            + w["embeddings.position_embeddings.weight"][:length]
            + w["embeddings.token_type_embeddings.weight"][0],
            "embeddings.LayerNorm",
        )
        ignore = (1 - mask)[:, None, None, :] * np.float32(-1e9)
        head = WIDTH // HEADS
        for layer in range(LAYERS):
            at = f"encoder.layer.{layer}"
            query, key, value = (
                self._linear(x, f"{at}.attention.self.{part}").reshape(batch, length, HEADS, head).transpose(0, 2, 1, 3)
                for part in ("query", "key", "value")
            )
            scores = query @ key.transpose(0, 1, 3, 2) / np.float32(math.sqrt(head)) + ignore
            scores = np.exp(scores - scores.max(-1, keepdims=True))
            scores /= scores.sum(-1, keepdims=True)
            attended = (scores @ value).transpose(0, 2, 1, 3).reshape(batch, length, WIDTH)
            x = self._norm(
                x + self._linear(attended, f"{at}.attention.output.dense"), f"{at}.attention.output.LayerNorm"
            )
            hidden = _gelu(self._linear(x, f"{at}.intermediate.dense"))
            x = self._norm(x + self._linear(hidden, f"{at}.output.dense"), f"{at}.output.LayerNorm")
        pooled = (x * mask[..., None]).sum(1) / mask.sum(1, keepdims=True)
        return (pooled / np.linalg.norm(pooled, axis=1, keepdims=True)).astype(np.float32)

    def encode(self, texts: Any, *, batch_size: int = 32, **_: Any) -> np.ndarray:
        if isinstance(texts, str):
            return self._forward([texts])[0]
        parts = [self._forward(texts[i:i + batch_size]) for i in range(0, len(texts), batch_size)]
        return np.concatenate(parts) if parts else np.empty((0, WIDTH), np.float32)


# --- getting the model --------------------------------------------------------

_model: Optional[MiniLM] = None
_load_lock = threading.Lock()
_state = "not started"


def model_directory() -> Path:
    chosen = os.getenv(MODEL_DIR_ENV, "").strip()
    root = Path(chosen) if chosen else Path.home() / ".cache" / "unitares" / "models"
    return root / f"all-MiniLM-L6-v2-{REVISION[:12]}"


def state() -> str:
    """Where the model stands, in words for health checks and search replies."""
    return _state


def failed() -> bool:
    """The last try to get the model did not work; another one follows."""
    return _model is None and _state.startswith((NO_NETWORK, BROKEN))


def ready() -> bool:
    return _model is not None


def get_model() -> MiniLM:
    if _model is None:
        raise RuntimeError(f"the search model is not ready: {_state}")
    return _model


def _digest(path: Path) -> str:
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _fetch(name: str, target: Path) -> None:
    """Download one file; it gets its real name only once its digest matches."""
    import httpx

    partial = target.with_name(f".{name}.{os.getpid()}")
    seen = hashlib.sha256()
    try:
        with httpx.stream("GET", f"{BASE_URL}/{name}", follow_redirects=True, timeout=30) as reply:
            reply.raise_for_status()
            with open(partial, "wb") as handle:
                for chunk in reply.iter_bytes(1 << 20):
                    seen.update(chunk)
                    handle.write(chunk)
        if seen.hexdigest() != FILES[name]:
            raise RuntimeError(f"{name} does not match its pinned digest")
        partial.replace(target)
    finally:
        partial.unlink(missing_ok=True)


def _is_network_trouble(exc: Exception) -> bool:
    """The model host was not reached or could not answer, as opposed to a wrong
    pin, a missing file or a model that does not load."""
    import httpx

    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500 or exc.response.status_code in (408, 429)
    return isinstance(exc, httpx.TransportError)


def prepare() -> None:
    """Load the model, downloading what is missing. Blocking: call it in a thread."""
    global _model, _state
    with _load_lock:
        if _model is not None:
            return
        directory = model_directory()
        directory.mkdir(parents=True, exist_ok=True)
        # A server stopped during its download leaves a partial file. Only one
        # server uses a home folder at a time.
        for name in FILES:
            for partial in directory.glob(f".{name}.*"):
                partial.unlink(missing_ok=True)
        for name, digest in FILES.items():
            path = directory / name
            if not path.is_file() or _digest(path) != digest:
                _state = f"{DOWNLOADING} (about 91 MB, once)"
                logger.info("Search by meaning: %s: %s", _state, name)
                _fetch(name, path)
        _model = MiniLM(directory)
        _state = "ready"
        logger.info("Search by meaning is ready")


async def prepare_with_retries() -> None:
    """Prepare the model, trying again later while there is no network."""
    global _state
    for delay in itertools.chain(RETRY_DELAYS_S, itertools.repeat(RETRY_DELAYS_S[-1])):
        try:
            await asyncio.to_thread(prepare)
            return
        except Exception as exc:  # noqa: BLE001 - search keeps working on words
            _state = f"{NO_NETWORK if _is_network_trouble(exc) else BROKEN} ({type(exc).__name__}: {str(exc)[:160]})"
            logger.warning(
                "Search by meaning is off for now, search uses words: %s; trying again in %d s", _state, delay
            )
        await asyncio.sleep(delay)
