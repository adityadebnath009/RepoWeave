"""
Offline unit & integration tests for Zero-Git GitHub URL ingestion:
- app/services/github_source.py
- ConversationService /deconstruct with GitHub URL + shlex.split quoting
"""

from __future__ import annotations

import io
import tarfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from repoweave.repositories.in_memory import InMemoryConversationRepository
from repoweave.schemas.chat import ChatRequest
from repoweave.services import github_source
from repoweave.services.artifact_store import ArtifactStore
from repoweave.services.context_manager import ContextManager
from repoweave.services.conversation_service import ConversationService
from repoweave.services.github_source import (
    GitHubRepoRef,
    GitHubSourceError,
    fetch_github_repo,
    parse_github_url,
)


def _make_tar_bytes(entries: list[tuple[str, bytes | None, str]]) -> bytes:
    """Builds an in-memory .tar.gz. Kind: 'file', 'dir', or 'sym'."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data, kind in entries:
            info = tarfile.TarInfo(name=name)
            if kind == "dir":
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            elif kind == "sym":
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                tar.addfile(info)
            else:
                payload = data or b""
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
    return buf.getvalue()


class _FakeStreamResponse:
    def __init__(self, status_code: int, body: bytes = b"", headers: dict[str, str] | None = None) -> None:
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}

    def iter_bytes(self):
        if self._body:
            yield self._body


class _FakeTokenCounter:
    MESSAGE_OVERHEAD_TOKENS = 4

    def count_tokens(self, text: str) -> int:
        return max(1, len(text) // 4) if text else 0

    def count_tokens_in_message(self, message: dict[str, Any]) -> int:
        return (
            self.count_tokens(str(message.get("role", "")))
            + self.count_tokens(str(message.get("content", "")))
            + self.MESSAGE_OVERHEAD_TOKENS
        )

    def count_tokens_in_messages(self, messages: list[dict[str, Any]]) -> int:
        return sum(self.count_tokens_in_message(m) for m in messages)

    def truncate_to_token_limit(self, text: str, max_tokens: int, from_end: bool = False) -> str:
        if not text or max_tokens <= 0:
            return ""
        limit = max_tokens * 4
        return text[-limit:] if from_end else text[:limit]


class _DummyInferenceClient:
    model_name = "stub"

    def generate(self, messages: list[dict[str, Any]], system_prompt: str | None = None) -> str:
        return "ok"


# ─────────────────────────────────────────────────────────────────────────────
# 1. URL Parsing Tests
# ─────────────────────────────────────────────────────────────────────────────


def test_parse_github_url_variants_and_local_paths() -> None:
    assert parse_github_url("https://github.com/jd/tenacity") == GitHubRepoRef("jd", "tenacity", None)
    assert parse_github_url("https://github.com/jd/tenacity.git/") == GitHubRepoRef("jd", "tenacity", None)
    assert parse_github_url("https://github.com/my-org/my-repo/tree/feature/auth") == GitHubRepoRef(
        "my-org", "my-repo", "feature/auth"
    )
    assert parse_github_url("test_fixtures/tenacity_repo") is None
    assert parse_github_url("/abs/local/path") is None
    assert parse_github_url("./rel/path") is None


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://github.com/owner/repo",
        "https://evil.com/owner/repo",
        "https://user:pass@github.com/owner/repo",
        "https://github.com/owner/../evil",
        "https://github.com/owner/repo/blob/main/file.py",
        "https://github.com/owner/repo/tree/feature//auth",
        "https://github.com/only-owner",
    ],
)
def test_parse_github_url_rejects_unsafe_or_invalid_urls(bad_url: str) -> None:
    with pytest.raises(GitHubSourceError):
        parse_github_url(bad_url)


# ─────────────────────────────────────────────────────────────────────────────
# 2. Fetch, Fallback & Cache Tests
# ─────────────────────────────────────────────────────────────────────────────


def test_fetch_github_repo_falls_back_from_main_to_master_and_caches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tar_bytes = _make_tar_bytes(
        [
            ("demo-master/", None, "dir"),
            ("demo-master/app.py", b"def retry_fn():\n    return True\n", "file"),
        ]
    )
    requested_urls: list[str] = []

    @contextmanager
    def fake_stream(method: str, url: str, timeout: float = 30.0, follow_redirects: bool = False):
        assert method == "GET"
        assert follow_redirects is False
        requested_urls.append(url)
        if url.endswith("/refs/heads/main"):
            yield _FakeStreamResponse(404)
        else:
            yield _FakeStreamResponse(200, tar_bytes)

    monkeypatch.setattr(httpx, "stream", fake_stream)

    first_path = fetch_github_repo("https://github.com/octo/demo", cache_dir=tmp_path)
    assert first_path.is_dir()
    assert first_path.name == "octo_demo_master"
    assert (first_path / "app.py").is_file()
    assert len(requested_urls) == 2

    # Second call should hit cache with zero HTTP requests
    second_path = fetch_github_repo("https://github.com/octo/demo", cache_dir=tmp_path)
    assert second_path == first_path
    assert len(requested_urls) == 2


def test_fetch_github_repo_both_branches_404_raises_helpful_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    @contextmanager
    def fake_stream(method: str, url: str, **kwargs: Any):
        yield _FakeStreamResponse(404)

    monkeypatch.setattr(httpx, "stream", fake_stream)

    with pytest.raises(GitHubSourceError, match="/tree/<branch>"):
        fetch_github_repo("https://github.com/octo/missing", cache_dir=tmp_path)


# ─────────────────────────────────────────────────────────────────────────────
# 3. Security Guard Tests (Tar Slip, Symlink, Size Cap)
# ─────────────────────────────────────────────────────────────────────────────


def test_fetch_github_repo_blocks_tar_slip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    evil_tar = _make_tar_bytes([("repo-main/../../escape.py", b"print('boom')\n", "file")])

    @contextmanager
    def fake_stream(method: str, url: str, **kwargs: Any):
        yield _FakeStreamResponse(200, evil_tar)

    monkeypatch.setattr(httpx, "stream", fake_stream)

    cache_dir = tmp_path / "cache"
    with pytest.raises(GitHubSourceError, match="Unsafe tarball path"):
        fetch_github_repo("https://github.com/octo/evil", cache_dir=cache_dir)

    assert not (tmp_path / "escape.py").exists()


def test_fetch_github_repo_blocks_symlinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sym_tar = _make_tar_bytes([("repo-main/link.py", None, "sym")])

    @contextmanager
    def fake_stream(method: str, url: str, **kwargs: Any):
        yield _FakeStreamResponse(200, sym_tar)

    monkeypatch.setattr(httpx, "stream", fake_stream)

    with pytest.raises(GitHubSourceError, match="Unsafe tarball member type"):
        fetch_github_repo("https://github.com/octo/sym", cache_dir=tmp_path / "cache")


def test_fetch_github_repo_enforces_download_size_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(github_source, "MAX_DOWNLOAD_BYTES", 32)
    big_bytes = b"x" * 100

    @contextmanager
    def fake_stream(method: str, url: str, **kwargs: Any):
        yield _FakeStreamResponse(200, big_bytes, headers={"Content-Length": "100"})

    monkeypatch.setattr(httpx, "stream", fake_stream)

    cache_dir = tmp_path / "cache"
    with pytest.raises(GitHubSourceError, match="exceeds"):
        fetch_github_repo("https://github.com/octo/big", cache_dir=cache_dir)

    assert not (cache_dir / "octo_big_main").exists()


# ─────────────────────────────────────────────────────────────────────────────
# 4. ConversationService Integration Test
# ─────────────────────────────────────────────────────────────────────────────


def test_conversation_service_deconstructs_github_url_via_source_fetcher(tmp_path: Path) -> None:
    cached_repo = tmp_path / "cached_retry"
    cached_repo.mkdir()
    (cached_repo / "retry_mod.py").write_text(
        'def with_retry(fn):\n    """Retries once."""\n    return fn()\n',
        encoding="utf-8",
    )

    seen_urls: list[str] = []

    def fake_fetcher(url: str) -> Path:
        seen_urls.append(url)
        return cached_repo

    store = ArtifactStore(base_dir=tmp_path / "artifacts")
    svc = ConversationService(
        conversation_repository=InMemoryConversationRepository(),
        inference_client=_DummyInferenceClient(),
        context_manager=ContextManager(token_counter=_FakeTokenCounter()),
        compactor=object(),
        artifact_store=store,
        source_fetcher=fake_fetcher,
    )

    resp = svc.process_chat_request(
        ChatRequest(
            conversation_id="gh-sess",
            message="/deconstruct https://github.com/demo/retry with_retry",
        )
    )

    assert seen_urls == ["https://github.com/demo/retry"]
    assert resp.extracted_slice is not None
    assert set(store.list_artifacts("gh-sess").keys()) == {"blueprint", "slice"}
