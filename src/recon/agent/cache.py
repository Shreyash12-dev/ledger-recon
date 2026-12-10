"""Model responses by key, one JSON file each, so the same evidence never costs twice.

The key is ``sha256(evidence payload + prompt version + model name)``. The
same evidence under the same prompt and model returns the stored response, so a
run is reproducible and a test suite can run offline: the test fixtures are a
directory of these files, checked into the repository.

A re-ask is a different question from the first ask (it carries the failure),
so its key also covers the failure text. A first ask's key is exactly the three
parts above.

Every response is stored, valid or not, as it came back. Validation is not the
cache's business, and a replay must reproduce a rejection as faithfully as an
acceptance.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from recon.agent.payload import ModelInput

KEY_LENGTH = 64
ORIGIN_PROVIDER = "provider"


@dataclass(frozen=True)
class CachedResponse:
    key: str
    model: str
    prompt_version: str
    text: str  # the response exactly as the provider returned it
    prompt_tokens: int | None
    completion_tokens: int | None
    origin: str  # "provider", or how a hand-written fixture says it was made


def cache_key(
    model_input: ModelInput, prompt_version: str, model: str, failure: str | None = None
) -> str:
    parts = [model_input.canonical(), prompt_version, model]
    if failure is not None:
        parts.append(failure)
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()


class CacheError(RuntimeError):
    """A cache file is unreadable or does not hold what its name says."""


class ResponseCache:
    """A directory of ``<key>.json``. ``read_only`` refuses to write: the fixture mode."""

    def __init__(self, directory: Path, *, read_only: bool = False) -> None:
        self.directory = directory
        self.read_only = read_only

    def _path(self, key: str) -> Path:
        if len(key) != KEY_LENGTH or any(c not in "0123456789abcdef" for c in key):
            raise CacheError(f"not a cache key: {key!r}")
        return self.directory / f"{key}.json"

    def get(self, key: str) -> CachedResponse | None:
        path = self._path(key)
        if not path.is_file():
            return None
        try:
            entry = CachedResponse(**json.loads(path.read_text(encoding="utf-8")))
        except (ValueError, TypeError) as exc:
            raise CacheError(f"{path} is not a cached response: {exc}") from exc
        if entry.key != key:
            raise CacheError(f"{path} holds the response for {entry.key}")
        return entry

    def put(self, entry: CachedResponse) -> None:
        if self.read_only:
            return
        path = self._path(entry.key)
        self.directory.mkdir(parents=True, exist_ok=True)
        body = json.dumps(asdict(entry), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        # Written whole or not at all: a reader never sees half a response.
        handle, temporary = tempfile.mkstemp(dir=self.directory, suffix=".tmp")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as out:
                out.write(body)
            Path(temporary).replace(path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
