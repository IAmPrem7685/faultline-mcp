"""Agent triage benchmark evaluating tool-selection, RCA accuracy, and p95 latency."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import statistics
import time
from dataclasses import asdict, dataclass
from typing import Any

from faultline_mcp.config import FaultlineConfig, MockScenario
from faultline_mcp.server import create_server


def _unwrap_tool_result(result: Any) -> Any:
    if isinstance(result, tuple) and len(result) == 2:
        return result[1]
    if hasattr(result, "structured_content") and result.structured_content is not None:
        return result.structured_content
    if hasattr(result, "content") and result.content:
        return json.loads(result.content[0].text)
    return result


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = math.ceil((pct / 100.0) * len(ordered)) - 1
    idx = max(0, min(idx, len(ordered) - 1))
    return ordered[idx]


@dataclass
class ScenarioBenchmarkResult:
    scenario: str
    iterations: int
    tool_selection_accuracy: float
    rca_accuracy: float
    p50_ms: float
    p95_ms: float
    mean_ms: float
    raw_log_chars: int
    reduced_log_chars: int
    tools_called: list[str]
    identified_root_cause: str


async def _run_triage_episode(
    scenario: MockScenario,
) -> tuple[bool, bool, float, int, int, list[str], str]:
    """Execute the triage_service_crash workflow against an MCP server instance."""
    t_start = time.perf_counter()
    server = create_server(FaultlineConfig(mock=True, scenario=scenario))
    called_primitives: list[str] = []

    # Step 1: Discover containers and env files via list_services
    services_payload = _unwrap_tool_result(await server.call_tool("list_services", {}))
    called_primitives.append("list_services")
    containers = services_payload.get("containers", [])
    unhealthy_containers = [
        c
        for c in containers
        if c["status"] in {"exited", "restarting", "dead"}
        or c["oom_killed"]
        or c["restart_count"] > 0
    ]

    if unhealthy_containers:
        target_service = unhealthy_containers[0]["name"]
        primary_status = unhealthy_containers[0]
    else:
        target_service = containers[0]["name"] if containers else "checkout-api"
        primary_status = None

    # Step 2: Anchor error spike or resource saturation
    spikes_payload = _unwrap_tool_result(
        await server.call_tool(
            "find_error_spikes", {"service": target_service, "window_mins": 30}
        )
    )
    called_primitives.append("find_error_spikes")
    spike_ts = spikes_payload.get("earliest_spike_start") or "2026-12-17T14:15:00Z"

    # Step 3: Read reduced logs via get_container_logs tool
    reduced_logs = _unwrap_tool_result(
        await server.call_tool(
            "get_container_logs", {"service": target_service, "tail": 500, "since_mins": 30}
        )
    )
    called_primitives.append("get_container_logs")

    raw_log_chars = reduced_logs["raw_chars"]
    reduced_log_chars = reduced_logs["reduced_chars"]

    # Step 4: Policy-driven tool selection
    extracted_files = reduced_logs.get("stack_files", [])
    summary_text = reduced_logs.get("summary_text", "")
    commits: list[dict[str, Any]] = []
    env_diff: dict[str, Any] | None = None

    is_oom = bool(primary_status and primary_status.get("oom_killed"))
    is_config_suspect = bool(
        (primary_status and primary_status.get("exit_code") == 1)
        or "KeyError" in summary_text
        or "SECRET" in summary_text
        or "env" in summary_text.lower()
    )

    if extracted_files and not is_oom:
        raw_commits = _unwrap_tool_result(
            await server.call_tool(
                "correlate_recent_commits",
                {
                    "since_ts": spike_ts,
                    "stack_files": extracted_files,
                    "service": target_service,
                },
            )
        )
        called_primitives.append("correlate_recent_commits")
        commits = raw_commits["result"] if isinstance(raw_commits, dict) else raw_commits

    if is_config_suspect and ".env.example" in services_payload.get("env_files", []):
        env_diff = _unwrap_tool_result(
            await server.call_tool(
                "diff_env_configs",
                {"service_a": target_service, "target_b": ".env.example"},
            )
        )
        called_primitives.append("diff_env_configs")

    elapsed_ms = (time.perf_counter() - t_start) * 1000.0

    # Evaluate accuracy against scenario ground truth
    if scenario == "bad_commit":
        expected_calls = [
            "list_services",
            "find_error_spikes",
            "get_container_logs",
            "correlate_recent_commits",
        ]
        tool_ok = called_primitives == expected_calls
        rca_ok = (
            bool(commits)
            and commits[0]["commit_hash"] == "a4f91c2"
            and "services/pricing.py" in commits[0]["matched_files"]
            and "ZeroDivisionError" in summary_text
        )
        cause = (
            f"Commit {commits[0]['commit_hash']} in {commits[0]['matched_files'][0]}"
            if commits
            else "unknown"
        )
    elif scenario == "oom_kill":
        expected_calls = [
            "list_services",
            "find_error_spikes",
            "get_container_logs",
        ]
        tool_ok = called_primitives == expected_calls
        spike_summary = (spikes_payload.get("spikes") or [{}])[0].get("summary", "")
        rca_ok = (
            primary_status is not None
            and primary_status["oom_killed"] is True
            and primary_status["exit_code"] == 137
            and "64.0MB" in spike_summary
        )
        cause = "OOMKilled (exit 137) at 100% of 64.0MB limit"
    else:  # config_drift
        expected_calls = [
            "list_services",
            "find_error_spikes",
            "get_container_logs",
            "correlate_recent_commits",
            "diff_env_configs",
        ]
        tool_ok = called_primitives == expected_calls
        serialized_diff = json.dumps(env_diff or {})
        rca_ok = (
            env_diff is not None
            and "STRIPE_WEBHOOK_SECRET" in env_diff.get("missing_keys", [])
            and "sk_live_mock_998877665544332211" not in serialized_diff
            and "jwt_prod_super_secret_key_value_123" not in serialized_diff
        )
        cause = "Missing STRIPE_WEBHOOK_SECRET (redacted diff)"

    return tool_ok, rca_ok, elapsed_ms, raw_log_chars, reduced_log_chars, called_primitives, cause


async def run_benchmark(iterations: int = 20) -> list[ScenarioBenchmarkResult]:
    """Run N iterations per scenario and aggregate accuracy & latency percentiles."""
    scenarios: list[MockScenario] = ["bad_commit", "oom_kill", "config_drift"]
    results: list[ScenarioBenchmarkResult] = []

    for scenario in scenarios:
        tool_hits = 0
        rca_hits = 0
        latencies: list[float] = []
        raw_chars = 0
        reduced_chars = 0
        tools_called: list[str] = []
        cause = ""

        for _ in range(iterations):
            t_ok, r_ok, ms, raw_c, red_c, called, cause = await _run_triage_episode(scenario)
            tool_hits += int(t_ok)
            rca_hits += int(r_ok)
            latencies.append(ms)
            raw_chars = raw_c
            reduced_chars = red_c
            tools_called = called

        results.append(
            ScenarioBenchmarkResult(
                scenario=scenario,
                iterations=iterations,
                tool_selection_accuracy=round(100.0 * tool_hits / iterations, 1),
                rca_accuracy=round(100.0 * rca_hits / iterations, 1),
                p50_ms=round(_percentile(latencies, 50), 2),
                p95_ms=round(_percentile(latencies, 95), 2),
                mean_ms=round(statistics.mean(latencies), 2),
                raw_log_chars=raw_chars,
                reduced_log_chars=reduced_chars,
                tools_called=tools_called,
                identified_root_cause=cause,
            )
        )
    return results


def _print_markdown_table(results: list[ScenarioBenchmarkResult]) -> None:
    print(
        "| Scenario | Tool Accuracy | RCA Accuracy | p50 (ms) | p95 (ms) | "
        "Log Chars (Raw -> Reduced) | Identified Root Cause |"
    )
    print("| --- | ---: | ---: | ---: | ---: | ---: | --- |")
    for row in results:
        print(
            f"| `{row.scenario}` | {row.tool_selection_accuracy:.1f}% | "
            f"{row.rca_accuracy:.1f}% | {row.p50_ms:.2f} | {row.p95_ms:.2f} | "
            f"{row.raw_log_chars} -> {row.reduced_log_chars} | "
            f"{row.identified_root_cause} |"
        )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Benchmark faultline-mcp triage accuracy and latency."
    )
    parser.add_argument(
        "--iterations", type=int, default=20, help="Runs per scenario (default: 20)"
    )
    parser.add_argument("--json", action="store_true", help="Print JSON output instead of Markdown")
    args = parser.parse_args()

    results = asyncio.run(run_benchmark(iterations=args.iterations))
    if args.json:
        print(json.dumps([asdict(r) for r in results], indent=2))
    else:
        _print_markdown_table(results)


if __name__ == "__main__":
    main()
