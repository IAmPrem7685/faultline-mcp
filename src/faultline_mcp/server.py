"""FastMCP server exposing strictly read-only incident triage primitives and CLI."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from mcp.types import ToolAnnotations

try:
    from mcp.server.fastmcp import FastMCP

    _IS_MCP_V2 = False
except ModuleNotFoundError:
    from mcp.server.mcpserver import MCPServer as FastMCP

    _IS_MCP_V2 = True

from faultline_mcp.adapters.mock_adapter import MockAdapter
from faultline_mcp.adapters.registry import (
    ProviderBundle,
    ResilientMetricsProvider,
    build_providers,
)
from faultline_mcp.config import FaultlineConfig, load_config
from faultline_mcp.core.correlator import CommitCorrelator
from faultline_mcp.core.log_reducer import LogReducer, _fit_cap
from faultline_mcp.core.redactor import SecretRedactor, discover_env_files, parse_env_file

_READ_ONLY_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)


def _format_container_entry(status: Any) -> dict[str, Any]:
    return {
        "name": status.name,
        "service": status.service or status.name,
        "status": status.status,
        "exit_code": status.exit_code,
        "oom_killed": status.oom_killed,
        "restart_count": status.restart_count,
    }


def _resolve_target_b_env(
    target_b: str,
    config: FaultlineConfig,
    bundle: ProviderBundle,
) -> tuple[dict[str, str], str]:
    """Load environment variables from a local dotenv file or another container."""
    candidates = [Path(target_b)]
    if not Path(target_b).is_absolute():
        candidates.append(Path(config.repo_path) / target_b)

    for candidate in candidates:
        if candidate.is_file():
            return parse_env_file(candidate), "env_file"

    looks_like_file = (
        target_b.startswith(".env")
        or "/.env" in target_b
        or "\\.env" in target_b
        or "/" in target_b
        or "\\" in target_b
    )
    if looks_like_file:
        if isinstance(bundle.runtime, MockAdapter):
            mock_file = bundle.runtime.get_mock_env_file(target_b)
            if mock_file is not None:
                return mock_file, "env_file"
        raise FileNotFoundError(f"Environment file not found: {target_b}")

    return bundle.runtime.get_env(target_b), "container"


def create_server(config: FaultlineConfig | None = None) -> FastMCP:
    """Create and configure a read-only FastMCP server instance."""
    cfg = config or FaultlineConfig()
    bundle = build_providers(cfg)
    reducer = LogReducer(max_log_chars=cfg.max_log_chars)
    redactor = SecretRedactor(extra_patterns=cfg.redactor_patterns)
    correlator = CommitCorrelator(
        vcs=bundle.vcs,
        service_paths=cfg.service_paths,
        window_hours=cfg.commit_window_hours,
    )

    def _available_env_files() -> list[str]:
        discovered = discover_env_files(cfg.repo_path, max_depth=2)
        if isinstance(bundle.runtime, MockAdapter):
            return sorted(set(discovered) | set(bundle.runtime.list_mock_env_files()))
        return discovered

    def _safe_container_records() -> tuple[list[dict[str, Any]], str | None]:
        try:
            statuses = bundle.runtime.list_containers()
        except Exception as exc:  # noqa: BLE001
            return [], str(exc)
        return [_format_container_entry(status) for status in statuses], None

    def _safe_available_containers() -> list[str]:
        records, _err = _safe_container_records()
        return [record["name"] for record in records]

    def _redact_and_cap_log_text(text: str) -> str:
        return _fit_cap(redactor.redact_text(text), cfg.max_log_chars)

    mcp = (
        FastMCP("faultline-mcp")
        if _IS_MCP_V2
        else FastMCP("faultline-mcp", host="127.0.0.1", port=cfg.port)
    )

    @mcp.resource(
        "docker://containers/unhealthy",
        name="unhealthy_containers",
        description=(
            "JSON list of ServiceStatus for exited, restarting, dead, "
            "OOMKilled, or restarting containers."
        ),
        mime_type="application/json",
    )
    def get_unhealthy_containers() -> str:
        statuses = bundle.runtime.list_unhealthy()
        payload = [status.model_dump() for status in statuses]
        return json.dumps(payload, indent=2)

    @mcp.resource(
        "docker://logs/{container}/tail",
        name="container_logs_tail",
        description="Deduplicated, noise-filtered container logs with extracted stack-trace paths.",
        mime_type="application/json",
    )
    def get_container_logs_tail(container: str) -> str:
        raw_logs = bundle.runtime.get_logs(
            service=container,
            tail=cfg.log_tail_lines,
            since_mins=cfg.log_since_mins,
        )
        reduced = reducer.reduce(
            raw_logs=raw_logs,
            service=container,
            max_log_chars=cfg.max_log_chars,
        )
        safe_reduced = reduced.model_copy(
            update={"summary_text": _redact_and_cap_log_text(reduced.summary_text)}
        )
        return safe_reduced.model_dump_json(indent=2)

    @mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
    def list_services() -> dict[str, Any]:
        """List discovered containers (names, services, statuses) and repo .env* files."""
        containers, runtime_error = _safe_container_records()
        payload: dict[str, Any] = {
            "containers": containers,
            "env_files": _available_env_files(),
        }
        if runtime_error is not None:
            payload["error"] = runtime_error
        return payload

    @mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
    def get_container_logs(
        service: str,
        tail: int = 500,
        since_mins: int = 30,
    ) -> dict[str, Any]:
        """Fetch, redact, deduplicate, and extract stack_files from a service's container logs."""
        if tail < 1 or since_mins < 1:
            return {
                "error": "tail and since_mins must both be >= 1",
                "service": service,
                "available_containers": _safe_available_containers(),
            }
        try:
            raw_logs = bundle.runtime.get_logs(
                service=service,
                tail=tail,
                since_mins=since_mins,
            )
        except (LookupError, RuntimeError, ValueError) as exc:
            return {
                "error": str(exc),
                "service": service,
                "available_containers": _safe_available_containers(),
            }

        reduced = reducer.reduce(
            raw_logs=raw_logs,
            service=service,
            max_log_chars=cfg.max_log_chars,
        )
        safe_summary = _redact_and_cap_log_text(reduced.summary_text)
        return {
            "service": reduced.service,
            "summary_text": safe_summary,
            "stack_files": reduced.extracted_files,
            "extracted_files": reduced.extracted_files,
            "raw_chars": len(raw_logs),
            "reduced_chars": len(safe_summary),
            "dropped_lines": reduced.dropped_lines,
            "total_raw_lines": reduced.total_raw_lines,
            "unique_errors": reduced.unique_errors,
        }

    @mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
    def find_error_spikes(service: str, window_mins: int = 30) -> dict[str, Any]:
        """Detect error or memory spikes via Prometheus, falling back to 1-min log bucketing."""
        if window_mins < 1:
            return {
                "error": "window_mins must be >= 1",
                "service": service,
                "available_containers": _safe_available_containers(),
            }
        try:
            spikes = bundle.metrics.find_error_spikes(service=service, window_mins=window_mins)
        except (LookupError, RuntimeError, ValueError) as exc:
            return {
                "error": str(exc),
                "service": service,
                "available_containers": _safe_available_containers(),
            }

        fallback_used = False
        fallback_reason: str | None = None
        if isinstance(bundle.metrics, ResilientMetricsProvider):
            source: str = bundle.metrics.last_source
            fallback_used = bundle.metrics.last_fallback_used
            fallback_reason = bundle.metrics.last_fallback_reason
        elif spikes:
            source = spikes[0].source
            fallback_used = source == "log_fallback"
        else:
            source = "none"

        earliest_start = min((s.spike_start for s in spikes), default=None)
        return {
            "service": service,
            "window_mins": window_mins,
            "source": source,
            "fallback_used": fallback_used,
            "fallback_reason": fallback_reason,
            "spike_count": len(spikes),
            "earliest_spike_start": earliest_start,
            "spikes": [spike.model_dump() for spike in spikes],
        }

    @mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
    def correlate_recent_commits(
        since_ts: str,
        stack_files: list[str] | None = None,
        service: str | None = None,
    ) -> list[dict[str, Any]] | dict[str, Any]:
        """Map container stack paths to repo files and rank top 5 commits before since_ts."""
        try:
            matches = correlator.correlate(
                since_ts=since_ts,
                stack_files=stack_files,
                service=service,
                top_k=5,
            )
        except (ValueError, RuntimeError, LookupError, OSError) as exc:
            return {
                "error": str(exc),
                "since_ts": since_ts,
                "repo_path": cfg.repo_path,
            }
        return [match.model_dump() for match in matches]

    @mcp.tool(annotations=_READ_ONLY_ANNOTATIONS)
    def diff_env_configs(service_a: str, target_b: str) -> dict[str, Any]:
        """Compare service_a env vars against a container or .env file with secret redaction."""
        try:
            env_a = bundle.runtime.get_env(service_a)
        except (LookupError, RuntimeError, ValueError) as exc:
            return {
                "error": str(exc),
                "service_a": service_a,
                "target_b": target_b,
                "available_containers": _safe_available_containers(),
                "available_env_files": _available_env_files(),
            }

        try:
            env_b, target_b_type = _resolve_target_b_env(target_b, cfg, bundle)
        except (FileNotFoundError, LookupError, OSError, RuntimeError, ValueError) as exc:
            return {
                "error": str(exc),
                "service_a": service_a,
                "target_b": target_b,
                "available_env_files": _available_env_files(),
                "available_containers": _safe_available_containers(),
            }

        entries, unchanged_count = redactor.diff_envs(env_a, env_b)

        missing_keys = [e.key for e in entries if e.status == "missing"]
        changed_keys = [e.key for e in entries if e.status == "changed"]
        added_keys = [e.key for e in entries if e.status == "added"]

        return {
            "service_a": service_a,
            "target_b": target_b,
            "target_b_type": target_b_type,
            "total_diffs": len(entries),
            "unchanged_count": unchanged_count,
            "missing_keys": missing_keys,
            "changed_keys": changed_keys,
            "added_keys": added_keys,
            "diffs": [entry.model_dump() for entry in entries],
        }

    @mcp.prompt()
    def triage_service_crash(service: str) -> str:
        """Structured multi-step root-cause analysis (RCA) workflow for a failing service."""
        return (
            f"Perform a strictly read-only incident triage and root-cause analysis "
            f"for service '{service}'.\n"
            "Follow these exact steps in order:\n"
            "1. Call tool `list_services()` first if container names, service names, "
            "or `.env*` file targets are unknown.\n"
            f'2. Call tools `find_error_spikes(service="{service}")` and '
            f'`get_container_logs(service="{service}")` to obtain both the `spike_start` '
            "timestamp and deduplicated `stack_files` (optionally check "
            "`docker://containers/unhealthy` for exit codes and `oom_killed`).\n"
            "3. Call tool `correlate_recent_commits(since_ts, stack_files, service)` using the "
            "spike timestamp (or container finished_at/started_at if spike_start is absent) "
            "and `stack_files`.\n"
            "4. If a startup crash, missing environment variable, or config error is suspected, "
            f'call `diff_env_configs(service_a="{service}", target_b=...)` ONLY against '
            "discovered `env_files` or sibling `containers` returned by `list_services()`.\n"
            "5. Output a concise Root Cause Analysis with sections:\n"
            "   - **Symptom**\n"
            "   - **Timeline**\n"
            "   - **Root Cause**\n"
            "   - **Evidence**\n"
            "   - **Recommended Rollback/Fix**"
        )

    return mcp


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint for `faultline-mcp`."""
    config = load_config(argv)
    server = create_server(config)
    transport = "streamable-http" if config.transport == "http" else "stdio"
    if transport == "streamable-http" and _IS_MCP_V2:
        server.run(transport=transport, host="127.0.0.1", port=config.port)
    else:
        server.run(transport=transport)


if __name__ == "__main__":
    main()
