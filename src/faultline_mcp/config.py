"""Configuration loader combining CLI flags and optional faultline.yaml."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator

MockScenario = Literal["bad_commit", "oom_kill", "config_drift"]
TransportMode = Literal["stdio", "http"]


class FaultlineConfig(BaseModel):
    """Runtime configuration for faultline-mcp."""

    repo_path: str = "."
    prom_url: str | None = None
    config_path: str | None = None
    mock: bool = False
    scenario: MockScenario = "bad_commit"
    transport: TransportMode = "stdio"
    port: int = 8000

    docker_socket: str | None = None
    max_log_chars: int = Field(default=4000, ge=50)
    log_tail_lines: int = Field(default=500, ge=1)
    log_since_mins: int = Field(default=30, ge=1)
    spike_window_mins: int = Field(default=30, ge=1)
    commit_window_hours: int = Field(default=24, ge=1)
    prom_timeout_secs: float = Field(default=5.0, gt=0.0)
    service_paths: dict[str, list[str]] = Field(default_factory=dict)
    container_name_map: dict[str, str] = Field(default_factory=dict)
    redactor_patterns: list[str] = Field(default_factory=list)

    @field_validator("service_paths", mode="before")
    @classmethod
    def _normalize_service_paths(cls, value: Any) -> dict[str, list[str]]:
        if not value:
            return {}
        normalized: dict[str, list[str]] = {}
        for service, paths in dict(value).items():
            raw_list = [paths] if isinstance(paths, str) else list(paths)
            cleaned = [p.replace("\\", "/").strip("/") for p in raw_list if str(p).strip("/")]
            if cleaned:
                normalized[str(service)] = cleaned
        return normalized


def build_arg_parser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for faultline-mcp."""
    parser = argparse.ArgumentParser(
        prog="faultline-mcp",
        description="Read-only MCP server for automated incident triage and root-cause analysis.",
    )
    parser.add_argument(
        "--repo",
        dest="repo_path",
        default=None,
        help="Path to local Git repository (default: . or repo_path in faultline.yaml)",
    )
    parser.add_argument(
        "--prom-url",
        dest="prom_url",
        default=None,
        help="Optional Prometheus base URL (e.g. http://localhost:9090)",
    )
    parser.add_argument(
        "--config",
        dest="config_path",
        default=None,
        help="Path to YAML configuration file (default: faultline.yaml if present)",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        default=False,
        help="Enable built-in MockAdapter without Docker, Git, or Prometheus",
    )
    parser.add_argument(
        "--scenario",
        choices=["bad_commit", "oom_kill", "config_drift"],
        default="bad_commit",
        help="Seeded incident scenario used with --mock (default: bad_commit)",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default="stdio",
        help="MCP transport protocol: stdio or streamable-http (default: stdio)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Port for streamable-http transport (default: 8000)",
    )
    return parser


def _load_yaml_file(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        loaded = yaml.safe_load(handle) or {}
    if not isinstance(loaded, dict):
        raise ValueError(f"Expected YAML mapping in {path}, got {type(loaded).__name__}")
    return loaded


def load_config(argv: list[str] | None = None) -> FaultlineConfig:
    """Resolve configuration from CLI flags and optional faultline.yaml."""
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    repo_hint = Path(args.repo_path) if args.repo_path is not None else Path(".")
    yaml_data: dict[str, Any] = {}
    resolved_config_path: str | None = None

    if args.config_path is not None:
        cfg_file = Path(args.config_path)
        if not cfg_file.is_file():
            raise FileNotFoundError(f"Configuration file not found: {cfg_file}")
        yaml_data = _load_yaml_file(cfg_file)
        resolved_config_path = str(cfg_file)
    else:
        for candidate in (Path("faultline.yaml"), repo_hint / "faultline.yaml"):
            if candidate.is_file():
                yaml_data = _load_yaml_file(candidate)
                resolved_config_path = str(candidate)
                break

    merged: dict[str, Any] = dict(yaml_data)
    if args.repo_path is not None:
        merged["repo_path"] = args.repo_path
    elif "repo_path" not in merged:
        merged["repo_path"] = "."

    if args.prom_url is not None:
        merged["prom_url"] = args.prom_url

    merged["config_path"] = resolved_config_path
    merged["mock"] = bool(args.mock or merged.get("mock", False))
    merged["scenario"] = args.scenario
    merged["transport"] = args.transport
    merged["port"] = args.port

    return FaultlineConfig(**merged)
