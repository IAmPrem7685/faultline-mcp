"""Deterministic secret redaction for environment configuration comparisons."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Iterable
from pathlib import Path

from faultline_mcp.core.models import EnvDiffEntry

DEFAULT_SECRET_KEY_PATTERN = (
    r"SECRET|TOKEN|KEY|PASSWORD|PASSWD|DSN|AUTH|CREDENTIAL|PRIVATE|API_KEY|DATABASE_URL"
)

_IGNORED_ENV_DIRS = frozenset({".git", ".venv", "node_modules"})

# Secondary guard for values carrying inline URI credentials or known token prefixes.
_INLINE_VALUE_SECRET_PATTERNS = (
    re.compile(r"://[^:\s/@]+:[^@\s/]+@"),
    re.compile(
        r"\b(?:sk_live_|sk_test_|rk_live_|whsec_|ghp_|gho_|glpat-|AKIA[0-9A-Z]{16}|xox[baprs]-)"
    ),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
)

# Log-safe inline secret scrubbing patterns (avoids clobbering key names like os.environ['SECRET']).
_LOG_URI_CREDS_RE = re.compile(r"(://)([^:\s/@]+):([^@\s/]+)(@)")
_LOG_TOKEN_VALUE_RE = re.compile(
    r"\b(?:sk_live_|sk_test_|rk_live_|whsec_|ghp_|gho_|glpat-|xox[baprs]-)[A-Za-z0-9_\-]{6,}"
    r"|\bAKIA[0-9A-Z]{16}\b"
)
_LOG_PEM_RE = re.compile(
    r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"
    r"(?:[\s\S]*?-----END (?:RSA |EC |OPENSSH )?PRIVATE KEY-----)?"
)
_LOG_KV_SECRET_RE = re.compile(
    r"(?i)"
    r"(\b(?!(?:key|token|auth|secret|credential|password)s?(?:error|exception|warning|interrupt)\b)"
    r"(?:[A-Za-z0-9_]*(?:_|-)|)"
    r"(?:secret|token|password|passwd|dsn|credential|private_?key|api_?key|access_?key|"
    r"auth(?:_?token|_?header)?|database_?url)"
    r"(?:(?:_|-)[A-Za-z0-9_]*)?\b)"
    r"(['\"]?\s*[=:]\s*)"
    r"(['\"]?)"
    r"(?!(?:<SET|<MISSING|<REDACTED|os\.environ\b|environ\b|settings\.|None\b|null\b|true\b|false\b))"
    r"([^\s'\",;)}\]]+)"
    r"(\3)"
)

_STATUS_ORDER = {"missing": 0, "changed": 1, "added": 2}


class SecretRedactor:
    """Deterministically masks sensitive environment variable values without leaking raw data."""

    def __init__(self, extra_patterns: Iterable[str] | None = None) -> None:
        patterns = [DEFAULT_SECRET_KEY_PATTERN]
        if extra_patterns:
            for pattern in extra_patterns:
                cleaned = pattern.strip()
                if cleaned:
                    patterns.append(cleaned)
        combined = "|".join(f"(?:{p})" for p in patterns)
        self._key_regex = re.compile(combined, re.IGNORECASE)

    def is_secret_key(self, key: str) -> bool:
        """Return True if the environment variable key matches secret patterns."""
        return bool(self._key_regex.search(key))

    @staticmethod
    def _is_secret_value(value: str) -> bool:
        return any(pattern.search(value) for pattern in _INLINE_VALUE_SECRET_PATTERNS)

    @staticmethod
    def format_redacted(value: str | None) -> str:
        """Format a secret value deterministically using length and 6-char SHA-256 prefix."""
        if value is None:
            return "<MISSING>"
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:6]
        return f"<SET (len={len(value)}, sha256={digest})>"

    def redact_value(self, key: str, value: str | None) -> tuple[str, bool]:
        """Redact value if key or value shape is sensitive. Returns (display_value, redacted)."""
        key_sensitive = self.is_secret_key(key)
        if value is None:
            return "<MISSING>", key_sensitive
        if key_sensitive or self._is_secret_value(value):
            return self.format_redacted(value), True
        return value, False

    def redact_env(self, env: dict[str, str]) -> dict[str, str]:
        """Return a copy of an environment dict with all sensitive values redacted."""
        return {k: self.redact_value(k, v)[0] for k, v in sorted(env.items())}

    def redact_text(self, text: str) -> str:
        """Mask inline credentials, tokens, PEM blocks, and secret assignments in log text."""
        if not text:
            return text
        scrubbed = _LOG_PEM_RE.sub("<REDACTED_PRIVATE_KEY>", text)
        scrubbed = _LOG_URI_CREDS_RE.sub(r"\1\2:<REDACTED>\4", scrubbed)
        scrubbed = _LOG_TOKEN_VALUE_RE.sub(
            lambda match: self.format_redacted(match.group(0)), scrubbed
        )
        scrubbed = _LOG_KV_SECRET_RE.sub(
            lambda match: (
                f"{match.group(1)}{match.group(2)}{match.group(3)}"
                f"{self.format_redacted(match.group(4))}{match.group(5)}"
            ),
            scrubbed,
        )
        return scrubbed

    def diff_envs(
        self,
        env_a: dict[str, str],
        env_b: dict[str, str],
    ) -> tuple[list[EnvDiffEntry], int]:
        """Compare env_a against reference env_b, redacting all secrets before returning.

        Returns (sorted_diff_entries, unchanged_count).
        """
        all_keys = sorted(set(env_a.keys()) | set(env_b.keys()))
        entries: list[EnvDiffEntry] = []
        unchanged_count = 0

        for key in all_keys:
            in_a = key in env_a
            in_b = key in env_b

            if not in_a and in_b:
                val_b_disp, redacted_b = self.redact_value(key, env_b[key])
                entries.append(
                    EnvDiffEntry(
                        key=key,
                        status="missing",
                        service_a_value="<MISSING>",
                        service_b_value=val_b_disp,
                        redacted=self.is_secret_key(key) or redacted_b,
                    )
                )
            elif in_a and not in_b:
                val_a_disp, redacted_a = self.redact_value(key, env_a[key])
                entries.append(
                    EnvDiffEntry(
                        key=key,
                        status="added",
                        service_a_value=val_a_disp,
                        service_b_value="<MISSING>",
                        redacted=self.is_secret_key(key) or redacted_a,
                    )
                )
            else:
                raw_a = env_a[key]
                raw_b = env_b[key]
                if raw_a == raw_b:
                    unchanged_count += 1
                    continue
                val_a_disp, redacted_a = self.redact_value(key, raw_a)
                val_b_disp, redacted_b = self.redact_value(key, raw_b)
                entries.append(
                    EnvDiffEntry(
                        key=key,
                        status="changed",
                        service_a_value=val_a_disp,
                        service_b_value=val_b_disp,
                        redacted=self.is_secret_key(key) or redacted_a or redacted_b,
                    )
                )

        entries.sort(key=lambda item: (_STATUS_ORDER[item.status], item.key))
        return entries, unchanged_count


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a dotenv-formatted file into a key-value dictionary."""
    env: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if "=" not in line:
            continue
        key, raw_val = line.split("=", 1)
        key = key.strip()
        if not key:
            continue
        val = raw_val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        elif " #" in val:
            val = val.split(" #", 1)[0].rstrip()
        env[key] = val
    return env


def discover_env_files(repo_path: str | Path, max_depth: int = 2) -> list[str]:
    """Discover `.env*` files within repo_path up to max_depth subdirectories.

    Excludes `.git/`, `.venv/`, and `node_modules/`.
    """
    base = Path(repo_path)
    if not base.is_dir():
        return []

    found: list[str] = []
    for root, dirs, files in os.walk(base):
        root_path = Path(root)
        rel_dir = root_path.relative_to(base)
        depth = 0 if rel_dir == Path(".") else len(rel_dir.parts)

        dirs[:] = sorted(d for d in dirs if d not in _IGNORED_ENV_DIRS) if depth < max_depth else []

        for filename in sorted(files):
            if filename.startswith(".env"):
                rel_file = (rel_dir / filename).as_posix() if rel_dir != Path(".") else filename
                found.append(rel_file)

    return sorted(dict.fromkeys(found))

