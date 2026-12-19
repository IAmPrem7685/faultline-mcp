# faultline-mcp

[![PyPI version](https://img.shields.io/pypi/v/faultline-mcp.svg)](https://pypi.org/project/faultline-mcp/)
[![Python](https://img.shields.io/pypi/pyversions/faultline-mcp.svg)](https://pypi.org/project/faultline-mcp/)
[![MCP](https://img.shields.io/badge/MCP-Read--Only-blue.svg)](https://modelcontextprotocol.io/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](https://github.com/IAmPrem7685/faultline-mcp/blob/main/LICENSE)

A strictly **read-only, provider-agnostic Model Context Protocol (MCP) server** in Python (`>=3.11`) that automates incident triage and root-cause analysis (RCA) without giving AI agents shell access or leaking secrets.

`faultline-mcp` correlates three read-only data sources:

1. **Container Runtime State & Logs** — Docker SDK (extensible to Kubernetes/Podman)
2. **Metrics & Error Spikes** — Prometheus HTTP API with automatic fallback to 1-minute log-timestamp bucketing
3. **Version Control History** — Local Git via GitPython (extensible to GitHub/GitLab APIs)

Designed for zero hardcoding across arbitrary repositories, deterministic secret redaction, token-capped log deduplication, and instant offline evaluation via `--mock` mode.

---

## Real-World A/B Benchmark (`dockersamples/example-voting-app`)

Tested live on a 5-service Docker Compose stack (`vote`, `result`, `worker`, `redis`, `db`) with a staged `ZeroDivisionError` commit (`b38d6f3`) hidden alongside decoy commits:

| Metric | Raw Agent (No MCP) | `faultline-mcp` (Zero-Shell Mode) |
| :--- | :--- | :--- |
| **Shell Commands Executed** | **23** (`git`, `docker ps/logs/inspect/diff/exec`) | **0** |
| **Local Files Read** | **10** (`app.py`, `Program.cs`, `server.js`, 3× `Dockerfile`, compose files) | **0** |
| **Live Container Execution (`docker exec`)** | Yes (ran `sha256sum` inside live `vote` container) | **Never** (strictly read-only tools) |
| **Sandbox Escape Required?** | Yes (had to bypass sandbox for Docker socket) | **No** (scoped MCP server) |
| **Log Noise Sent to LLM** | Raw `docker logs --tail 200` + 4 sibling container logs | **403 lines → 1 deduplicated stack trace (`x15`)** |
| **Guilty Commit Attribution** | Manual `git log` / `git show` / `git diff` across 6 commands | **`0.8998`** (`b38d6f3`) vs. **`0.1498`** decoys in 1 call |
| **Secret Safety** | Plaintext `POSTGRES_PASSWORD` & `GPG_KEY` via `docker inspect` | **100% deterministic redaction** (`<SET (len=..., sha256=...)>`) |

---

## Architecture

```mermaid
flowchart LR
    Client["MCP Client (Cursor / Antigravity / Claude Desktop)"] --> Server["faultline-mcp (FastMCP / MCPServer)"]

    subgraph Surface["Strictly Read-Only MCP Surface"]
        T0["list_services()"]
        T1["get_container_logs()"]
        T2["find_error_spikes()"]
        T3["correlate_recent_commits()"]
        T4["diff_env_configs()"]
        R1["docker://containers/unhealthy"]
        R2["docker://logs/{container}/tail"]
        P1["triage_service_crash()"]
    end

    Server --> Surface

    subgraph Core["Core Engine"]
        LR["LogReducer\n(JSON/plaintext, stack dedup, 4k cap)"]
        SR["SecretRedactor\n(<SET len/sha256> / <MISSING>)"]
        CC["CommitCorrelator\n(container path -> git ls-files + time decay)"]
    end

    T1 --> LR
    R2 --> LR
    LR --> SR
    T3 --> CC
    T4 --> SR

    subgraph Adapters["Provider Protocols & Adapters"]
        Docker["DockerAdapter (RuntimeProvider)"]
        Prom["PromAdapter (MetricsProvider)"]
        LogFB["LogFallbackAdapter (1-min bucketing)"]
        Git["GitAdapter (VCSProvider)"]
        Mock["MockAdapter (--mock: 3 scenarios)"]
    end

    T0 --> Docker
    R1 --> Docker
    LR --> Docker
    SR --> Docker
    T2 --> Prom
    Prom -. "unreachable / no metrics" .-> LogFB
    CC --> Git
    Surface -. "--mock" .-> Mock
```

---

## Installation & Quickstart

### Run Instantly with `uvx` (Recommended)

```bash
# Try offline in --mock mode (no Docker / Git / Prometheus required)
# Scenarios: bad_commit (default), oom_kill, or config_drift
uvx faultline-mcp --mock --scenario bad_commit
uvx faultline-mcp --mock --scenario oom_kill
uvx faultline-mcp --mock --scenario config_drift
```

Or install via `pip`:

```bash
pip install faultline-mcp
```

### Run Against a Live Repository

```bash
# Local stdio transport (Prometheus is optional; falls back to log bucketing if omitted)
uvx faultline-mcp --repo /path/to/your/repo --prom-url http://localhost:9090

# Streamable HTTP transport (default port 8000)
uvx faultline-mcp --repo /path/to/your/repo --transport http --port 8000
```

---

## IDE & Client Configuration

### Cursor (`.cursor/mcp.json`) / Antigravity (`mcp_config.json`)

```json
{
  "mcpServers": {
    "faultline": {
      "command": "uvx",
      "args": [
        "faultline-mcp",
        "--repo",
        "/absolute/path/to/project",
        "--prom-url",
        "http://localhost:9090"
      ]
    }
  }
}
```

### Claude Desktop (`claude_desktop_config.json`)

```json
{
  "mcpServers": {
    "faultline": {
      "command": "uvx",
      "args": [
        "faultline-mcp",
        "--mock",
        "--scenario",
        "bad_commit"
      ]
    }
  }
}
```

---

## MCP Primitives (Strictly Read-Only)

`faultline-mcp` exposes **zero mutating operations** (no `docker restart`, `docker exec`, or `git revert`). All 5 tools carry `readOnlyHint=True`, `destructiveHint=False`, `idempotentHint=True`, and `openWorldHint=False`, and return structured actionable error dicts (listing `available_containers` / `available_env_files`) instead of opaque exceptions on missing targets or malformed inputs.

| Primitive | Name / URI | Description |
| :--- | :--- | :--- |
| Tool | `list_services()` | Lists discovered containers (`name`, `service`, `status`, exit/OOM/restart metadata) and repo `.env*` files (max depth 2, excluding `.git/`, `.venv/`, `node_modules/`). |
| Tool | `get_container_logs(service, tail=500, since_mins=30)` | Parses JSON/plaintext logs, scrubs inline secrets, drops `/health` & `/metrics` noise, collapses identical stack traces, caps `summary_text` at `max_log_chars`, and returns `summary_text`, `stack_files`, `raw_chars`, `reduced_chars`, and `dropped_lines`. |
| Tool | `find_error_spikes(service, window_mins=30)` | Auto-discovers Prometheus metrics matching `http_requests\|error\|5xx\|memory`. Falls back automatically to 1-minute log-line bucketing (`>3x` baseline) if Prometheus is unconfigured, unreachable, or has no matching series. |
| Tool | `correlate_recent_commits(since_ts, stack_files=None, service=None)` | Suffix-matches container stack paths (e.g., `/app/services/pricing.py`) against `git ls-files`, applies optional monorepo `service_paths`, and ranks top 5 commits before `since_ts` by file overlap + temporal proximity. |
| Tool | `diff_env_configs(service_a, target_b)` | Compares container env vars against another container or local `.env` file. Secrets are deterministically masked as `<SET (len=32, sha256=a1b2c3)>` or `<MISSING>`. |
| Resource | `docker://containers/unhealthy` | JSON list of `ServiceStatus` for `exited`, `restarting`, `dead`, `oom_killed=True`, or `restart_count > 0` containers. |
| Resource | `docker://logs/{container}/tail` | Backwards-compatible parameterized resource returning secret-scrubbed `ReducedLogs` JSON capped at `max_log_chars` (default `4000`). |
| Prompt | `triage_service_crash(service)` | Tool-first RCA prompt instructing agents to call `list_services()`, `find_error_spikes()`, `get_container_logs()`, `correlate_recent_commits()`, and (only against discovered targets) `diff_env_configs()`. |

---

## Configuration (`faultline.yaml`)

Copy [`faultline.example.yaml`](https://github.com/IAmPrem7685/faultline-mcp/blob/main/faultline.example.yaml) to `faultline.yaml` (auto-discovered in CWD or `--repo`, or passed explicitly via `--config`):

```yaml
repo_path: "."
prom_url: "http://localhost:9090"
max_log_chars: 4000

service_paths:
  checkout-api:
    - "services/checkout"
    - "demo/app"

redactor_patterns:
  - "STRIPE_.*"
  - "WEBHOOK_.*"
```

### CLI Flags

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--repo PATH` | `.` | Path to local Git repository |
| `--prom-url URL` | `None` | Optional Prometheus HTTP URL |
| `--config PATH` | `faultline.yaml` | Optional YAML configuration path |
| `--mock` | `false` | Enable built-in `MockAdapter` (no Docker/Git/Prom required) |
| `--scenario` | `bad_commit` | `bad_commit`, `oom_kill`, or `config_drift` (with `--mock`) |
| `--transport` | `stdio` | `stdio` or `http` (`streamable-http`) |
| `--port` | `8000` | Port used with `--transport http` |

---

## Custom Adapter Guide

All providers are defined as `typing.Protocol` interfaces in [`src/faultline_mcp/core/interfaces.py`](https://github.com/IAmPrem7685/faultline-mcp/blob/main/src/faultline_mcp/core/interfaces.py):

- **`RuntimeProvider`**: `list_containers()`, `list_unhealthy()`, `get_logs(service, tail, since_mins)`, `get_env(service)`
- **`MetricsProvider`**: `find_error_spikes(service, window_mins)`
- **`VCSProvider`**: `list_tracked_files()`, `get_recent_commits(since_ts, window_hours)`, `get_commit_diff(commit_hash, max_chars)`

To add Kubernetes, Podman, or GitHub support, implement the protocol methods in a new adapter module (e.g., `src/faultline_mcp/adapters/k8s_adapter.py`) and wire it in `build_providers()` inside [`src/faultline_mcp/adapters/registry.py`](https://github.com/IAmPrem7685/faultline-mcp/blob/main/src/faultline_mcp/adapters/registry.py):

```python
from faultline_mcp.core.models import ServiceStatus

class K8sRuntimeAdapter:
    def list_containers(self) -> list[ServiceStatus]:
        # Query CoreV1Api pod container statuses across all states
        ...

    def list_unhealthy(self) -> list[ServiceStatus]:
        # Query CoreV1Api pod container statuses (Waiting/Terminated/OOMKilled)
        ...

    def get_logs(self, service: str, tail: int = 500, since_mins: int = 30) -> str:
        # Call read_namespaced_pod_log(...)
        ...

    def get_env(self, service: str) -> dict[str, str]:
        # Read container env spec keys (redacted before returning via MCP)
        ...
```

Optional extras are declared in [`pyproject.toml`](https://github.com/IAmPrem7685/faultline-mcp/blob/main/pyproject.toml): `pip install "faultline-mcp[k8s,github]"`.

---

## Live Demo Sandbox (`demo/`)

A self-contained FastAPI (`checkout-api`) + Prometheus stack is included under [`demo/`](https://github.com/IAmPrem7685/faultline-mcp/tree/main/demo):

```bash
# Scenario 1: HTTP 500 spike (ZeroDivisionError in /checkout)
./demo/trigger_incident.sh 1

# Scenario 2: OOMKill (exit code 137 under 64MB mem_limit via /leak)
./demo/trigger_incident.sh 2

# Scenario 3: Config drift (crash loop missing STRIPE_WEBHOOK_SECRET vs demo/.env.example)
./demo/trigger_incident.sh 3
```

---

## Development & Offline Benchmark

```bash
# Clone and install editable with dev dependencies
git clone https://github.com/IAmPrem7685/faultline-mcp.git
cd faultline-mcp
pip install -e ".[dev]"

# Run unit, live-adapter, and end-to-end MCP tests
pytest -v

# Lint
ruff check src evals demo/app/main.py

# Run deterministic agent triage benchmark (25 iterations per scenario)
python evals/benchmark_agent.py --iterations 25
```

### Offline Benchmark Results (`--mock`, 25 iterations/scenario)

| Scenario | Tool Accuracy | RCA Accuracy | p50 (ms) | p95 (ms) | Log Chars (Raw → Reduced) | Identified Root Cause |
| :--- | ---: | ---: | ---: | ---: | ---: | --- |
| `bad_commit` | 100.0% | 100.0% | 4.26 | 4.72 | 6215 → 573 | Commit `a4f91c2` in `services/pricing.py` |
| `oom_kill` | 100.0% | 100.0% | 3.22 | 3.78 | 0 → 43 | `OOMKilled` (`exit_code=137`) at 100% of 64.0MB limit |
| `config_drift` | 100.0% | 100.0% | 4.05 | 4.55 | 3171 → 858 | Missing `STRIPE_WEBHOOK_SECRET` (redacted diff) |

---

## License

MIT © [Prem Kumar Painkra](https://github.com/IAmPrem7685)
