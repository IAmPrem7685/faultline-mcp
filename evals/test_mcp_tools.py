"""End-to-end MCP primitive tests in --mock mode across all 3 scenarios."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from faultline_mcp.config import FaultlineConfig, load_config
from faultline_mcp.server import create_server


def _unwrap_tool_result(result: Any) -> Any:
    if isinstance(result, tuple) and len(result) == 2:
        return result[1]
    if hasattr(result, "structured_content") and result.structured_content is not None:
        return result.structured_content
    if hasattr(result, "content") and result.content:
        return json.loads(result.content[0].text)
    return result


@pytest.mark.asyncio
async def test_mcp_surface_is_strictly_read_only() -> None:
    server = create_server(FaultlineConfig(mock=True, scenario="bad_commit"))

    tools = await server.list_tools()
    tool_names = {tool.name for tool in tools}
    assert tool_names == {
        "list_services",
        "get_container_logs",
        "find_error_spikes",
        "correlate_recent_commits",
        "diff_env_configs",
    }
    for tool in tools:
        assert tool.annotations is not None
        ro = getattr(
            tool.annotations, "read_only_hint", getattr(tool.annotations, "readOnlyHint", None)
        )
        dest = getattr(
            tool.annotations, "destructive_hint", getattr(tool.annotations, "destructiveHint", None)
        )
        idem = getattr(
            tool.annotations, "idempotent_hint", getattr(tool.annotations, "idempotentHint", None)
        )
        ow = getattr(
            tool.annotations, "open_world_hint", getattr(tool.annotations, "openWorldHint", None)
        )
        assert ro is True
        assert dest is False
        assert idem is True
        assert ow is False

    resources = await server.list_resources()
    assert {str(r.uri) for r in resources} == {"docker://containers/unhealthy"}

    templates = await server.list_resource_templates()
    template_uris = {
        getattr(t, "uri_template", getattr(t, "uriTemplate", None)) for t in templates
    }
    assert template_uris == {"docker://logs/{container}/tail"}

    prompts = await server.list_prompts()
    assert {p.name for p in prompts} == {"triage_service_crash"}


@pytest.mark.asyncio
async def test_scenario_bad_commit_end_to_end() -> None:
    server = create_server(FaultlineConfig(mock=True, scenario="bad_commit"))

    unhealthy_res = await server.read_resource("docker://containers/unhealthy")
    unhealthy = json.loads(unhealthy_res[0].content)
    assert unhealthy == []

    spikes_payload = _unwrap_tool_result(
        await server.call_tool("find_error_spikes", {"service": "checkout-api", "window_mins": 30})
    )
    assert spikes_payload["source"] == "prometheus"
    assert spikes_payload["spike_count"] == 1
    spike_ts = spikes_payload["earliest_spike_start"]
    assert spike_ts == "2026-12-17T14:12:00Z"

    logs_res = await server.read_resource("docker://logs/checkout-api/tail")
    reduced_logs = json.loads(logs_res[0].content)
    assert reduced_logs["unique_errors"] == 1
    assert "/app/services/pricing.py" in reduced_logs["extracted_files"]
    assert "ZeroDivisionError" in reduced_logs["summary_text"]
    assert len(reduced_logs["summary_text"]) <= 4000

    commits_payload = _unwrap_tool_result(
        await server.call_tool(
            "correlate_recent_commits",
            {
                "since_ts": spike_ts,
                "stack_files": reduced_logs["extracted_files"],
                "service": "checkout-api",
            },
        )
    )
    commits = commits_payload["result"] if isinstance(commits_payload, dict) else commits_payload
    assert commits[0]["commit_hash"] == "a4f91c2"
    assert "services/pricing.py" in commits[0]["matched_files"]


@pytest.mark.asyncio
async def test_scenario_oom_kill_end_to_end() -> None:
    server = create_server(FaultlineConfig(mock=True, scenario="oom_kill"))

    unhealthy_res = await server.read_resource("docker://containers/unhealthy")
    unhealthy = json.loads(unhealthy_res[0].content)
    assert len(unhealthy) == 1
    assert unhealthy[0]["name"] == "worker-pdf"
    assert unhealthy[0]["exit_code"] == 137
    assert unhealthy[0]["oom_killed"] is True

    logs_res = await server.read_resource("docker://logs/worker-pdf/tail")
    reduced_logs = json.loads(logs_res[0].content)
    assert reduced_logs["unique_errors"] == 0
    assert reduced_logs["extracted_files"] == []

    spikes_payload = _unwrap_tool_result(
        await server.call_tool("find_error_spikes", {"service": "worker-pdf", "window_mins": 30})
    )
    assert spikes_payload["source"] == "prometheus"
    assert spikes_payload["spikes"][0]["peak_rate"] == 100.0
    assert "64.0MB" in spikes_payload["spikes"][0]["summary"]


@pytest.mark.asyncio
async def test_scenario_config_drift_end_to_end(tmp_path: Path) -> None:
    env_example = tmp_path / ".env.example"
    env_example.write_text(
        "APP_ENV=production\n"
        "PORT=8000\n"
        "LOG_LEVEL=INFO\n"
        "DATABASE_URL=postgresql://checkout:example@db:5432/checkout\n"
        "STRIPE_API_KEY=sk_test_example\n"
        "STRIPE_WEBHOOK_SECRET=whsec_real_example_value_never_leak\n"
        "JWT_SECRET=jwt_example\n",
        encoding="utf-8",
    )

    server = create_server(
        FaultlineConfig(mock=True, scenario="config_drift", repo_path=str(tmp_path))
    )

    unhealthy_res = await server.read_resource("docker://containers/unhealthy")
    unhealthy = json.loads(unhealthy_res[0].content)
    assert unhealthy[0]["status"] == "restarting"
    assert unhealthy[0]["exit_code"] == 1
    assert unhealthy[0]["restart_count"] == 7

    logs_res = await server.read_resource("docker://logs/checkout-api/tail")
    reduced_logs = json.loads(logs_res[0].content)
    assert "STRIPE_WEBHOOK_SECRET" in reduced_logs["summary_text"]

    diff_payload = _unwrap_tool_result(
        await server.call_tool(
            "diff_env_configs", {"service_a": "checkout-api", "target_b": ".env.example"}
        )
    )
    assert "STRIPE_WEBHOOK_SECRET" in diff_payload["missing_keys"]

    serialized = json.dumps(diff_payload)
    assert "whsec_real_example_value_never_leak" not in serialized
    assert "sk_live_mock_998877665544332211" not in serialized
    assert "jwt_prod_super_secret_key_value_123" not in serialized

    missing_entry = next(
        d for d in diff_payload["diffs"] if d["key"] == "STRIPE_WEBHOOK_SECRET"
    )
    assert missing_entry["status"] == "missing"
    assert missing_entry["service_a_value"] == "<MISSING>"
    assert missing_entry["redacted"] is True

    prompt = await server.get_prompt("triage_service_crash", {"service": "checkout-api"})
    prompt_text = prompt.messages[0].content.text
    assert "list_services()" in prompt_text
    assert 'find_error_spikes(service="checkout-api")' in prompt_text
    assert 'get_container_logs(service="checkout-api")' in prompt_text
    assert "correlate_recent_commits" in prompt_text
    assert "diff_env_configs" in prompt_text


@pytest.mark.asyncio
async def test_list_services_and_get_container_logs_mock(tmp_path: Path) -> None:
    server = create_server(
        FaultlineConfig(mock=True, scenario="bad_commit", repo_path=str(tmp_path))
    )
    services = _unwrap_tool_result(await server.call_tool("list_services", {}))
    assert services["containers"] == [
        {
            "name": "checkout-api",
            "service": "checkout-api",
            "status": "running",
            "exit_code": 0,
            "oom_killed": False,
            "restart_count": 0,
        }
    ]
    assert services["env_files"] == []

    logs_payload = _unwrap_tool_result(
        await server.call_tool(
            "get_container_logs",
            {"service": "checkout-api", "tail": 500, "since_mins": 30},
        )
    )
    assert "/app/services/pricing.py" in logs_payload["stack_files"]
    assert logs_payload["raw_chars"] > logs_payload["reduced_chars"]
    assert logs_payload["dropped_lines"] > 0
    assert logs_payload["reduced_chars"] == len(logs_payload["summary_text"])
    assert "ZeroDivisionError" in logs_payload["summary_text"]


@pytest.mark.asyncio
async def test_structured_errors_for_missing_targets(tmp_path: Path) -> None:
    server = create_server(
        FaultlineConfig(mock=True, scenario="config_drift", repo_path=str(tmp_path))
    )
    services = _unwrap_tool_result(await server.call_tool("list_services", {}))
    assert ".env.example" in services["env_files"]

    # Missing .env file in diff_env_configs
    missing_env = _unwrap_tool_result(
        await server.call_tool(
            "diff_env_configs", {"service_a": "checkout-api", "target_b": ".env.missing"}
        )
    )
    assert "error" in missing_env
    assert ".env.example" in missing_env["available_env_files"]
    assert "checkout-api" in missing_env["available_containers"]

    # Unknown target container in diff_env_configs
    missing_target = _unwrap_tool_result(
        await server.call_tool(
            "diff_env_configs", {"service_a": "checkout-api", "target_b": "ghost-svc"}
        )
    )
    assert "error" in missing_target
    assert "checkout-api-staging" in missing_target["available_containers"]

    # Unknown source container in diff_env_configs
    missing_src = _unwrap_tool_result(
        await server.call_tool(
            "diff_env_configs", {"service_a": "ghost-svc", "target_b": ".env.example"}
        )
    )
    assert "error" in missing_src
    assert "checkout-api" in missing_src["available_containers"]

    # Unknown service in get_container_logs and find_error_spikes
    bad_logs = _unwrap_tool_result(
        await server.call_tool("get_container_logs", {"service": "ghost-svc"})
    )
    assert "error" in bad_logs
    assert "checkout-api" in bad_logs["available_containers"]

    bad_spikes = _unwrap_tool_result(
        await server.call_tool("find_error_spikes", {"service": "ghost-svc"})
    )
    assert "error" in bad_spikes
    assert "checkout-api" in bad_spikes["available_containers"]

    # Malformed since_ts in correlate_recent_commits
    bad_ts = _unwrap_tool_result(
        await server.call_tool("correlate_recent_commits", {"since_ts": "not-a-timestamp"})
    )
    ts_err = bad_ts["result"] if "result" in bad_ts else bad_ts
    assert "error" in ts_err

    # Invalid Git repo in live mode
    live_server = create_server(FaultlineConfig(mock=False, repo_path=str(tmp_path)))
    bad_repo = _unwrap_tool_result(
        await live_server.call_tool(
            "correlate_recent_commits", {"since_ts": "2026-12-17T14:12:00Z"}
        )
    )
    repo_err = bad_repo["result"] if "result" in bad_repo else bad_repo
    assert "error" in repo_err


@pytest.mark.asyncio
async def test_scenario_config_drift_zero_config_mock_fallback(tmp_path: Path) -> None:
    """Verify diff_env_configs falls back to mock .env.example when absent on disk."""
    server = create_server(
        FaultlineConfig(mock=True, scenario="config_drift", repo_path=str(tmp_path))
    )
    diff_payload = _unwrap_tool_result(
        await server.call_tool(
            "diff_env_configs", {"service_a": "checkout-api", "target_b": ".env.example"}
        )
    )
    assert "STRIPE_WEBHOOK_SECRET" in diff_payload["missing_keys"]
    assert diff_payload["target_b_type"] == "env_file"



def test_config_cli_and_yaml_precedence(tmp_path: Path) -> None:
    cfg_file = tmp_path / "faultline.yaml"
    cfg_file.write_text(
        "repo_path: /tmp/custom-repo\n"
        "max_log_chars: 2500\n"
        "service_paths:\n"
        "  checkout-api: services/checkout\n",
        encoding="utf-8",
    )

    cfg = load_config(["--config", str(cfg_file), "--mock", "--scenario", "oom_kill"])
    assert cfg.repo_path == "/tmp/custom-repo"
    assert cfg.max_log_chars == 2500
    assert cfg.service_paths == {"checkout-api": ["services/checkout"]}
    assert cfg.mock is True
    assert cfg.scenario == "oom_kill"

    cfg_override = load_config(
        ["--config", str(cfg_file), "--repo", str(tmp_path), "--prom-url", "http://prom:9090"]
    )
    assert cfg_override.repo_path == str(tmp_path)
    assert cfg_override.prom_url == "http://prom:9090"
