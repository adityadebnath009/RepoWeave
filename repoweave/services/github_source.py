import logging
import re
import shutil
import tarfile
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse

import httpx

from repoweave.logging import get_logger, log_event

logger = get_logger("repoweave.services.github_source")
DEFAULT_CACHE_ROOT = Path.home()/ ".repoweave" / "cache" / "sources"
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
MAX_EXTRACTED_BYTES = 150 * 1024 * 1024
MAX_EXTRACTED_FILES = 10_000
HTTP_TIMEOUT_SECONDS = 30.0
DEFAULT_BRANCH_FALLBACKS = ("main", "master")
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]+$")


@dataclass(frozen=True)
class GitHubRepoRef:
    owner: str
    repo: str
    branch: str | None = None

class GitHubSourceError(Exception):
    pass

class _BranchNotFoundError(Exception): pass

def _validate_segment(value: str, label: str) -> str:
    if not value or value in {".", ".."} or not _SAFE_SEGMENT_RE.match(value):
        raise GitHubSourceError(f"Invalid GitHub {label}: {value!r}")
    return value


def parse_github_url(raw: str) -> GitHubRepoRef | None:
    url = raw.strip()

    if not url.startswith("http://") and not url.startswith("https://"):
        return None
    parsed_url = urlparse(url)

    if parsed_url.scheme!="https" or parsed_url.netloc.lower() != "github.com":
        raise GitHubSourceError("Invalid Source Repo URL")


    
    raw_path = parsed_url.path.strip("/")
    parts = raw_path.split("/") if raw_path else []

    if len(parts) == 2:
        owner_raw, repo_raw = parts[0], parts[1]
        branch_parts: list[str] | None = None
    elif len(parts) >= 4 and parts[2] == "tree":
        owner_raw, repo_raw = parts[0], parts[1]
        branch_parts = parts[3:]
    else:
        raise GitHubSourceError(
            "Unsupported GitHub URL format. Expected "
            "'https://github.com/<owner>/<repo>' or "
            "'https://github.com/<owner>/<repo>/tree/<branch>'."
        )

    owner = _validate_segment(owner_raw, "owner")
    repo = _validate_segment(repo_raw.removesuffix(".git"), "repository")

    branch: str | None = None
    if branch_parts is not None:
        validated_branch = [_validate_segment(seg, "branch segment") for seg in branch_parts]
        branch = "/".join(validated_branch)

    return GitHubRepoRef(owner=owner, repo=repo, branch=branch)



def _cache_dir_for(ref: GitHubRepoRef, branch: str, cache_root: Path) -> Path:

    safe_branch = branch.replace("/", "__")
    candidate = (cache_root / f"{ref.owner}_{ref.repo}_{safe_branch}").resolve()

    if  not candidate.is_relative_to(cache_root.resolve()):
        raise GitHubSourceError(f"Unsafe cache path for {ref.owner}/{ref.repo}@{branch}.")

    return candidate


def _download_tarball(ref: GitHubRepoRef, branch: str, dest_tar: Path) -> int:
    url = f"https://codeload.github.com/{ref.owner}/{ref.repo}/tar.gz/refs/heads/{branch}"
    total_bytes = 0

    try:
        with httpx.stream(
            "GET",
            url,
            timeout=HTTP_TIMEOUT_SECONDS,
            follow_redirects=False,
        ) as response:
            if response.status_code == 404:
                raise _BranchNotFoundError(
                    f"Branch '{branch}' not found for {ref.owner}/{ref.repo}."
                )
            if response.status_code != 200:
                raise GitHubSourceError(
                    f"Failed to download {ref.owner}/{ref.repo}@{branch} "
                    f"(HTTP {response.status_code})."
                )

            content_length = response.headers.get("Content-Length")
            if content_length is not None:
                try:
                    if int(content_length) > MAX_DOWNLOAD_BYTES:
                        raise GitHubSourceError(
                            f"Repository archive exceeds {MAX_DOWNLOAD_BYTES // (1024 * 1024)} MB limit."
                        )
                except ValueError:
                    pass

            with dest_tar.open("wb") as handle:
                for chunk in response.iter_bytes():
                    total_bytes += len(chunk)
                    if total_bytes > MAX_DOWNLOAD_BYTES:
                        raise GitHubSourceError(
                            f"Repository archive exceeds {MAX_DOWNLOAD_BYTES // (1024 * 1024)} MB limit."
                        )
                    handle.write(chunk)
    except httpx.HTTPError as exc:
        raise GitHubSourceError(
            f"Network error downloading {ref.owner}/{ref.repo}@{branch}: {exc}"
        ) from exc

    return total_bytes


def _safe_extract_tarball(tar_path: Path, extract_dir: Path) -> Path:
    extract_root = extract_dir.resolve()
    extract_root.mkdir(parents=True, exist_ok=True)
    file_count = 0
    total_bytes = 0

    try:
        with tarfile.open(tar_path, mode="r:gz") as archive:
            for member in archive.getmembers():
                # 1. Reject symlinks, hardlinks, FIFOs, devices, and special entries
                if (
                    member.issym()
                    or member.islnk()
                    or member.isfifo()
                    or member.isdev()
                    or not (member.isfile() or member.isdir())
                ):
                    raise GitHubSourceError(
                        f"Unsafe tarball member type rejected: {member.name!r}"
                    )

                # 2. Check raw path and strip GitHub's top-level '{repo}-{branch}/' folder
                posix = PurePosixPath(member.name)
                if posix.is_absolute() or ".." in posix.parts:
                    raise GitHubSourceError(
                        f"Unsafe tarball path rejected: {member.name!r}"
                    )
                rel_parts = posix.parts[1:]
                if not rel_parts:
                    continue

                # 3. Tar-Slip guard: verify resolved path stays inside extract_root
                target = (extract_root / Path(*rel_parts)).resolve()
                if not target.is_relative_to(extract_root):
                    raise GitHubSourceError(
                        f"Tarball path escapes extraction directory: {member.name!r}"
                    )

                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue

                # 4. Decompression-bomb guards (file count + header size)
                file_count += 1
                if file_count > MAX_EXTRACTED_FILES:
                    raise GitHubSourceError(
                        f"Repository exceeds {MAX_EXTRACTED_FILES} extracted files limit."
                    )
                if member.size < 0 or total_bytes + member.size > MAX_EXTRACTED_BYTES:
                    raise GitHubSourceError(
                        f"Repository exceeds {MAX_EXTRACTED_BYTES // (1024 * 1024)} MB extracted size limit."
                    )

                target.parent.mkdir(parents=True, exist_ok=True)
                src = archive.extractfile(member)
                if src is None:
                    raise GitHubSourceError(
                        f"Failed to read archive member: {member.name!r}"
                    )
                with src, target.open("wb") as dst:
                    while chunk := src.read(64 * 1024):
                        total_bytes += len(chunk)
                        if total_bytes > MAX_EXTRACTED_BYTES:
                            raise GitHubSourceError(
                                f"Repository exceeds {MAX_EXTRACTED_BYTES // (1024 * 1024)} MB extracted size limit."
                            )
                        dst.write(chunk)
    except (tarfile.TarError, OSError) as exc:
        raise GitHubSourceError(f"Failed to extract repository archive: {exc}") from exc

    if file_count == 0:
        raise GitHubSourceError("Archive contained no extractable files.")

    return extract_root


def fetch_github_repo(
    url: str,
    cache_dir: Path | str | None = None,
    refresh: bool = False,
) -> Path:
    """
    Downloads and safely caches a public GitHub repository tarball without Git CLI.
    Returns the local Path to the cached repository root.
    """
    ref = parse_github_url(url)
    if ref is None:
        raise GitHubSourceError(f"Not a GitHub URL: {url!r}")

    cache_root = Path(cache_dir).resolve() if cache_dir is not None else DEFAULT_CACHE_ROOT.resolve()
    cache_root.mkdir(parents=True, exist_ok=True)
    candidates = (ref.branch,) if ref.branch is not None else DEFAULT_BRANCH_FALLBACKS

    if not refresh:
        for branch in candidates:
            target = _cache_dir_for(ref, branch, cache_root)
            if target.is_dir() and any(target.iterdir()):
                log_event(
                    logger,
                    "github_cache_hit",
                    owner=ref.owner,
                    repo=ref.repo,
                    branch=branch,
                    path=str(target),
                )
                return target

    for branch in candidates:
        t0 = time.perf_counter()
        log_event(
            logger,
            "github_fetch_start",
            owner=ref.owner,
            repo=ref.repo,
            branch=branch,
        )
        target = _cache_dir_for(ref, branch, cache_root)

        with tempfile.TemporaryDirectory(dir=cache_root) as tmp:
            tmp_dir = Path(tmp)
            tar_path = tmp_dir / "source.tar.gz"
            extract_dir = tmp_dir / "extracted"

            try:
                download_bytes = _download_tarball(ref, branch, tar_path)
            except _BranchNotFoundError:
                continue

            _safe_extract_tarball(tar_path, extract_dir)

            if target.exists():
                shutil.rmtree(target)
            extract_dir.rename(target)

        latency_ms = round((time.perf_counter() - t0) * 1000, 1)
        log_event(
            logger,
            "github_fetch_done",
            owner=ref.owner,
            repo=ref.repo,
            branch=branch,
            download_bytes=download_bytes,
            latency_ms=latency_ms,
            path=str(target),
        )
        return target

    log_event(
        logger,
        "github_fetch_error",
        level=logging.WARNING,
        owner=ref.owner,
        repo=ref.repo,
        tried_branches=list(candidates),
    )
    tried = ", ".join(candidates)
    raise GitHubSourceError(
        f"Could not find branch ({tried}) for https://github.com/{ref.owner}/{ref.repo}. "
        f"Try passing an explicit branch URL: https://github.com/{ref.owner}/{ref.repo}/tree/<branch>"
    )