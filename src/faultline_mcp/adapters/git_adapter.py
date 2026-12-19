"""Read-only GitPython VCS adapter for tracked files, commit history, and diffs."""

from __future__ import annotations

from datetime import UTC, timedelta

from git import GitCommandError, InvalidGitRepositoryError, NoSuchPathError, Repo

from faultline_mcp.core.correlator import parse_iso_timestamp


class GitAdapter:
    """Strictly read-only VCSProvider backed by a local Git repository."""

    def __init__(self, repo_path: str = ".") -> None:
        self.repo_path = repo_path
        self._repo: Repo | None = None

    def _get_repo(self) -> Repo:
        if self._repo is None:
            try:
                self._repo = Repo(self.repo_path, search_parent_directories=True)
            except (InvalidGitRepositoryError, NoSuchPathError) as exc:
                raise RuntimeError(
                    f"Could not open Git repository at '{self.repo_path}': {exc}"
                ) from exc
        return self._repo

    def list_tracked_files(self) -> list[str]:
        """Return all Git-tracked POSIX file paths."""
        repo = self._get_repo()
        raw = repo.git.ls_files()
        return [line.replace("\\", "/").strip() for line in raw.splitlines() if line.strip()]

    def get_recent_commits(self, since_ts: str, window_hours: int = 24) -> list[dict]:
        """Return commits within [since_ts - window_hours, since_ts] with changed files."""
        repo = self._get_repo()
        if not repo.head.is_valid():
            return []

        since_dt = parse_iso_timestamp(since_ts)
        after_dt = since_dt - timedelta(hours=window_hours)

        commits_out: list[dict] = []
        # Inspect recent history safely without mutating the repo
        for commit in repo.iter_commits("HEAD", max_count=500):
            committed_dt = commit.committed_datetime.astimezone(UTC)
            if committed_dt > since_dt:
                continue
            if committed_dt < after_dt:
                # Commit dates can occasionally skew across merges, so check a small margin
                if (after_dt - committed_dt) > timedelta(hours=2):
                    break
                continue

            try:
                changed_raw = repo.git.diff_tree(
                    "--no-commit-id", "--name-only", "-r", "--root", commit.hexsha
                )
                changed_files = [
                    line.replace("\\", "/").strip()
                    for line in changed_raw.splitlines()
                    if line.strip()
                ]
            except GitCommandError:
                changed_files = []

            author_str = (
                f"{commit.author.name} <{commit.author.email}>"
                if commit.author and commit.author.email
                else str(commit.author or "unknown")
            )
            commits_out.append(
                {
                    "commit_hash": commit.hexsha[:7],
                    "author": author_str,
                    "timestamp": committed_dt.isoformat().replace("+00:00", "Z"),
                    "message": commit.message.strip().splitlines()[0] if commit.message else "",
                    "changed_files": changed_files,
                }
            )

        return commits_out

    def get_commit_diff(self, commit_hash: str, max_chars: int = 1500) -> str:
        """Return a read-only git show patch truncated to max_chars."""
        repo = self._get_repo()
        diff_text = repo.git.show(commit_hash, "--stat", "--patch", "--unified=3")
        if len(diff_text) <= max_chars:
            return diff_text
        if max_chars <= 20:
            return diff_text[:max_chars]
        return diff_text[: max_chars - 16].rstrip() + "\n... [truncated]"
