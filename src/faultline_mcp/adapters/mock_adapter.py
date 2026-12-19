"""Seeded mock provider implementing Runtime, Metrics, and VCS for 3 incident scenarios."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from faultline_mcp.core.models import ErrorSpike, ServiceStatus

ScenarioName = Literal["bad_commit", "oom_kill", "config_drift"]


@dataclass
class _ScenarioFixture:
    containers: list[ServiceStatus]
    unhealthy: list[ServiceStatus]
    logs: dict[str, str]
    envs: dict[str, dict[str, str]]
    mock_env_files: dict[str, dict[str, str]]
    spikes: dict[str, list[ErrorSpike]]
    tracked_files: list[str]
    commits: list[dict]
    diffs: dict[str, str]


def _build_bad_commit_logs() -> str:
    lines: list[str] = [
        (
            '{"timestamp": "2026-12-17T14:04:31Z", "level": "INFO", '
            '"message": "checkout-api listening on :8000"}'
        ),
        '{"timestamp": "2026-12-17T14:05:00Z", "level": "INFO", "message": "GET /health 200 OK"}',
        '{"timestamp": "2026-12-17T14:05:05Z", "level": "DEBUG", "message": "GET /metrics 200 OK"}',
        '{"timestamp": "2026-12-17T14:10:00Z", "level": "INFO", "message": "GET /health 200 OK"}',
        '{"timestamp": "2026-12-17T14:11:00Z", "level": "INFO", "message": "GET /metrics 200 OK"}',
    ]
    for idx in range(12):
        minute = 12 + (idx // 4)
        sec = (idx % 4) * 14 + 2
        ts = f"2026-12-17T14:{minute:02d}:{sec:02d}Z"
        lines.extend(
            [
                f"{ts} ERROR Unhandled exception on POST /checkout (req_id=req-{1000 + idx})",
                "Traceback (most recent call last):",
                '  File "/app/services/checkout.py", line 29, in process_checkout',
                "    discounted = apply_tier_discount(cart.total, cart.promo_items)",
                '  File "/app/services/pricing.py", line 42, in apply_tier_discount',
                "    unit_discount = total / item_count",
                "ZeroDivisionError: division by zero",
                f'{{"timestamp": "{ts}", "level": "INFO", "message": "GET /health 200 OK"}}',
            ]
        )
    return "\n".join(lines)


def _build_config_drift_logs() -> str:
    lines: list[str] = [
        "2026-12-17T14:08:00Z INFO GET /health 200 OK",
        "2026-12-17T14:08:05Z DEBUG GET /metrics 200 OK",
    ]
    for idx in range(7):
        minute = 8 + (idx // 3)
        sec = 10 + (idx % 3) * 18
        ts = f"2026-12-17T14:{minute:02d}:{sec:02d}Z"
        lines.extend(
            [
                f"{ts} INFO Booting checkout-api worker pid={410 + idx}",
                f"{ts} CRITICAL Startup configuration error in webhook verifier",
                "Traceback (most recent call last):",
                '  File "/app/services/checkout.py", line 14, in create_app',
                "    webhook_verifier = load_webhook_verifier()",
                '  File "/app/services/stripe_webhook.py", line 18, in load_webhook_verifier',
                "    secret = os.environ['STRIPE_WEBHOOK_SECRET']",
                "KeyError: 'STRIPE_WEBHOOK_SECRET'",
            ]
        )
    return "\n".join(lines)


def _build_fixtures() -> dict[ScenarioName, _ScenarioFixture]:
    common_files = [
        ".env.example",
        "README.md",
        "pyproject.toml",
        "services/auth.py",
        "services/checkout.py",
        "services/pdf_worker.py",
        "services/pricing.py",
        "services/stripe_webhook.py",
    ]

    bad_commit = _ScenarioFixture(
        containers=[
            ServiceStatus(
                name="checkout-api",
                service="checkout-api",
                status="running",
                exit_code=0,
                oom_killed=False,
                restart_count=0,
                started_at="2026-12-17T14:04:30Z",
                finished_at=None,
                error=None,
            )
        ],
        unhealthy=[],
        logs={"checkout-api": _build_bad_commit_logs()},
        envs={
            "checkout-api": {
                "APP_ENV": "production",
                "PORT": "8000",
                "LOG_LEVEL": "INFO",
                "DATABASE_URL": "postgresql://checkout:prod_db_pass_9911@db:5432/checkout",
                "STRIPE_API_KEY": "sk_live_mock_998877665544332211",
                "STRIPE_WEBHOOK_SECRET": "whsec_prod_valid_secret_887766",
                "JWT_SECRET": "jwt_prod_super_secret_key_value_123",
            }
        },
        mock_env_files={},
        spikes={
            "checkout-api": [
                ErrorSpike(
                    service="checkout-api",
                    source="prometheus",
                    spike_start="2026-12-17T14:12:00Z",
                    peak_rate=18.5,
                    baseline_rate=0.1,
                    summary=(
                        "Prometheus http_requests_total{status=~'5..'} spiked from 0.10/s "
                        "to 18.50/s starting at 2026-12-17T14:12:00Z."
                    ),
                )
            ]
        },
        tracked_files=common_files,
        commits=[
            {
                "commit_hash": "e9910ab",
                "author": "bob@acme.dev",
                "timestamp": "2026-12-17T14:15:00Z",
                "message": "chore: update README troubleshooting notes",
                "changed_files": ["README.md"],
            },
            {
                "commit_hash": "a4f91c2",
                "author": "alice@acme.dev",
                "timestamp": "2026-12-17T14:04:00Z",
                "message": "feat(pricing): compute unit discount ratio in apply_tier_discount",
                "changed_files": ["services/pricing.py"],
            },
            {
                "commit_hash": "9b2e110",
                "author": "carol@acme.dev",
                "timestamp": "2026-12-17T13:45:00Z",
                "message": "refactor(auth): tighten bearer token expiry check",
                "changed_files": ["services/auth.py"],
            },
            {
                "commit_hash": "7c0d44a",
                "author": "bob@acme.dev",
                "timestamp": "2026-12-17T11:30:00Z",
                "message": "docs: document checkout env variables",
                "changed_files": ["README.md", ".env.example"],
            },
            {
                "commit_hash": "5f88d01",
                "author": "alice@acme.dev",
                "timestamp": "2026-12-16T20:10:00Z",
                "message": "feat(checkout): wire promo_items into pricing helper",
                "changed_files": ["services/pricing.py", "services/checkout.py"],
            },
        ],
        diffs={
            "a4f91c2": (
                "commit a4f91c2\n"
                "Author: alice@acme.dev\n"
                "Date:   2026-12-17T14:04:00Z\n\n"
                "diff --git a/services/pricing.py b/services/pricing.py\n"
                "--- a/services/pricing.py\n"
                "+++ b/services/pricing.py\n"
                "@@ -39,5 +39,6 @@ def apply_tier_discount(total: float, item_count: int)"
                " -> float:\n"
                "-    if item_count <= 0:\n"
                "-        return total\n"
                "-    return round(total * 0.9, 2)\n"
                "+    # Divide total across qualifying promo items without zero guard\n"
                "+    unit_discount = total / item_count\n"
                "+    return round(max(0.0, total - unit_discount), 2)\n"
            ),
            "9b2e110": (
                "diff --git a/services/auth.py b/services/auth.py\n"
                "@@ -12,2 +12,3 @@ def verify_token(exp: int, now: int) -> bool:\n"
                "-    return exp >= now\n"
                "+    return exp > now\n"
            ),
            "7c0d44a": "diff --git a/README.md b/README.md\n+Updated configuration docs.\n",
            "5f88d01": (
                "diff --git a/services/checkout.py b/services/checkout.py\n"
                "+    discounted = apply_tier_discount(cart.total, cart.promo_items)\n"
            ),
            "e9910ab": "diff --git a/README.md b/README.md\n+Added incident runbook.\n",
        },
    )

    oom_kill = _ScenarioFixture(
        containers=[
            ServiceStatus(
                name="worker-pdf",
                service="worker-pdf",
                status="exited",
                exit_code=137,
                oom_killed=True,
                restart_count=2,
                started_at="2026-12-17T14:01:00Z",
                finished_at="2026-12-17T14:14:22Z",
                error="OOMKilled (exit code 137)",
            )
        ],
        unhealthy=[
            ServiceStatus(
                name="worker-pdf",
                service="worker-pdf",
                status="exited",
                exit_code=137,
                oom_killed=True,
                restart_count=2,
                started_at="2026-12-17T14:01:00Z",
                finished_at="2026-12-17T14:14:22Z",
                error="OOMKilled (exit code 137)",
            )
        ],
        logs={"worker-pdf": ""},
        envs={
            "worker-pdf": {
                "APP_ENV": "production",
                "WORKER_CONCURRENCY": "4",
                "PDF_CACHE_ENABLED": "true",
                "DATABASE_URL": "postgresql://worker:prod_worker_pass@db:5432/checkout",
            }
        },
        mock_env_files={},
        spikes={
            "worker-pdf": [
                ErrorSpike(
                    service="worker-pdf",
                    source="prometheus",
                    spike_start="2026-12-17T14:10:00Z",
                    peak_rate=100.0,
                    baseline_rate=28.0,
                    summary=(
                        "Prometheus container_memory_working_set_bytes climbed from 18.0MB "
                        "(28.0%) to 64.0MB (100.0% of 64MB limit) before OOMKill at 14:14:22Z."
                    ),
                )
            ]
        },
        tracked_files=common_files,
        commits=[
            {
                "commit_hash": "b72e41d",
                "author": "dave@acme.dev",
                "timestamp": "2026-12-17T13:50:00Z",
                "message": "perf(pdf): retain rendered PDF byte buffers in global cache",
                "changed_files": ["services/pdf_worker.py"],
            },
            {
                "commit_hash": "4d119c0",
                "author": "bob@acme.dev",
                "timestamp": "2026-12-17T10:15:00Z",
                "message": "docs: update worker deployment notes",
                "changed_files": ["README.md"],
            },
        ],
        diffs={
            "b72e41d": (
                "commit b72e41d\n"
                "diff --git a/services/pdf_worker.py b/services/pdf_worker.py\n"
                "--- a/services/pdf_worker.py\n"
                "+++ b/services/pdf_worker.py\n"
                "@@ -18,4 +18,7 @@ _RENDER_CACHE: list[bytes] = []\n"
                " def render_invoice(payload: bytes) -> bytes:\n"
                "+    # Unbounded in-memory allocation across requests\n"
                "+    _RENDER_CACHE.append(bytearray(16 * 1024 * 1024))\n"
                "     return payload\n"
            ),
            "4d119c0": "diff --git a/README.md b/README.md\n+Added worker memory limits.\n",
        },
    )

    config_drift = _ScenarioFixture(
        containers=[
            ServiceStatus(
                name="checkout-api",
                service="checkout-api",
                status="restarting",
                exit_code=1,
                oom_killed=False,
                restart_count=7,
                started_at="2026-12-17T14:10:05Z",
                finished_at="2026-12-17T14:10:07Z",
                error="Container crash-looping on startup (exit code 1)",
            ),
            ServiceStatus(
                name="checkout-api-staging",
                service="checkout-api-staging",
                status="running",
                exit_code=0,
                oom_killed=False,
                restart_count=0,
                started_at="2026-12-17T13:55:00Z",
                finished_at=None,
                error=None,
            ),
        ],
        unhealthy=[
            ServiceStatus(
                name="checkout-api",
                service="checkout-api",
                status="restarting",
                exit_code=1,
                oom_killed=False,
                restart_count=7,
                started_at="2026-12-17T14:10:05Z",
                finished_at="2026-12-17T14:10:07Z",
                error="Container crash-looping on startup (exit code 1)",
            )
        ],
        logs={"checkout-api": _build_config_drift_logs()},
        envs={
            "checkout-api": {
                "APP_ENV": "production",
                "PORT": "8000",
                "LOG_LEVEL": "INFO",
                "DATABASE_URL": "postgresql://checkout:prod_db_pass_9911@db:5432/checkout",
                "STRIPE_API_KEY": "sk_live_mock_998877665544332211",
                "JWT_SECRET": "jwt_prod_super_secret_key_value_123",
            },
            "checkout-api-staging": {
                "APP_ENV": "staging",
                "PORT": "8000",
                "LOG_LEVEL": "INFO",
                "DATABASE_URL": "postgresql://checkout:staging_db_pass@db:5432/checkout",
                "STRIPE_API_KEY": "sk_test_mock_112233445566778899",
                "STRIPE_WEBHOOK_SECRET": "whsec_staging_secret_value_abcdef",
                "JWT_SECRET": "jwt_staging_secret_key_value_456",
            },
        },
        mock_env_files={
            ".env.example": {
                "APP_ENV": "production",
                "PORT": "8000",
                "LOG_LEVEL": "INFO",
                "DATABASE_URL": "postgresql://checkout:example_pass@db:5432/checkout",
                "STRIPE_API_KEY": "sk_test_example_placeholder_key",
                "STRIPE_WEBHOOK_SECRET": "whsec_example_webhook_secret_placeholder",
                "JWT_SECRET": "jwt_example_secret_placeholder_value",
            }
        },
        spikes={
            "checkout-api": [
                ErrorSpike(
                    service="checkout-api",
                    source="log_fallback",
                    spike_start="2026-12-17T14:08:00Z",
                    peak_rate=7.0,
                    baseline_rate=0.0,
                    summary=(
                        "Log fallback detected 7 startup crash events peaking at 7.0/min "
                        "(baseline 0.0/min) with KeyError: 'STRIPE_WEBHOOK_SECRET'."
                    ),
                )
            ]
        },
        tracked_files=common_files,
        commits=[
            {
                "commit_hash": "c31a88e",
                "author": "alice@acme.dev",
                "timestamp": "2026-12-17T14:02:00Z",
                "message": "feat(webhooks): require STRIPE_WEBHOOK_SECRET at startup",
                "changed_files": ["services/stripe_webhook.py", ".env.example"],
            },
            {
                "commit_hash": "7c0d44a",
                "author": "bob@acme.dev",
                "timestamp": "2026-12-17T11:30:00Z",
                "message": "docs: document checkout env variables",
                "changed_files": ["README.md"],
            },
        ],
        diffs={
            "c31a88e": (
                "commit c31a88e\n"
                "diff --git a/services/stripe_webhook.py b/services/stripe_webhook.py\n"
                "--- a/services/stripe_webhook.py\n"
                "+++ b/services/stripe_webhook.py\n"
                "@@ -15,4 +15,5 @@ def load_webhook_verifier() -> str:\n"
                "-    return os.environ.get('STRIPE_WEBHOOK_SECRET', '')\n"
                "+    # Fail fast if STRIPE_WEBHOOK_SECRET is absent\n"
                "+    return os.environ['STRIPE_WEBHOOK_SECRET']\n"
            ),
            "7c0d44a": "diff --git a/README.md b/README.md\n+Updated configuration docs.\n",
        },
    )

    return {
        "bad_commit": bad_commit,
        "oom_kill": oom_kill,
        "config_drift": config_drift,
    }


class MockAdapter:
    """In-memory mock provider supporting bad_commit, oom_kill, and config_drift scenarios."""

    def __init__(self, scenario: ScenarioName = "bad_commit") -> None:
        fixtures = _build_fixtures()
        if scenario not in fixtures:
            raise ValueError(f"Unknown mock scenario: {scenario}")
        self.scenario = scenario
        self._fixture = fixtures[scenario]

    def list_containers(self) -> list[ServiceStatus]:
        return list(self._fixture.containers)

    def list_unhealthy(self) -> list[ServiceStatus]:
        return list(self._fixture.unhealthy)

    def list_mock_env_files(self) -> list[str]:
        """Return mock dotenv paths available in this scenario."""
        return sorted(self._fixture.mock_env_files)

    def get_logs(self, service: str, tail: int = 500, since_mins: int = 30) -> str:
        if service not in self._fixture.logs:
            known = ", ".join(sorted(self._fixture.logs))
            raise LookupError(
                f"Service '{service}' not found in mock scenario '{self.scenario}' "
                f"(known: {known})"
            )
        raw = self._fixture.logs[service]
        if not raw:
            return ""
        lines = raw.splitlines()
        return "\n".join(lines[-tail:])

    def get_env(self, service: str) -> dict[str, str]:
        if service not in self._fixture.envs:
            known = ", ".join(sorted(self._fixture.envs))
            raise LookupError(
                f"Service '{service}' not found in mock scenario '{self.scenario}' "
                f"(known: {known})"
            )
        return dict(self._fixture.envs[service])

    def get_mock_env_file(self, target_path: str) -> dict[str, str] | None:
        """Return fallback env-file fixture for zero-config --mock runs."""
        norm = target_path.replace("\\", "/").removeprefix("./").lstrip("/")
        basename = norm.rsplit("/", 1)[-1]
        if norm in self._fixture.mock_env_files:
            return dict(self._fixture.mock_env_files[norm])
        if basename in self._fixture.mock_env_files:
            return dict(self._fixture.mock_env_files[basename])
        return None

    def find_error_spikes(self, service: str, window_mins: int = 30) -> list[ErrorSpike]:
        if service not in self._fixture.spikes and service not in self._fixture.logs:
            raise LookupError(f"Service '{service}' not found in mock scenario '{self.scenario}'")
        return list(self._fixture.spikes.get(service, []))

    def list_tracked_files(self) -> list[str]:
        return list(self._fixture.tracked_files)

    def get_recent_commits(self, since_ts: str, window_hours: int = 24) -> list[dict]:
        return [dict(commit) for commit in self._fixture.commits]

    def get_commit_diff(self, commit_hash: str, max_chars: int = 1500) -> str:
        diff = self._fixture.diffs.get(commit_hash, "")
        if len(diff) <= max_chars:
            return diff
        if max_chars <= 20:
            return diff[:max_chars]
        return diff[: max_chars - 16].rstrip() + "\n... [truncated]"
