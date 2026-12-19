"""Strictly read-only Docker SDK RuntimeProvider adapter."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import docker
from docker.errors import DockerException

from faultline_mcp.core.models import ServiceStatus

_UNHEALTHY_STATES = {"exited", "restarting", "dead"}
_ZERO_DOCKER_TIME = "0001-01-01T00:00:00Z"


def _normalize_docker_ts(value: Any) -> str | None:
    if not value:
        return None
    text = str(value).strip()
    if not text or text.startswith("0001-01-01") or text == _ZERO_DOCKER_TIME:
        return None
    return text


class DockerAdapter:
    """Strictly read-only Docker runtime adapter (no exec, restart, stop, or mutate calls)."""

    def __init__(
        self,
        base_url: str | None = None,
        container_name_map: dict[str, str] | None = None,
    ) -> None:
        self.base_url = base_url
        self.container_name_map = container_name_map or {}
        self._client: docker.DockerClient | None = None

    def _get_client(self) -> docker.DockerClient:
        if self._client is None:
            try:
                if self.base_url:
                    self._client = docker.DockerClient(base_url=self.base_url)
                else:
                    self._client = docker.from_env()
            except DockerException as exc:
                raise RuntimeError(f"Failed to connect to Docker daemon: {exc}") from exc
        return self._client

    def _resolve_container(self, service: str) -> Any:
        if not service or not service.strip():
            raise LookupError("Docker container or service name must not be empty")
        client = self._get_client()
        target_name = self.container_name_map.get(service, service)
        containers = client.containers.list(all=True)

        # 1. Exact container name or ID prefix
        for container in containers:
            if container.name == target_name or container.id.startswith(target_name):
                return container

        # 2. Compose / app label match
        for container in containers:
            labels = container.labels or {}
            if (
                labels.get("com.docker.compose.service") == target_name
                or labels.get("app") == target_name
            ):
                return container

        # 3. Substring match on container name (e.g. demo-checkout-api-1 -> checkout-api)
        partial_matches = [c for c in containers if target_name in (c.name or "")]
        if partial_matches:
            partial_matches.sort(
                key=lambda c: (0 if str(c.status).lower() == "running" else 1, c.name)
            )
            return partial_matches[0]

        raise LookupError(f"Docker container or service '{service}' not found")

    def _to_service_status(self, container: Any) -> ServiceStatus:
        attrs = container.attrs or {}
        state = attrs.get("State", {})
        labels = container.labels or {}
        status = str(state.get("Status", container.status)).lower()
        exit_code = int(state.get("ExitCode", 0) or 0)
        oom_killed = bool(state.get("OOMKilled", False))
        restart_count = int(attrs.get("RestartCount", 0) or 0)

        error_msg = state.get("Error") or None
        if oom_killed and not error_msg:
            error_msg = f"OOMKilled (exit code {exit_code})"

        service_name = (
            labels.get("com.docker.compose.service") or labels.get("app") or container.name
        )
        return ServiceStatus(
            name=container.name,
            service=str(service_name),
            status=status,
            exit_code=exit_code,
            oom_killed=oom_killed,
            restart_count=restart_count,
            started_at=_normalize_docker_ts(state.get("StartedAt")),
            finished_at=_normalize_docker_ts(state.get("FinishedAt")),
            error=error_msg,
        )

    def list_containers(self) -> list[ServiceStatus]:
        """Return all containers known to Docker regardless of health state."""
        client = self._get_client()
        containers = client.containers.list(all=True)
        statuses = [self._to_service_status(container) for container in containers]
        statuses.sort(
            key=lambda s: (
                0 if s.oom_killed else 1,
                0 if s.status in _UNHEALTHY_STATES else 1,
                0 if s.exit_code != 0 else 1,
                -s.restart_count,
                s.name,
            )
        )
        return statuses

    def list_unhealthy(self) -> list[ServiceStatus]:
        """Return unhealthy containers (exited, restarting, dead, oom_killed, or restarts > 0)."""
        unhealthy = [
            status
            for status in self.list_containers()
            if (
                status.status in _UNHEALTHY_STATES
                or status.oom_killed
                or (status.status == "running" and status.restart_count > 0)
            )
        ]
        unhealthy.sort(
            key=lambda s: (
                0 if s.oom_killed else 1,
                0 if s.exit_code != 0 else 1,
                -s.restart_count,
                s.name,
            )
        )
        return unhealthy

    def get_logs(self, service: str, tail: int = 500, since_mins: int = 30) -> str:
        """Read container stdout/stderr logs strictly read-only."""
        container = self._resolve_container(service)
        since_dt = datetime.now(UTC) - timedelta(minutes=since_mins)
        raw_bytes = container.logs(tail=tail, since=since_dt, timestamps=True)
        decoded = (
            raw_bytes.decode("utf-8", errors="replace")
            if isinstance(raw_bytes, bytes)
            else str(raw_bytes)
        )

        # If an exited container stopped longer than since_mins ago, fall back to tail-only logs
        if not decoded.strip():
            state = (container.attrs or {}).get("State", {})
            if str(state.get("Status", "")).lower() in _UNHEALTHY_STATES:
                raw_bytes = container.logs(tail=tail, timestamps=True)
                decoded = (
                    raw_bytes.decode("utf-8", errors="replace")
                    if isinstance(raw_bytes, bytes)
                    else str(raw_bytes)
                )

        return decoded

    def get_env(self, service: str) -> dict[str, str]:
        """Extract environment variables configured on the container."""
        container = self._resolve_container(service)
        env_list = (container.attrs or {}).get("Config", {}).get("Env") or []
        env_dict: dict[str, str] = {}
        for item in env_list:
            entry = str(item)
            if "=" in entry:
                key, value = entry.split("=", 1)
                env_dict[key] = value
            elif entry:
                env_dict[entry] = ""
        return env_dict
