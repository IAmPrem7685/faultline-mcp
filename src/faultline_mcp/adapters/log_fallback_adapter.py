"""Fallback metrics adapter computing 1-minute error-rate spikes from container logs."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta

from faultline_mcp.core.interfaces import RuntimeProvider
from faultline_mcp.core.models import ErrorSpike

_ISO_TS_RE = re.compile(
    r"^(?:\[)?(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)\]?"
)
_SLASH_TS_RE = re.compile(r"^(\d{4}/\d{2}/\d{2}\s+\d{2}:\d{2}:\d{2}(?:\.\d+)?)")
_ERROR_LINE_RE = re.compile(
    r"\b(?:ERROR|FATAL|CRITICAL|Exception|panic)\b|(?:\s|\"|status[=:]\s*)500\b|fatal error:"
)


def _parse_log_datetime(raw_ts: str | int | float | None) -> datetime | None:
    if raw_ts is None:
        return None
    if isinstance(raw_ts, (int, float)):
        val = float(raw_ts)
        if val > 1e12:
            val /= 1000.0
        return datetime.fromtimestamp(val, tz=UTC)

    text = str(raw_ts).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    text = text.replace("/", "-")
    # Handle Python logging comma milliseconds "2026-12-17 14:12:00,123"
    if "," in text:
        text = text.replace(",", ".", 1)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _extract_line_dt_and_is_error(line: str) -> tuple[datetime | None, bool]:
    stripped = line.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            payload = json.loads(stripped)
            if isinstance(payload, dict):
                ts_val = (
                    payload.get("timestamp")
                    or payload.get("time")
                    or payload.get("ts")
                    or payload.get("@timestamp")
                    or payload.get("asctime")
                    or payload.get("created")
                )
                dt = _parse_log_datetime(ts_val)
                level = str(
                    payload.get("level")
                    or payload.get("levelname")
                    or payload.get("severity")
                    or ""
                ).upper()
                status = payload.get("status") or payload.get("status_code")
                msg = str(
                    payload.get("message")
                    or payload.get("msg")
                    or payload.get("error")
                    or ""
                )
                is_err = (
                    level in {"ERROR", "CRITICAL", "FATAL", "PANIC"}
                    or (isinstance(status, int) and status == 500)
                    or str(status) == "500"
                    or bool(_ERROR_LINE_RE.search(msg))
                )
                return dt, is_err
        except json.JSONDecodeError:
            pass

    dt = None
    for pattern in (_ISO_TS_RE, _SLASH_TS_RE):
        match = pattern.match(stripped)
        if match:
            dt = _parse_log_datetime(match.group(1))
            break

    is_err = bool(_ERROR_LINE_RE.search(stripped))
    return dt, is_err


class LogFallbackAdapter:
    """Computes 1-minute error buckets from container logs when Prometheus is unavailable."""

    def __init__(
        self,
        runtime: RuntimeProvider,
        min_spike_count: int = 3,
        spike_multiplier: float = 3.0,
    ) -> None:
        self.runtime = runtime
        self.min_spike_count = min_spike_count
        self.spike_multiplier = spike_multiplier

    def find_error_spikes(self, service: str, window_mins: int = 30) -> list[ErrorSpike]:
        """Bucket matching error lines per minute and detect >3x baseline spikes."""
        raw_logs = self.runtime.get_logs(service, tail=2000, since_mins=window_mins)
        if not raw_logs or not raw_logs.strip():
            return []

        all_minutes: list[datetime] = []
        error_counts: dict[datetime, int] = defaultdict(int)
        last_seen_dt: datetime | None = None

        for line in raw_logs.splitlines():
            if not line.strip():
                continue
            dt, is_err = _extract_line_dt_and_is_error(line)
            if dt is not None:
                minute_dt = dt.replace(second=0, microsecond=0)
                last_seen_dt = minute_dt
                all_minutes.append(minute_dt)
            else:
                minute_dt = last_seen_dt

            if is_err and minute_dt is not None:
                error_counts[minute_dt] += 1

        if not all_minutes or not error_counts:
            return []

        min_min = min(all_minutes)
        max_min = max(all_minutes)
        timeline: list[datetime] = []
        cursor = min_min
        while cursor <= max_min:
            timeline.append(cursor)
            cursor += timedelta(minutes=1)

        counts = [error_counts.get(bucket, 0) for bucket in timeline]
        peak_count = max(counts)
        if peak_count < self.min_spike_count:
            return []

        if len(counts) >= 3:
            sorted_counts = sorted(counts)
            lower_half = sorted_counts[: max(1, len(sorted_counts) // 2)]
            baseline_rate = sum(lower_half) / len(lower_half)
        elif len(counts) == 2:
            baseline_rate = float(min(counts))
        else:
            baseline_rate = 0.0

        threshold = max(baseline_rate * self.spike_multiplier, float(self.min_spike_count))
        if baseline_rate > 0 and peak_count <= baseline_rate * self.spike_multiplier:
            return []

        spike_start_dt = next(
            (
                bucket
                for bucket, cnt in zip(timeline, counts, strict=True)
                if cnt >= threshold or cnt == peak_count
            ),
            timeline[counts.index(peak_count)],
        )
        spike_iso = spike_start_dt.isoformat().replace("+00:00", "Z")
        total_errors = sum(counts)

        return [
            ErrorSpike(
                service=service,
                source="log_fallback",
                spike_start=spike_iso,
                peak_rate=round(float(peak_count), 2),
                baseline_rate=round(float(baseline_rate), 2),
                summary=(
                    f"Log fallback detected {total_errors} error lines across "
                    f"{len(timeline)} min(s); peak {peak_count}/min vs baseline "
                    f"{baseline_rate:.2f}/min starting at {spike_iso}."
                ),
            )
        ]
