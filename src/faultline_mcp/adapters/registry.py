"""Provider auto-discovery and resilient Prometheus-to-log fallback wiring."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from faultline_mcp.adapters.mock_adapter import MockAdapter
from faultline_mcp.config import FaultlineConfig
from faultline_mcp.core.interfaces import (
    MetricsProvider,
    MetricsUnavailableError,
    RuntimeProvider,
    VCSProvider,
)
from faultline_mcp.core.models import ErrorSpike


class ResilientMetricsProvider:
    """Queries Prometheus first and automatically falls back to 1-min log bucketing."""

    def __init__(
        self,
        primary: MetricsProvider | None,
        fallback: MetricsProvider,
    ) -> None:
        self.primary = primary
        self.fallback = fallback
        self.last_source: Literal["prometheus", "log_fallback"] = (
            "prometheus" if primary is not None else "log_fallback"
        )
        self.last_fallback_used: bool = primary is None
        self.last_fallback_reason: str | None = (
            "Prometheus URL is unconfigured" if primary is None else None
        )

    def find_error_spikes(self, service: str, window_mins: int = 30) -> list[ErrorSpike]:
        """Query primary metrics provider, falling back on error or missing metrics."""
        if self.primary is not None:
            try:
                spikes = self.primary.find_error_spikes(service, window_mins=window_mins)
                self.last_source = "prometheus"
                self.last_fallback_used = False
                self.last_fallback_reason = None
                return spikes
            except MetricsUnavailableError as exc:
                self.last_fallback_reason = str(exc)
            except Exception as exc:  # noqa: BLE001
                self.last_fallback_reason = f"Prometheus query failed: {exc}"

        self.last_source = "log_fallback"
        self.last_fallback_used = True
        return self.fallback.find_error_spikes(service, window_mins=window_mins)


@dataclass
class ProviderBundle:
    """Resolved provider instances for Runtime, Metrics, and VCS."""

    runtime: RuntimeProvider
    metrics: MetricsProvider
    vcs: VCSProvider
    mode: Literal["mock", "live"]


def build_providers(config: FaultlineConfig) -> ProviderBundle:
    """Instantiate Runtime, Metrics, and VCS providers from configuration."""
    if config.mock:
        mock = MockAdapter(scenario=config.scenario)
        return ProviderBundle(
            runtime=mock,
            metrics=mock,
            vcs=mock,
            mode="mock",
        )

    from faultline_mcp.adapters.docker_adapter import DockerAdapter
    from faultline_mcp.adapters.git_adapter import GitAdapter
    from faultline_mcp.adapters.log_fallback_adapter import LogFallbackAdapter
    from faultline_mcp.adapters.prom_adapter import PromAdapter

    runtime = DockerAdapter(
        base_url=config.docker_socket,
        container_name_map=config.container_name_map,
    )
    vcs = GitAdapter(repo_path=config.repo_path)
    prom = (
        PromAdapter(base_url=config.prom_url, timeout_secs=config.prom_timeout_secs)
        if config.prom_url
        else None
    )
    fallback = LogFallbackAdapter(runtime=runtime)
    metrics = ResilientMetricsProvider(primary=prom, fallback=fallback)

    return ProviderBundle(
        runtime=runtime,
        metrics=metrics,
        vcs=vcs,
        mode="live",
    )
