"""Zero-secret-leakage and deterministic redaction tests."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from faultline_mcp.core.redactor import SecretRedactor, discover_env_files, parse_env_file


def test_default_secret_keys_and_format() -> None:
    redactor = SecretRedactor()
    raw_secret = "super_secret_stripe_value_987654321"
    expected_hash = hashlib.sha256(raw_secret.encode("utf-8")).hexdigest()[:6]

    secret_keys = [
        "STRIPE_SECRET",
        "AUTH_TOKEN",
        "API_KEY",
        "DB_PASSWORD",
        "ADMIN_PASSWD",
        "SENTRY_DSN",
        "BASIC_AUTH",
        "GCP_CREDENTIAL",
        "RSA_PRIVATE_PEM",
        "DATABASE_URL",
        "custom_token_lowercase",
    ]
    for key in secret_keys:
        val, is_redacted = redactor.redact_value(key, raw_secret)
        assert is_redacted is True, f"Expected {key} to be redacted"
        assert val == f"<SET (len={len(raw_secret)}, sha256={expected_hash})>"
        assert raw_secret not in val

    missing_val, missing_redacted = redactor.redact_value("STRIPE_WEBHOOK_SECRET", None)
    assert missing_val == "<MISSING>"
    assert missing_redacted is True


def test_non_secret_keys_preserved() -> None:
    redactor = SecretRedactor()
    for key, val in [
        ("PORT", "8000"),
        ("APP_ENV", "production"),
        ("LOG_LEVEL", "INFO"),
        ("SERVICE_URL", "https://checkout.internal:8000"),
    ]:
        rendered, is_redacted = redactor.redact_value(key, val)
        assert rendered == val
        assert is_redacted is False


def test_custom_patterns_and_inline_value_guards() -> None:
    redactor = SecretRedactor(extra_patterns=[r"^STRIPE_.*", r"WEBHOOK_HASH"])
    val1, red1 = redactor.redact_value("STRIPE_ACCOUNT_ID", "acct_123456789")
    val2, red2 = redactor.redact_value("WEBHOOK_HASH", "deadbeefcafe")
    val3, red3 = redactor.redact_value("REDIS_URI", "redis://admin:hiddenpass@redis:6379/0")

    assert red1 and "acct_123456789" not in val1
    assert red2 and "deadbeefcafe" not in val2
    assert red3 and "hiddenpass" not in val3


def test_diff_envs_zero_secret_leakage() -> None:
    redactor = SecretRedactor()
    secrets = [
        "sk_live_prod_1111111111111111",
        "sk_live_stage_222222222222222",
        "whsec_missing_secret_33333333",
        "postgres://u:prodpass_4444@db/app",
        "extra_runtime_token_55555555",
    ]
    env_a = {
        "APP_ENV": "production",
        "PORT": "8000",
        "STRIPE_API_KEY": secrets[0],
        "DATABASE_URL": secrets[3],
        "RUNTIME_TOKEN": secrets[4],
        "SAME_SECRET": "same_val_123",
    }
    env_b = {
        "APP_ENV": "staging",
        "PORT": "8000",
        "STRIPE_API_KEY": secrets[1],
        "STRIPE_WEBHOOK_SECRET": secrets[2],
        "DATABASE_URL": secrets[3],
        "SAME_SECRET": "same_val_123",
    }

    entries, unchanged = redactor.diff_envs(env_a, env_b)
    assert unchanged == 3  # PORT, DATABASE_URL, SAME_SECRET

    by_key = {e.key: e for e in entries}
    assert by_key["STRIPE_WEBHOOK_SECRET"].status == "missing"
    assert by_key["STRIPE_WEBHOOK_SECRET"].service_a_value == "<MISSING>"
    assert by_key["STRIPE_WEBHOOK_SECRET"].service_b_value.startswith("<SET (len=")
    assert by_key["STRIPE_WEBHOOK_SECRET"].redacted is True

    assert by_key["STRIPE_API_KEY"].status == "changed"
    assert by_key["STRIPE_API_KEY"].service_a_value != by_key["STRIPE_API_KEY"].service_b_value
    assert by_key["STRIPE_API_KEY"].redacted is True

    assert by_key["RUNTIME_TOKEN"].status == "added"
    assert by_key["RUNTIME_TOKEN"].service_b_value == "<MISSING>"
    assert by_key["RUNTIME_TOKEN"].redacted is True

    assert by_key["APP_ENV"].status == "changed"
    assert by_key["APP_ENV"].service_a_value == "production"
    assert by_key["APP_ENV"].service_b_value == "staging"
    assert by_key["APP_ENV"].redacted is False

    serialized = json.dumps([e.model_dump() for e in entries])
    for secret in secrets + ["same_val_123"]:
        assert secret not in serialized


def test_parse_env_file(tmp_path: Path) -> None:
    env_file = tmp_path / ".env.example"
    env_file.write_text(
        "# Comment line\n"
        "export APP_ENV=production\n"
        'STRIPE_WEBHOOK_SECRET="whsec_abc#123"\n'
        "PORT=8000 # trailing comment\n"
        "EMPTY_KEY=\n",
        encoding="utf-8",
    )
    parsed = parse_env_file(env_file)
    assert parsed == {
        "APP_ENV": "production",
        "STRIPE_WEBHOOK_SECRET": "whsec_abc#123",
        "PORT": "8000",
        "EMPTY_KEY": "",
    }


def test_discover_env_files_respects_depth_and_exclusions(tmp_path: Path) -> None:
    for rel in (
        ".env",
        ".env.example",
        "app/.env.local",
        "services/api/.env.prod",
        "a/b/c/.env.too_deep",
        ".git/.env.hidden",
        ".venv/.env.venv",
        "node_modules/.env.nm",
        "README.md",
    ):
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("KEY=value\n", encoding="utf-8")

    discovered = discover_env_files(tmp_path, max_depth=2)
    assert discovered == [".env", ".env.example", "app/.env.local", "services/api/.env.prod"]


def test_redact_text_scrubs_secrets_without_breaking_key_errors() -> None:
    redactor = SecretRedactor()
    sample = (
        "KeyError: 'STRIPE_WEBHOOK_SECRET'\n"
        "secret = os.environ['STRIPE_WEBHOOK_SECRET']\n"
        "DATABASE_URL=postgresql://admin:top_secret_pw@db:5432/app\n"
        "STRIPE_API_KEY=sk_live_1234567890abcdef\n"
        "password=my_inline_password\n"
        "token: \"tok_abc123def456\"\n"
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAK\n-----END RSA PRIVATE KEY-----"
    )
    scrubbed = redactor.redact_text(sample)
    assert "KeyError: 'STRIPE_WEBHOOK_SECRET'" in scrubbed
    assert "os.environ['STRIPE_WEBHOOK_SECRET']" in scrubbed
    assert "top_secret_pw" not in scrubbed
    assert "sk_live_1234567890abcdef" not in scrubbed
    assert "my_inline_password" not in scrubbed
    assert "tok_abc123def456" not in scrubbed
    assert "MIIEowIBAAK" not in scrubbed
    assert "<REDACTED_PRIVATE_KEY>" in scrubbed
