"""Log parser, health-check noise filter, stack-trace deduplicator, and file extractor."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from faultline_mcp.core.models import ReducedLogs

_ISO_TS_RE = re.compile(
    r"^(?:\[)?(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)\]?"
)
_SLASH_TS_RE = re.compile(r"^(\d{4}/\d{2}/\d{2}\s+\d{2}:\d{2}:\d{2}(?:\.\d+)?)")
_TIME_ONLY_RE = re.compile(r"(?<!\d)(\d{2}:\d{2}:\d{2})(?!\d)")

_LEVEL_RE = re.compile(
    r"\b(TRACE|DEBUG|INFO|WARN(?:ING)?|ERROR|CRITICAL|FATAL|PANIC)\b",
    re.IGNORECASE,
)

_HEALTH_PATH_RE = re.compile(
    r"(?:GET|HEAD)\s+/(?:healthz?|readyz?|livez?|ping|metrics)(?:\s|\?|$|\"|,)",
    re.IGNORECASE,
)
_HEALTH_AGENT_RE = re.compile(r"(?:kube-probe|Prometheus/\d)", re.IGNORECASE)
_HTTP_5XX_RE = re.compile(r"(?:\s|\"|status[=:]\s*)5\d{2}(?:\s|\"|,|$)")

_ERROR_TEXT_RE = re.compile(
    r"(?:\b(?:ERROR|CRITICAL|FATAL|PANIC|Traceback|Exception|Error|OOMKilled|Killed)\b"
    r"|panic:\s|fatal error:|5\d{2}\s+(?:Internal|Bad|Service|Gateway)|\"\s+5\d{2}\s)",
)

# Stack frame continuation detectors
_PY_TRACE_START_RE = re.compile(r"Traceback \(most recent call last\):")
_PY_CHAIN_RE = re.compile(
    r"^(?:During handling of the above exception|The above exception was the direct cause)"
)
_PY_FRAME_FILE_RE = re.compile(r'^\s*File "([^"]+)", line \d+')
_PY_EXC_END_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Exit|Interrupt|Warning)?(?::.*)?$"
)

_STACK_FRAME_CONT_RE = re.compile(
    r"^(?:"
    r"\s+at\s+"  # JS/TS/Java stack frame
    r"|\s+File\s+\""  # Python frame
    r"|\s+\.\.\.\s+\d+\s+more"  # Java truncated frames
    r"|Caused by:"  # Java chained cause
    r"|goroutine\s+\d+"  # Go panic goroutine
    r"|\s+[^\s:]+\.go:\d+"  # Go file:line frame
    r")"
)

# Candidate file path extraction patterns across Python, Node/TS, Go, Java
_PY_PATH_RE = re.compile(r'File "([^"]+\.py)", line \d+')
_NODE_PATH_RE = re.compile(
    r"at\s+(?:[^\s(]+\s+\()?((?:[A-Za-z]:\\|/|(?:\.\.?/))?[^\s():]+\.(?:ts|tsx|js|jsx|mjs|cjs)):\d+(?::\d+)?\)?"
)
_GO_PATH_RE = re.compile(r"(?:^|\s)((?:[A-Za-z]:\\|/|(?:\.\.?/))?[^\s:()]+\.go):\d+")
_JAVA_PKG_PATH_RE = re.compile(
    r"at\s+([a-zA-Z0-9_.$]+)\.[a-zA-Z0-9_$<>]+\(([a-zA-Z0-9_$]+\.(?:java|kt)):\d+\)"
)
_GENERIC_PATH_LINE_RE = re.compile(
    r"(?:^|[\s(\"])((?:/|\.{1,2}/)[A-Za-z0-9_./-]+\.(?:py|ts|tsx|js|jsx|mjs|cjs|go|java|kt)):\d+"
)

_VENDOR_FRAGMENTS = (
    "/site-packages/",
    "/dist-packages/",
    "/node_modules/",
    "/usr/lib/python",
    "/usr/local/lib/python",
    "node:internal/",
    "<frozen ",
    "<string>",
    "<stdin>",
)

# Normalization patterns for deduplication signatures
_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
_HEX_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]+\b")
_REQ_ID_RE = re.compile(
    r"\b(?:req(?:uest)?_?id|trace_?id|span_?id|correlation_?id)[=:\s]+[A-Za-z0-9._-]+",
    re.IGNORECASE,
)
_INLINE_TS_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"
)


@dataclass
class _ParsedLine:
    raw: str
    text: str
    level: str
    hhmmss: str | None
    is_json: bool


@dataclass
class _ErrorCluster:
    signature: str
    display_text: str
    severity: int
    count: int = 0
    first_ts: str | None = None
    last_ts: str | None = None
    first_index: int = 0
    files: list[str] = field(default_factory=list)


def extract_hhmmss(timestamp_str: str | None) -> str | None:
    """Extract HH:MM:SS from an ISO-8601 or plain timestamp string."""
    if not timestamp_str:
        return None
    match = _TIME_ONLY_RE.search(timestamp_str)
    return match.group(1) if match else None


def extract_stack_files(text: str) -> list[str]:
    """Extract candidate source file paths from Python, Node/TS, Go, and Java stack traces."""
    candidates: list[str] = []

    for match in _PY_PATH_RE.finditer(text):
        candidates.append(match.group(1))
    for match in _NODE_PATH_RE.finditer(text):
        candidates.append(match.group(1))
    for match in _GO_PATH_RE.finditer(text):
        candidates.append(match.group(1))
    for match in _JAVA_PKG_PATH_RE.finditer(text):
        fq_owner = match.group(1)
        filename = match.group(2)
        pkg_parts = fq_owner.split(".")[:-1]
        if pkg_parts:
            candidates.append(f"{'/'.join(pkg_parts)}/{filename}")
        else:
            candidates.append(filename)
    for match in _GENERIC_PATH_LINE_RE.finditer(text):
        candidates.append(match.group(1))

    seen: set[str] = set()
    cleaned: list[str] = []
    for path in candidates:
        norm = path.replace("\\", "/").strip()
        if not norm or any(frag in norm for frag in _VENDOR_FRAGMENTS):
            continue
        if norm not in seen:
            seen.add(norm)
            cleaned.append(norm)
    return cleaned


def _normalize_signature(text: str) -> str:
    """Canonicalize variable IDs/timestamps so identical errors collapse cleanly."""
    sig = _INLINE_TS_RE.sub("<TS>", text)
    sig = _UUID_RE.sub("<UUID>", sig)
    sig = _HEX_ADDR_RE.sub("<ADDR>", sig)
    sig = _REQ_ID_RE.sub("<REQ_ID>", sig)
    sig = re.sub(r"\s+", " ", sig).strip()
    return sig


def _parse_log_line(raw_line: str) -> _ParsedLine:
    stripped = raw_line.rstrip("\r\n")
    candidate = stripped.strip()

    if candidate.startswith("{") and candidate.endswith("}"):
        try:
            payload = json.loads(candidate)
            if isinstance(payload, dict):
                raw_level = str(
                    payload.get("level")
                    or payload.get("levelname")
                    or payload.get("severity")
                    or payload.get("lvl")
                    or "INFO"
                ).upper()
                if raw_level == "WARN":
                    raw_level = "WARNING"

                ts_val = (
                    payload.get("timestamp")
                    or payload.get("time")
                    or payload.get("ts")
                    or payload.get("@timestamp")
                    or payload.get("asctime")
                    or payload.get("created")
                )
                hhmmss = extract_hhmmss(str(ts_val)) if ts_val is not None else None

                msg = str(
                    payload.get("message")
                    or payload.get("msg")
                    or payload.get("event")
                    or payload.get("err")
                    or payload.get("error")
                    or candidate
                )
                tb = (
                    payload.get("traceback")
                    or payload.get("stack")
                    or payload.get("stacktrace")
                    or payload.get("exc_info")
                    or payload.get("exception")
                )
                parts = [f"[{raw_level}] {msg}"]
                if tb and isinstance(tb, str):
                    parts.append(tb.rstrip())
                elif payload.get("path") and payload.get("status"):
                    parts = [
                        f"[{raw_level}] {msg} path={payload['path']} status={payload['status']}"
                    ]
                return _ParsedLine(
                    raw=stripped,
                    text="\n".join(parts),
                    level=raw_level,
                    hhmmss=hhmmss,
                    is_json=True,
                )
        except json.JSONDecodeError:
            pass

    working = stripped
    hhmmss = None
    for ts_re in (_ISO_TS_RE, _SLASH_TS_RE):
        ts_match = ts_re.match(working.lstrip())
        if ts_match:
            hhmmss = extract_hhmmss(ts_match.group(1))
            rest = working.lstrip()[ts_match.end():]
            # Strip only the single timestamp delimiter (e.g. " ", " - ", ": ", " | ")
            # so leading indentation on traceback/stack-frame lines is preserved.
            rest = re.sub(r"^(?:\s[-:|]\s+|[-:|]\s+|\s)", "", rest, count=1)
            working = rest
            break
    if hhmmss is None:
        hhmmss = extract_hhmmss(working)

    level = "UNKNOWN"
    lvl_match = _LEVEL_RE.search(working[:48])
    if lvl_match:
        level = lvl_match.group(1).upper()
        if level == "WARN":
            level = "WARNING"

    return _ParsedLine(
        raw=stripped,
        text=working if working else stripped,
        level=level,
        hhmmss=hhmmss,
        is_json=False,
    )


def _is_health_noise(parsed: _ParsedLine) -> bool:
    if parsed.level in {"ERROR", "CRITICAL", "FATAL", "PANIC"}:
        return False
    if _HTTP_5XX_RE.search(parsed.raw):
        return False
    if parsed.level in {"INFO", "DEBUG", "TRACE", "UNKNOWN"}:
        if _HEALTH_PATH_RE.search(parsed.raw) or _HEALTH_AGENT_RE.search(parsed.raw):
            return True
    return False


def _is_error_start(parsed: _ParsedLine) -> bool:
    if parsed.level in {"ERROR", "CRITICAL", "FATAL", "PANIC"}:
        return True
    if _PY_TRACE_START_RE.search(parsed.text):
        return True
    if _ERROR_TEXT_RE.search(parsed.text) or _HTTP_5XX_RE.search(parsed.raw):
        return True
    return False


def _severity_score(level: str, text: str) -> int:
    if level in {"FATAL", "CRITICAL", "PANIC"} or "OOMKilled" in text:
        return 3
    if "Traceback" in text or "Exception" in text or "Error:" in text or level == "ERROR":
        return 2
    return 1


def _fit_cap(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    if max_chars <= 20:
        return text[:max_chars]
    suffix = "\n... [truncated]"
    return text[: max_chars - len(suffix)].rstrip() + suffix


class LogReducer:
    """Parses, filters, deduplicates, and caps container logs for LLM ingestion."""

    def __init__(self, max_log_chars: int = 4000) -> None:
        self.max_log_chars = max_log_chars

    def reduce(
        self,
        raw_logs: str,
        service: str,
        max_log_chars: int | None = None,
    ) -> ReducedLogs:
        """Reduce raw container logs into a deduplicated, token-capped summary."""
        cap = max_log_chars if max_log_chars is not None else self.max_log_chars
        if not raw_logs or not raw_logs.strip():
            msg = _fit_cap(f"No logs available for service '{service}'.", cap)
            return ReducedLogs(
                service=service,
                total_raw_lines=0,
                unique_errors=0,
                extracted_files=[],
                summary_text=msg,
            )

        raw_lines = [line for line in raw_logs.splitlines() if line.strip()]
        total_raw_lines = len(raw_lines)
        parsed_lines = [_parse_log_line(line) for line in raw_lines]

        clusters: dict[str, _ErrorCluster] = {}
        non_error_context: list[str] = []
        dropped_noise = 0
        idx = 0

        while idx < len(parsed_lines):
            current = parsed_lines[idx]
            if _is_health_noise(current):
                dropped_noise += 1
                idx += 1
                continue

            if _is_error_start(current) or _PY_TRACE_START_RE.search(current.text):
                block_lines = [current.text]
                first_ts = current.hhmmss
                last_ts = current.hhmmss
                severity = _severity_score(current.level, current.text)
                in_python_tb = bool(_PY_TRACE_START_RE.search(current.text))
                in_go_panic = bool(
                    re.search(r"(?:^panic:|fatal error:|goroutine\s+\d+)", current.text)
                )

                lookahead = idx + 1
                while lookahead < len(parsed_lines):
                    nxt = parsed_lines[lookahead]
                    nxt_raw = nxt.raw
                    nxt_txt = nxt.text

                    # Stop grouping when a new non-continuation log line starts
                    if in_python_tb:
                        if _PY_FRAME_FILE_RE.match(nxt_raw) or _PY_FRAME_FILE_RE.match(nxt_txt):
                            block_lines.append(nxt_txt)
                            last_ts = nxt.hhmmss or last_ts
                            lookahead += 1
                            continue
                        if (
                            nxt_raw.startswith((" ", "\t")) or nxt_txt.startswith((" ", "\t"))
                        ) and not nxt.is_json:
                            block_lines.append(nxt_txt)
                            last_ts = nxt.hhmmss or last_ts
                            lookahead += 1
                            continue
                        if _PY_CHAIN_RE.match(nxt_txt):
                            block_lines.append(nxt_txt)
                            last_ts = nxt.hhmmss or last_ts
                            lookahead += 1
                            continue
                        if _PY_EXC_END_RE.match(nxt_txt.strip()) and nxt.level == "UNKNOWN":
                            block_lines.append(nxt_txt.strip())
                            last_ts = nxt.hhmmss or last_ts
                            lookahead += 1
                            in_python_tb = False
                            # Check if chained traceback immediately follows
                            if lookahead < len(parsed_lines) and _PY_CHAIN_RE.match(
                                parsed_lines[lookahead].text
                            ):
                                in_python_tb = True
                                continue
                            break
                        break
                    else:
                        if _PY_TRACE_START_RE.search(nxt_txt):
                            block_lines.append(nxt_txt)
                            last_ts = nxt.hhmmss or last_ts
                            in_python_tb = True
                            lookahead += 1
                            continue
                        if (
                            _STACK_FRAME_CONT_RE.match(nxt_raw)
                            or _STACK_FRAME_CONT_RE.match(nxt_txt)
                        ):
                            block_lines.append(nxt_txt)
                            last_ts = nxt.hhmmss or last_ts
                            if re.match(r"^\s*goroutine\s+\d+", nxt_txt):
                                in_go_panic = True
                            lookahead += 1
                            continue
                        if in_go_panic and (
                            re.match(
                                r"^(?:created by\s+|[A-Za-z0-9_./*()\[\]-]+\(.*\)"
                                r"(?:\s+\+0x[0-9a-f]+)?)$",
                                nxt_txt.strip(),
                            )
                            or re.search(r"\.go:\d+", nxt_txt)
                        ):
                            block_lines.append(nxt_txt)
                            last_ts = nxt.hhmmss or last_ts
                            lookahead += 1
                            continue
                        if (
                            (nxt.raw.startswith(("  ", "\t")) or nxt_txt.startswith(("  ", "\t")))
                            and not nxt.is_json
                            and nxt.level == "UNKNOWN"
                        ):
                            block_lines.append(nxt_txt)
                            last_ts = nxt.hhmmss or last_ts
                            lookahead += 1
                            continue
                        break

                block_text = "\n".join(line for line in block_lines if line)
                sig = _normalize_signature(block_text)
                cluster = clusters.get(sig)
                if cluster is None:
                    cluster = _ErrorCluster(
                        signature=sig,
                        display_text=block_text,
                        severity=severity,
                        count=0,
                        first_ts=first_ts,
                        last_ts=last_ts,
                        first_index=len(clusters),
                        files=extract_stack_files(block_text),
                    )
                    clusters[sig] = cluster
                cluster.count += 1
                if cluster.first_ts is None and first_ts is not None:
                    cluster.first_ts = first_ts
                if last_ts is not None:
                    cluster.last_ts = last_ts
                cluster.severity = max(cluster.severity, severity)
                idx = lookahead
                continue

            # Non-error context line (INFO / WARNING startup, OOM notices, etc.)
            ts_prefix = f"{current.hhmmss} " if current.hhmmss else ""
            non_error_context.append(f"{ts_prefix}{current.text}")
            idx += 1

        ordered_clusters = sorted(
            clusters.values(),
            key=lambda c: (-c.severity, -c.count, c.first_index),
        )

        extracted_files: list[str] = []
        seen_files: set[str] = set()
        for cluster in ordered_clusters:
            for path in cluster.files:
                if path not in seen_files:
                    seen_files.add(path)
                    extracted_files.append(path)

        summary_sections: list[str] = [
            f"Service: {service} | Raw lines: {total_raw_lines} "
            f"| Unique errors: {len(ordered_clusters)} | Noise dropped: {dropped_noise}"
        ]

        if ordered_clusters:
            for cluster in ordered_clusters:
                first_str = cluster.first_ts or "unknown"
                last_str = cluster.last_ts or first_str
                header = f"[x{cluster.count} occurrences | first: {first_str} | last: {last_str}]"
                summary_sections.append(f"{header}\n{cluster.display_text}")
        else:
            summary_sections.append("No explicit error or traceback lines detected.")

        tail_context = _dedupe_preserve_tail(non_error_context[-10:]) if non_error_context else []
        if tail_context:
            summary_sections.append("Recent context lines:\n" + "\n".join(tail_context))

        kept_error_lines = sum(
            len(cluster.display_text.splitlines()) for cluster in ordered_clusters
        )
        dropped_lines = max(0, total_raw_lines - (kept_error_lines + len(tail_context)))

        summary_text = _fit_cap("\n\n".join(summary_sections), cap)

        return ReducedLogs(
            service=service,
            total_raw_lines=total_raw_lines,
            unique_errors=len(ordered_clusters),
            extracted_files=extracted_files,
            summary_text=summary_text,
            dropped_lines=dropped_lines,
        )


def _dedupe_preserve_tail(lines: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    kept: list[str] = []
    for line in lines:
        if line not in seen:
            seen.add(line)
            kept.append(line)
    return kept
