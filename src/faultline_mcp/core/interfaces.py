"""Provider-agnostic typing.Protocol interfaces for Runtime, Metrics, and VCS."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from faultline_mcp.core.models import ErrorSpike, ServiceStatus


class MetricsUnavailableError(RuntimeError):
    """Raised when a metrics backend is unreachable, unconfigured, or lacks matching metrics."""


@runtime_checkable
class RuntimeProvider(Protocol):
    """Read-only interface for container or workload runtime inspection."""

    def list_containers(self) -> list[ServiceStatus]:
        """Return all containers/services known to the runtime regardless of health."""
        ...

    def list_unhealthy(self) -> list[ServiceStatus]:
        """Return unhealthy containers/services (exited, restarting, dead, OOM, or restarts > 0)."""
        ...

    def get_logs(self, service: str, tail: int = 500, since_mins: int = 30) -> str:
        """Return raw container logs for the target service."""
        ...

    def get_env(self, service: str) -> dict[str, str]:
        """Return environment variables configured on the target service."""
        ...


@runtime_checkable
class MetricsProvider(Protocol):
    """Read-only interface for time-series error or resource spike detection."""

    def find_error_spikes(self, service: str, window_mins: int = 30) -> list[ErrorSpike]:
        """Identify error rate or saturation spikes for a service within window_mins."""
        ...


@runtime_checkable
class VCSProvider(Protocol):
    """Read-only interface for repository files, commit history, and diffs."""

    def list_tracked_files(self) -> list[str]:
        """Return all tracked file paths in the repository (POSIX relative)."""
        ...

    def get_recent_commits(self, since_ts: str, window_hours: int = 24) -> list[dict]:
        """Return recent commit metadata dictionaries prior to since_ts."""
        ...

    def get_commit_diff(self, commit_hash: str, max_chars: int = 1500) -> str:
        """Return a concise diff snippet for commit_hash capped at max_chars."""
        ...
