"""Maps container stack-trace paths to repository files and ranks recent commits."""

from __future__ import annotations

import math
import posixpath
import re
from datetime import UTC, datetime, timedelta

from faultline_mcp.core.interfaces import VCSProvider
from faultline_mcp.core.models import CommitMatch

_LINE_SUFFIX_RE = re.compile(r":\d+(?::\d+)?$")
_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")
_JS_COMPILED_EXT_MAP = {
    ".js": (".ts", ".tsx", ".jsx", ".js"),
    ".mjs": (".mts", ".ts", ".mjs"),
    ".cjs": (".cts", ".ts", ".cjs"),
}


def parse_iso_timestamp(ts_str: str) -> datetime:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime."""
    cleaned = ts_str.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def normalize_container_path(path: str) -> str:
    """Strip container drive/root prefixes and line numbers into a clean POSIX path."""
    cleaned = path.strip().replace("\\", "/")
    cleaned = _LINE_SUFFIX_RE.sub("", cleaned)
    cleaned = _DRIVE_PREFIX_RE.sub("", cleaned)
    cleaned = posixpath.normpath(cleaned)
    cleaned = cleaned.removeprefix("./").lstrip("/")
    return cleaned


def _matches_service_prefix(repo_path: str, prefixes: list[str]) -> bool:
    norm_repo = repo_path.lstrip("/")
    for prefix in prefixes:
        norm_prefix = prefix.strip("/")
        if not norm_prefix:
            continue
        if norm_repo == norm_prefix or norm_repo.startswith(f"{norm_prefix}/"):
            return True
    return False


def map_container_path(
    container_path: str,
    tracked_files: list[str],
    service_prefixes: list[str] | None = None,
) -> list[str]:
    """Map a single container path to matching repository paths via suffix matching."""
    norm_input = normalize_container_path(container_path)
    if not norm_input or norm_input == ".":
        return []

    tracked_set = {f.replace("\\", "/").lstrip("/") for f in tracked_files}
    if norm_input in tracked_set:
        return [norm_input]

    parts = [p for p in norm_input.split("/") if p]
    if not parts:
        return []

    # Try suffixes from longest (most specific) to shortest (filename only)
    for start_idx in range(len(parts)):
        suffix = "/".join(parts[start_idx:])
        matches = [
            repo_file
            for repo_file in tracked_set
            if repo_file == suffix or repo_file.endswith(f"/{suffix}")
        ]
        if matches:
            return _rank_path_candidates(matches, service_prefixes)

    # Secondary fallback for compiled JS paths (e.g. dist/pay.js -> src/pay.ts)
    base, ext = posixpath.splitext(parts[-1])
    if ext in _JS_COMPILED_EXT_MAP:
        candidate_exts = _JS_COMPILED_EXT_MAP[ext]
        alt_matches: list[str] = []
        for start_idx in range(len(parts)):
            dir_parts = parts[start_idx:-1]
            for alt_ext in candidate_exts:
                alt_suffix = "/".join([*dir_parts, f"{base}{alt_ext}"])
                for repo_file in tracked_set:
                    if repo_file == alt_suffix or repo_file.endswith(f"/{alt_suffix}"):
                        alt_matches.append(repo_file)
            if alt_matches:
                return _rank_path_candidates(list(dict.fromkeys(alt_matches)), service_prefixes)

    return []


def _rank_path_candidates(
    candidates: list[str],
    service_prefixes: list[str] | None,
) -> list[str]:
    if not service_prefixes:
        return sorted(candidates)
    scoped = [c for c in candidates if _matches_service_prefix(c, service_prefixes)]
    if scoped:
        return sorted(scoped)
    return sorted(candidates)


def map_stack_files_to_repo(
    stack_files: list[str] | None,
    tracked_files: list[str],
    service_prefixes: list[str] | None = None,
) -> list[str]:
    """Map a list of container stack-trace paths to unique repository-relative paths."""
    if not stack_files:
        return []
    mapped: list[str] = []
    seen: set[str] = set()
    for path in stack_files:
        for repo_path in map_container_path(path, tracked_files, service_prefixes):
            if repo_path not in seen:
                seen.add(repo_path)
                mapped.append(repo_path)
    return mapped


class CommitCorrelator:
    """Correlates stack-trace paths and incident timestamps with recent VCS commits."""

    def __init__(
        self,
        vcs: VCSProvider,
        service_paths: dict[str, list[str]] | None = None,
        window_hours: int = 24,
        max_diff_chars: int = 1500,
    ) -> None:
        self.vcs = vcs
        self.service_paths = service_paths or {}
        self.window_hours = window_hours
        self.max_diff_chars = max_diff_chars

    def correlate(
        self,
        since_ts: str,
        stack_files: list[str] | None = None,
        service: str | None = None,
        top_k: int = 5,
    ) -> list[CommitMatch]:
        """Rank commits before since_ts by file overlap and temporal proximity."""
        since_dt = parse_iso_timestamp(since_ts)
        window_start_dt = since_dt - timedelta(hours=self.window_hours)

        tracked_files = self.vcs.list_tracked_files()
        service_prefixes = self.service_paths.get(service, []) if service else []
        mapped_stack_files = map_stack_files_to_repo(
            stack_files,
            tracked_files,
            service_prefixes=service_prefixes,
        )
        mapped_stack_set = set(mapped_stack_files)

        recent_commits = self.vcs.get_recent_commits(
            since_ts=since_dt.isoformat().replace("+00:00", "Z"),
            window_hours=self.window_hours,
        )

        scored: list[tuple[float, datetime, dict, list[str]]] = []
        for commit in recent_commits:
            raw_ts = str(commit.get("timestamp", ""))
            if not raw_ts:
                continue
            commit_dt = parse_iso_timestamp(raw_ts)

            # Strictly consider commits pushed prior to or at since_ts within window
            if commit_dt > since_dt or commit_dt < window_start_dt:
                continue

            changed_files = [
                f.replace("\\", "/").lstrip("/") for f in commit.get("changed_files", [])
            ]
            matched_files = sorted(f for f in changed_files if f in mapped_stack_set)

            # 1. File overlap carries highest weight (0.55 - 0.75 whenever matched)
            if mapped_stack_set and matched_files:
                overlap_ratio = len(matched_files) / len(mapped_stack_set)
                file_score = 0.55 + (0.20 * overlap_ratio)
            else:
                file_score = 0.0

            # 2. Monorepo service path scope bonus (0.10)
            service_score = (
                0.10
                if service_prefixes
                and any(_matches_service_prefix(f, service_prefixes) for f in changed_files)
                else 0.0
            )

            # 3. Temporal proximity decay (0.15 with stack files, 0.25 without stack files)
            age_hours = max(0.0, (since_dt - commit_dt).total_seconds() / 3600.0)
            temporal_weight = 0.15 if mapped_stack_set else 0.25
            temporal_score = temporal_weight * math.exp(-age_hours / 4.0)

            total_score = round(file_score + service_score + temporal_score, 4)
            scored.append((total_score, commit_dt, commit, matched_files))

        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)

        results: list[CommitMatch] = []
        for score, _dt, commit, matched_files in scored[:top_k]:
            commit_hash = str(commit["commit_hash"])
            diff_snippet = self.vcs.get_commit_diff(
                commit_hash, max_chars=self.max_diff_chars
            )
            results.append(
                CommitMatch(
                    commit_hash=commit_hash,
                    author=str(commit.get("author", "unknown")),
                    timestamp=str(commit.get("timestamp", "")),
                    message=str(commit.get("message", "")),
                    matched_files=matched_files,
                    relevance_score=score,
                    diff_snippet=diff_snippet,
                )
            )
        return results
