"""Tests for live Docker, Git, Prometheus, and LogFallback adapters plus real stdio MCP."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from git import Actor, Repo
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from faultline_mcp.adapters.docker_adapter import DockerAdapter
from faultline_mcp.adapters.git_adapter import GitAdapter
from faultline_mcp.adapters.log_fallback_adapter import LogFallbackAdapter
from faultline_mcp.adapters.prom_adapter import PromAdapter
from faultline_mcp.adapters.registry import ResilientMetricsProvider
from faultline_mcp.core.correlator import CommitCorrelator
from faultline_mcp.core.interfaces import MetricsUnavailableError


class _StubRuntime:
    def __init__(self, logs: dict[str, str], envs: dict[str, dict[str, str]] | None = None) -> None:
        self._logs = logs
        self._envs = envs or {}

    def list_containers(self) -> list:
        return []

    def list_unhealthy(self) -> list:
        return []

    def get_logs(self, service: str, tail: int = 500, since_mins: int = 30) -> str:
        return self._logs.get(service, "")

    def get_env(self, service: str) -> dict[str, str]:
        return self._envs.get(service, {})


def test_git_adapter_and_correlator_on_real_repo(tmp_path: Path) -> None:
    repo = Repo.init(tmp_path)
    pricing = tmp_path / "services" / "pricing.py"
    readme = tmp_path / "README.md"
    pricing.parent.mkdir(parents=True)

    author = Actor("Alice", "alice@acme.dev")
    t0 = datetime(2026, 12, 17, 13, 0, 0, tzinfo=UTC)
    t1 = datetime(2026, 12, 17, 14, 5, 0, tzinfo=UTC)

    readme.write_text("# Demo\n", encoding="utf-8")
    pricing.write_text("def price(n):\n    return 100\n", encoding="utf-8")
    repo.index.add(["README.md", "services/pricing.py"])
    repo.index.commit("init repo", author=author, committer=author, commit_date=t0, author_date=t0)

    pricing.write_text("def price(n):\n    return 100 / n\n", encoding="utf-8")
    repo.index.add(["services/pricing.py"])
    bad_commit = repo.index.commit(
        "feat: divide by n", author=author, committer=author, commit_date=t1, author_date=t1
    )

    git_adapter = GitAdapter(str(tmp_path))
    assert set(git_adapter.list_tracked_files()) == {"README.md", "services/pricing.py"}

    correlator = CommitCorrelator(vcs=git_adapter, window_hours=24)
    matches = correlator.correlate(
        since_ts="2026-12-17T14:12:00Z",
        stack_files=["/app/services/pricing.py"],
        service="checkout-api",
    )
    assert len(matches) == 2
    assert matches[0].commit_hash == bad_commit.hexsha[:7]
    assert matches[0].matched_files == ["services/pricing.py"]
    assert "100 / n" in matches[0].diff_snippet


def test_prom_adapter_discovery_and_5xx_memory_spikes() -> None:
    now_ts = datetime.now(UTC).timestamp()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/label/__name__/values":
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": [
                        "up",
                        "http_requests_total",
                        "container_memory_working_set_bytes",
                        "container_spec_memory_limit_bytes",
                    ],
                },
            )
        if request.url.path == "/api/v1/query_range":
            query = request.url.params.get("query", "")
            if "http_requests_total" in query:
                return httpx.Response(
                    200,
                    json={
                        "status": "success",
                        "data": {
                            "resultType": "matrix",
                            "result": [
                                {
                                    "metric": {
                                        "__name__": "http_requests_total",
                                        "job": "checkout-api",
                                        "status": "500",
                                    },
                                    "values": [
                                        [now_ts - 600, "0.0"],
                                        [now_ts - 480, "0.05"],
                                        [now_ts - 360, "0.05"],
                                        [now_ts - 180, "14.2"],
                                        [now_ts - 60, "16.8"],
                                    ],
                                }
                            ],
                        },
                    },
                )
            if "container_spec_memory_limit_bytes" in query:
                return httpx.Response(
                    200,
                    json={
                        "status": "success",
                        "data": {
                            "resultType": "matrix",
                            "result": [
                                {
                                    "metric": {"container": "checkout-api"},
                                    "values": [[now_ts - 60, str(64 * 1024 * 1024)]],
                                }
                            ],
                        },
                    },
                )
            if "container_memory_working_set_bytes" in query:
                return httpx.Response(
                    200,
                    json={
                        "status": "success",
                        "data": {
                            "resultType": "matrix",
                            "result": [
                                {
                                    "metric": {"container": "checkout-api"},
                                    "values": [
                                        [now_ts - 300, str(16 * 1024 * 1024)],
                                        [now_ts - 60, str(63 * 1024 * 1024)],
                                    ],
                                }
                            ],
                        },
                    },
                )
        return httpx.Response(404)

    prom = PromAdapter("http://prom.local:9090", transport=httpx.MockTransport(handler))
    spikes = prom.find_error_spikes("checkout-api", window_mins=30)
    assert len(spikes) == 2
    assert all(s.source == "prometheus" for s in spikes)
    assert spikes[0].peak_rate == 16.8
    assert spikes[1].peak_rate > 95.0


def test_prom_fallback_to_log_bucketing() -> None:
    def failing_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    log_lines: list[str] = []
    base_dt = datetime(2026, 12, 17, 14, 0, 0, tzinfo=UTC)
    for m in range(6):
        ts = (base_dt + timedelta(minutes=m)).isoformat().replace("+00:00", "Z")
        log_lines.append(f"{ts} INFO GET /health 200")
    for m in range(6, 9):
        for s in range(8):
            ts = (base_dt + timedelta(minutes=m, seconds=s * 5)).isoformat().replace("+00:00", "Z")
            log_lines.append(f"{ts} ERROR Exception HTTP 500 failure #{s}")

    runtime = _StubRuntime(logs={"checkout-api": "\n".join(log_lines)})
    prom = PromAdapter("http://unreachable:9090", transport=httpx.MockTransport(failing_handler))
    fallback = LogFallbackAdapter(runtime=runtime)
    resilient = ResilientMetricsProvider(primary=prom, fallback=fallback)

    spikes = resilient.find_error_spikes("checkout-api", window_mins=30)
    assert resilient.last_fallback_used is True
    assert resilient.last_source == "log_fallback"
    assert len(spikes) == 1
    assert spikes[0].source == "log_fallback"
    assert spikes[0].peak_rate == 8.0
    assert spikes[0].baseline_rate == 0.0
    assert spikes[0].spike_start == "2026-12-17T14:06:00Z"


def test_prom_raises_when_no_matching_metrics() -> None:
    def empty_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/label/__name__/values":
            return httpx.Response(200, json={"status": "success", "data": ["up", "go_goroutines"]})
        return httpx.Response(404)

    prom = PromAdapter("http://prom.local:9090", transport=httpx.MockTransport(empty_handler))
    with pytest.raises(MetricsUnavailableError):
        prom.find_error_spikes("checkout-api")


def test_docker_adapter_read_only_inspection() -> None:
    class _FakeContainer:
        def __init__(
            self,
            cid: str,
            name: str,
            status: str,
            exit_code: int,
            oom_killed: bool,
            restart_count: int,
            labels: dict[str, str] | None = None,
            env: list[str] | None = None,
            logs_bytes: bytes = b"",
        ) -> None:
            self.id = cid
            self.name = name
            self.status = status
            self.labels = labels or {}
            self._logs_bytes = logs_bytes
            self.attrs = {
                "State": {
                    "Status": status,
                    "ExitCode": exit_code,
                    "OOMKilled": oom_killed,
                    "StartedAt": "2026-12-17T14:00:00Z",
                    "FinishedAt": (
                        "0001-01-01T00:00:00Z"
                        if status == "running"
                        else "2026-12-17T14:10:00Z"
                    ),
                    "Error": "",
                },
                "RestartCount": restart_count,
                "Config": {"Env": env or []},
            }

        def logs(self, **_kwargs) -> bytes:
            return self._logs_bytes

    fake_containers = [
        _FakeContainer(
            cid="1111aaaa",
            name="healthy-nginx",
            status="running",
            exit_code=0,
            oom_killed=False,
            restart_count=0,
        ),
        _FakeContainer(
            cid="2222bbbb",
            name="demo-worker-pdf-1",
            status="exited",
            exit_code=137,
            oom_killed=True,
            restart_count=1,
            labels={"com.docker.compose.service": "worker-pdf"},
            env=["DATABASE_URL=postgres://u:p=1@db/app", "PORT=8000"],
            logs_bytes=b"2026-12-17T14:09:59Z WARNING memory high\n",
        ),
        _FakeContainer(
            cid="3333cccc",
            name="demo-checkout-api-1",
            status="running",
            exit_code=0,
            oom_killed=False,
            restart_count=3,
            labels={"com.docker.compose.service": "checkout-api"},
        ),
    ]

    adapter = DockerAdapter()
    adapter._client = SimpleNamespace(
        containers=SimpleNamespace(list=lambda all=True: fake_containers)  # noqa: A002
    )

    unhealthy = adapter.list_unhealthy()
    assert [u.name for u in unhealthy] == ["demo-worker-pdf-1", "demo-checkout-api-1"]
    assert unhealthy[0].oom_killed is True
    assert unhealthy[0].finished_at == "2026-12-17T14:10:00Z"
    assert unhealthy[1].finished_at is None

    all_containers = adapter.list_containers()
    assert {c.name for c in all_containers} == {
        "healthy-nginx",
        "demo-worker-pdf-1",
        "demo-checkout-api-1",
    }
    by_name = {c.name: c for c in all_containers}
    assert by_name["demo-worker-pdf-1"].service == "worker-pdf"
    assert by_name["healthy-nginx"].service == "healthy-nginx"

    # Compose service label resolution
    env = adapter.get_env("worker-pdf")
    assert env == {"DATABASE_URL": "postgres://u:p=1@db/app", "PORT": "8000"}
    assert "memory high" in adapter.get_logs("worker-pdf")


@pytest.mark.asyncio
async def test_live_server_tools_with_stubbed_docker(tmp_path: Path, monkeypatch) -> None:
    from faultline_mcp.config import FaultlineConfig
    from faultline_mcp.server import create_server

    (tmp_path / ".env.example").write_text("PORT=8000\nAPI_KEY=secret\n", encoding="utf-8")

    class _FakeContainer:
        def __init__(self) -> None:
            self.id = "abc123456"
            self.name = "vote-api-1"
            self.status = "running"
            self.labels = {"com.docker.compose.service": "api"}
            self.attrs = {
                "State": {
                    "Status": "running",
                    "ExitCode": 0,
                    "OOMKilled": False,
                    "StartedAt": "2026-12-17T14:00:00Z",
                    "FinishedAt": "0001-01-01T00:00:00Z",
                    "Error": "",
                },
                "RestartCount": 0,
                "Config": {"Env": ["PORT=8000", "API_KEY=live_secret_123"]},
            }

        def logs(self, **_kwargs) -> bytes:
            return (
                b"2026-12-17T14:10:00Z INFO GET /health 200\n"
                b"2026-12-17T14:12:00Z ERROR token=secret_inline_token_999\n"
                b"2026-12-17T14:12:00Z Traceback (most recent call last):\n"
                b'2026-12-17T14:12:00Z   File "/app/vote/app.py", line 17, in vote\n'
                b"2026-12-17T14:12:00Z     raise RuntimeError('boom')\n"
                b"2026-12-17T14:12:00Z RuntimeError: boom\n"
            )

    fake_adapter = DockerAdapter()
    fake_adapter._client = SimpleNamespace(
        containers=SimpleNamespace(list=lambda all=True: [_FakeContainer()])  # noqa: A002
    )
    monkeypatch.setattr(
        "faultline_mcp.adapters.docker_adapter.DockerAdapter",
        lambda **_kwargs: fake_adapter,
    )

    server = create_server(FaultlineConfig(mock=False, repo_path=str(tmp_path)))

    services_res = await server.call_tool("list_services", {})
    services = services_res.structured_content
    assert services["containers"] == [
        {
            "name": "vote-api-1",
            "service": "api",
            "status": "running",
            "exit_code": 0,
            "oom_killed": False,
            "restart_count": 0,
        }
    ]
    assert services["env_files"] == [".env.example"]

    logs_res = await server.call_tool("get_container_logs", {"service": "api"})
    logs = logs_res.structured_content
    assert "/app/vote/app.py" in logs["stack_files"]
    assert "secret_inline_token_999" not in logs["summary_text"]
    assert logs["dropped_lines"] >= 1

    missing_res = await server.call_tool("get_container_logs", {"service": "nope"})
    missing = missing_res.structured_content
    assert "error" in missing
    assert missing["available_containers"] == ["vote-api-1"]

    diff_err_res = await server.call_tool(
        "diff_env_configs", {"service_a": "api", "target_b": ".env.missing"}
    )
    diff_err = diff_err_res.structured_content
    assert "error" in diff_err
    assert diff_err["available_env_files"] == [".env.example"]
    assert diff_err["available_containers"] == ["vote-api-1"]


@pytest.mark.asyncio
async def test_stdio_subprocess_handshake_and_triage() -> None:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "faultline_mcp.server", "--mock", "--scenario", "bad_commit"],
    )
    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            tools_res = await session.list_tools()
            assert {t.name for t in tools_res.tools} == {
                "list_services",
                "get_container_logs",
                "find_error_spikes",
                "correlate_recent_commits",
                "diff_env_configs",
            }
            svc_res = await session.call_tool("list_services", {})
            svc_payload = json.loads(svc_res.content[0].text)
            assert svc_payload["containers"][0]["name"] == "checkout-api"

            logs_tool_res = await session.call_tool(
                "get_container_logs", {"service": "checkout-api"}
            )
            logs_tool_payload = json.loads(logs_tool_res.content[0].text)
            assert "/app/services/pricing.py" in logs_tool_payload["stack_files"]

            logs_res = await session.read_resource("docker://logs/checkout-api/tail")
            payload = json.loads(logs_res.contents[0].text)
            assert payload["unique_errors"] == 1
            assert "/app/services/pricing.py" in payload["extracted_files"]
