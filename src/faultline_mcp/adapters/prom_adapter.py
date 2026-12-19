"""Read-only Prometheus HTTP API adapter with metric auto-discovery."""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from faultline_mcp.core.interfaces import MetricsUnavailableError
from faultline_mcp.core.models import ErrorSpike

_DISCOVERY_RE = re.compile(r"http_requests|error|5xx|memory", re.IGNORECASE)
_SERVICE_LABELS = (
    "service",
    "container",
    "container_name",
    "name",
    "job",
    "app",
    "pod",
    "instance",
)
_STATUS_LABELS = ("status", "status_code", "code", "http_status")


def _series_matches_service(labels: dict[str, str], service: str) -> bool:
    target = service.lower().strip()
    if not target:
        return True
    for key in _SERVICE_LABELS:
        val = labels.get(key)
        if not val:
            continue
        low = val.lower()
        if low == target or target in low:
            return True
    return False


def _is_5xx_series(metric_name: str, labels: dict[str, str]) -> bool:
    if re.search(r"error|5xx", metric_name, re.IGNORECASE):
        return True
    for key in _STATUS_LABELS:
        val = str(labels.get(key, "")).strip()
        if val.startswith("5"):
            return True
    return False


def _to_utc_iso(unix_ts: float) -> str:
    return datetime.fromtimestamp(unix_ts, tz=UTC).isoformat().replace("+00:00", "Z")


class PromAdapter:
    """Strictly read-only Prometheus HTTP query adapter with metric auto-discovery."""

    def __init__(
        self,
        base_url: str,
        timeout_secs: float = 5.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_secs = timeout_secs
        self.transport = transport

    def _get_json(
        self,
        client: httpx.Client,
        path: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            resp = client.get(f"{self.base_url}{path}", params=params)
            resp.raise_for_status()
            payload = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise MetricsUnavailableError(f"Prometheus request failed ({path}): {exc}") from exc

        if not isinstance(payload, dict) or payload.get("status") != "success":
            raise MetricsUnavailableError(f"Prometheus returned non-success status for {path}")
        return payload

    def discover_metrics(self, client: httpx.Client) -> list[str]:
        """Auto-discover Prometheus metric names matching http_requests|error|5xx|memory."""
        payload = self._get_json(client, "/api/v1/label/__name__/values")
        names = payload.get("data", [])
        if not isinstance(names, list):
            return []
        return [str(name) for name in names if _DISCOVERY_RE.search(str(name))]

    def _query_range(
        self,
        client: httpx.Client,
        query: str,
        start_ts: float,
        end_ts: float,
        step_secs: int,
    ) -> list[dict[str, Any]]:
        payload = self._get_json(
            client,
            "/api/v1/query_range",
            params={
                "query": query,
                "start": f"{start_ts:.0f}",
                "end": f"{end_ts:.0f}",
                "step": f"{step_secs}s",
            },
        )
        data = payload.get("data", {})
        result = data.get("result", [])
        return result if isinstance(result, list) else []

    def find_error_spikes(self, service: str, window_mins: int = 30) -> list[ErrorSpike]:
        """Query Prometheus for HTTP 5xx/error spikes and memory saturation."""
        now_dt = datetime.now(UTC)
        end_ts = now_dt.timestamp()
        start_ts = (now_dt - timedelta(minutes=window_mins)).timestamp()
        step_secs = 30 if window_mins <= 30 else 60

        with httpx.Client(timeout=self.timeout_secs, transport=self.transport) as client:
            discovered = self.discover_metrics(client)
            if not discovered:
                raise MetricsUnavailableError(
                    "Prometheus has no metrics matching http_requests|error|5xx|memory"
                )

            error_metrics = [
                m for m in discovered if re.search(r"http_requests|error|5xx", m, re.IGNORECASE)
            ]
            memory_metrics = [m for m in discovered if "memory" in m.lower()]

            matched_any_series = False
            spikes: list[ErrorSpike] = []

            # 1. Evaluate HTTP 5xx & error metrics
            for metric_name in error_metrics[:8]:
                is_counter = metric_name.endswith(("_total", "_count"))
                promql = f"rate({metric_name}[1m])" if is_counter else metric_name
                series_list = self._query_range(client, promql, start_ts, end_ts, step_secs)
                for series in series_list:
                    labels = series.get("metric", {})
                    if not isinstance(labels, dict) or not _series_matches_service(labels, service):
                        continue
                    matched_any_series = True
                    if not _is_5xx_series(metric_name, labels):
                        continue

                    spike = self._detect_rate_spike(
                        service=service,
                        metric_name=metric_name,
                        values=series.get("values", []),
                    )
                    if spike is not None:
                        spikes.append(spike)

            # 2. Evaluate container/process memory metrics (detect OOM / limit saturation)
            limit_bytes = self._lookup_memory_limit(
                client, service, memory_metrics, start_ts, end_ts, step_secs
            )
            preferred_mem = [
                m
                for m in memory_metrics
                if m in {
                    "container_memory_working_set_bytes",
                    "container_memory_usage_bytes",
                    "process_resident_memory_bytes",
                }
            ] or [m for m in memory_metrics if "limit" not in m.lower()]

            for metric_name in preferred_mem[:4]:
                series_list = self._query_range(client, metric_name, start_ts, end_ts, step_secs)
                for series in series_list:
                    labels = series.get("metric", {})
                    if not isinstance(labels, dict) or not _series_matches_service(labels, service):
                        continue
                    matched_any_series = True
                    mem_spike = self._detect_memory_spike(
                        service=service,
                        metric_name=metric_name,
                        values=series.get("values", []),
                        limit_bytes=limit_bytes,
                    )
                    if mem_spike is not None:
                        spikes.append(mem_spike)

            if not matched_any_series:
                raise MetricsUnavailableError(
                    f"Prometheus has no metric series matching service '{service}'"
                )

            return spikes

    def _lookup_memory_limit(
        self,
        client: httpx.Client,
        service: str,
        memory_metrics: list[str],
        start_ts: float,
        end_ts: float,
        step_secs: int,
    ) -> float | None:
        if "container_spec_memory_limit_bytes" not in memory_metrics:
            return None
        series_list = self._query_range(
            client, "container_spec_memory_limit_bytes", start_ts, end_ts, step_secs
        )
        for series in series_list:
            labels = series.get("metric", {})
            if isinstance(labels, dict) and _series_matches_service(labels, service):
                points = _parse_points(series.get("values", []))
                if points:
                    val = points[-1][1]
                    if val > 0:
                        return val
        return None

    @staticmethod
    def _detect_rate_spike(
        service: str,
        metric_name: str,
        values: list[Any],
    ) -> ErrorSpike | None:
        points = _parse_points(values)
        if not points:
            return None
        rates = [val for _ts, val in points]
        peak_rate = max(rates)
        if peak_rate <= 0.05:
            return None

        sorted_rates = sorted(rates)
        lower_half = sorted_rates[: max(1, len(sorted_rates) // 2)]
        baseline_rate = sum(lower_half) / len(lower_half)

        threshold = max(baseline_rate * 3.0, 0.1)
        if peak_rate <= threshold:
            return None

        spike_ts = next((ts for ts, val in points if val >= threshold), points[0][0])
        spike_iso = _to_utc_iso(spike_ts)
        return ErrorSpike(
            service=service,
            source="prometheus",
            spike_start=spike_iso,
            peak_rate=round(peak_rate, 3),
            baseline_rate=round(baseline_rate, 3),
            summary=(
                f"Prometheus {metric_name} error rate spiked from {baseline_rate:.2f}/s "
                f"to {peak_rate:.2f}/s starting at {spike_iso}."
            ),
        )

    @staticmethod
    def _detect_memory_spike(
        service: str,
        metric_name: str,
        values: list[Any],
        limit_bytes: float | None,
    ) -> ErrorSpike | None:
        points = _parse_points(values)
        if len(points) < 2:
            return None
        mem_vals = [val for _ts, val in points]
        peak_bytes = max(mem_vals)
        baseline_bytes = sum(mem_vals[: max(1, len(mem_vals) // 3)]) / max(1, len(mem_vals) // 3)
        if peak_bytes <= 0:
            return None

        if limit_bytes and limit_bytes > 0:
            peak_pct = min(100.0, (peak_bytes / limit_bytes) * 100.0)
            base_pct = min(100.0, (baseline_bytes / limit_bytes) * 100.0)
            if peak_pct < 85.0 and peak_bytes <= baseline_bytes * 2.5:
                return None
            threshold_bytes = max(baseline_bytes * 2.0, limit_bytes * 0.75)
            spike_ts = next((ts for ts, val in points if val >= threshold_bytes), points[-1][0])
            spike_iso = _to_utc_iso(spike_ts)
            return ErrorSpike(
                service=service,
                source="prometheus",
                spike_start=spike_iso,
                peak_rate=round(peak_pct, 2),
                baseline_rate=round(base_pct, 2),
                summary=(
                    f"Prometheus {metric_name} climbed from {baseline_bytes / (1024 * 1024):.1f}MB "
                    f"({base_pct:.1f}%) to {peak_bytes / (1024 * 1024):.1f}MB "
                    f"({peak_pct:.1f}% of {limit_bytes / (1024 * 1024):.0f}MB limit)."
                ),
            )

        if peak_bytes <= baseline_bytes * 2.5:
            return None
        threshold_bytes = baseline_bytes * 2.0
        spike_ts = next((ts for ts, val in points if val >= threshold_bytes), points[-1][0])
        spike_iso = _to_utc_iso(spike_ts)
        peak_mb = peak_bytes / (1024 * 1024)
        base_mb = baseline_bytes / (1024 * 1024)
        return ErrorSpike(
            service=service,
            source="prometheus",
            spike_start=spike_iso,
            peak_rate=round(peak_mb, 2),
            baseline_rate=round(base_mb, 2),
            summary=(
                f"Prometheus {metric_name} climbed from {base_mb:.1f}MB to {peak_mb:.1f}MB "
                f"starting around {spike_iso}."
            ),
        )


def _parse_points(raw_values: list[Any]) -> list[tuple[float, float]]:
    parsed: list[tuple[float, float]] = []
    for item in raw_values:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            continue
        try:
            ts = float(item[0])
            val = float(item[1])
        except (TypeError, ValueError):
            continue
        if math.isnan(val) or math.isinf(val):
            continue
        parsed.append((ts, val))
    return parsed
