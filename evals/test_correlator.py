"""Container-to-host path mapping and commit ranking tests."""

from __future__ import annotations

from faultline_mcp.core.correlator import (
    CommitCorrelator,
    map_container_path,
    map_stack_files_to_repo,
)


class _StubVCS:
    def __init__(
        self, tracked_files: list[str], commits: list[dict], diffs: dict[str, str]
    ) -> None:
        self._tracked_files = tracked_files
        self._commits = commits
        self._diffs = diffs

    def list_tracked_files(self) -> list[str]:
        return self._tracked_files

    def get_recent_commits(self, since_ts: str, window_hours: int = 24) -> list[dict]:
        return self._commits

    def get_commit_diff(self, commit_hash: str, max_chars: int = 1500) -> str:
        return self._diffs.get(commit_hash, "")[:max_chars]


def test_container_to_repo_path_mapping_and_monorepo_disambiguation() -> None:
    tracked = [
        "services/checkout/pricing.py",
        "services/billing/pricing.py",
        "apps/web/src/pay.ts",
        "backend/src/main/java/com/acme/checkout/PricingService.java",
    ]

    # Exact segment suffix matches checkout vs billing when service_prefixes specified
    assert map_container_path(
        "/app/pricing.py",
        tracked,
        service_prefixes=["services/checkout"],
    ) == ["services/checkout/pricing.py"]

    assert map_container_path("/usr/src/app/src/pay.ts", tracked) == ["apps/web/src/pay.ts"]
    assert map_container_path("/app/dist/pay.js", tracked) == ["apps/web/src/pay.ts"]
    assert map_container_path(
        "com/acme/checkout/PricingService.java",
        tracked,
    ) == ["backend/src/main/java/com/acme/checkout/PricingService.java"]

    mapped = map_stack_files_to_repo(
        ["/app/services/checkout/pricing.py", "/unknown/missing.py"],
        tracked,
    )
    assert mapped == ["services/checkout/pricing.py"]


def test_commit_ranking_prefers_file_overlap_then_temporal_proximity() -> None:
    tracked = [
        "services/checkout/pricing.py",
        "services/checkout/auth.py",
        "README.md",
    ]
    commits = [
        # After since_ts -> must be excluded
        {
            "commit_hash": "future1",
            "author": "bob",
            "timestamp": "2026-12-17T14:20:00Z",
            "message": "after spike",
            "changed_files": ["services/checkout/pricing.py"],
        },
        # Very recent, but NO stack file overlap
        {
            "commit_hash": "recent_unrelated",
            "author": "bob",
            "timestamp": "2026-12-17T14:11:30Z",
            "message": "docs: readme",
            "changed_files": ["README.md"],
        },
        # Touches stack file 8 mins before spike -> MUST rank #1
        {
            "commit_hash": "culprit1",
            "author": "alice",
            "timestamp": "2026-12-17T14:04:00Z",
            "message": "feat: discount calc",
            "changed_files": ["services/checkout/pricing.py"],
        },
        # Touches stack file 6 hours before spike -> ranks #2
        {
            "commit_hash": "older_overlap",
            "author": "alice",
            "timestamp": "2026-12-17T08:00:00Z",
            "message": "refactor: pricing",
            "changed_files": ["services/checkout/pricing.py"],
        },
        # Extra commits to verify top-5 limit
        {
            "commit_hash": "other1",
            "author": "carol",
            "timestamp": "2026-12-17T13:00:00Z",
            "message": "auth update",
            "changed_files": ["services/checkout/auth.py"],
        },
        {
            "commit_hash": "other2",
            "author": "carol",
            "timestamp": "2026-12-17T12:00:00Z",
            "message": "auth update 2",
            "changed_files": ["services/checkout/auth.py"],
        },
        {
            "commit_hash": "other3",
            "author": "carol",
            "timestamp": "2026-12-17T10:00:00Z",
            "message": "auth update 3",
            "changed_files": ["services/checkout/auth.py"],
        },
        # Outside 24h window -> must be excluded
        {
            "commit_hash": "stale_old",
            "author": "carol",
            "timestamp": "2026-12-16T10:00:00Z",
            "message": "too old",
            "changed_files": ["services/checkout/pricing.py"],
        },
    ]
    diffs = {c["commit_hash"]: f"diff for {c['commit_hash']}" for c in commits}

    correlator = CommitCorrelator(
        vcs=_StubVCS(tracked, commits, diffs),
        service_paths={"checkout-api": ["services/checkout"]},
        window_hours=24,
    )
    matches = correlator.correlate(
        since_ts="2026-12-17T14:12:00Z",
        stack_files=["/app/pricing.py"],
        service="checkout-api",
    )

    assert len(matches) == 5
    hashes = [m.commit_hash for m in matches]
    assert "future1" not in hashes
    assert "stale_old" not in hashes
    assert matches[0].commit_hash == "culprit1"
    assert matches[0].matched_files == ["services/checkout/pricing.py"]
    assert matches[1].commit_hash == "older_overlap"
    assert matches[0].relevance_score > matches[1].relevance_score > matches[2].relevance_score
    assert matches[0].diff_snippet == "diff for culprit1"
