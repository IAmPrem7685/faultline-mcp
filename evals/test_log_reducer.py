"""Deduplication, multi-language file extraction, noise filtering, and token-cap tests."""

from __future__ import annotations

from faultline_mcp.core.log_reducer import LogReducer, extract_stack_files


def test_json_and_plaintext_noise_dropped_and_errors_collapsed() -> None:
    lines = [
        '{"timestamp": "2026-12-17T14:10:00Z", "level": "INFO", "message": "GET /health 200"}',
        '{"timestamp": "2026-12-17T14:10:05Z", "level": "DEBUG", "message": "GET /metrics 200"}',
        "2026-12-17T14:10:10Z INFO 10.0.0.2 - \"GET /healthz HTTP/1.1\" 200",
    ]
    for i in range(6):
        sec = 10 + i * 5
        ts = f"2026-12-17T14:12:{sec:02d}Z"
        lines.extend(
            [
                f"{ts} ERROR Request failed req_id=req-{i} "
                f"trace_id=550e8400-e29b-41d4-a716-44665544000{i}",
                f"{ts} Traceback (most recent call last):",
                f'{ts}   File "/app/services/pricing.py", line 42, in apply_tier_discount',
                f"{ts}     return total / count",
                f"{ts} ZeroDivisionError: division by zero",
            ]
        )

    reducer = LogReducer(max_log_chars=4000)
    reduced = reducer.reduce("\n".join(lines), service="checkout-api")

    assert reduced.service == "checkout-api"
    assert reduced.total_raw_lines == len(lines)
    assert reduced.unique_errors == 1
    assert reduced.extracted_files == ["/app/services/pricing.py"]
    assert "[x6 occurrences | first: 14:12:10 | last: 14:12:35]" in reduced.summary_text
    assert "GET /health" not in reduced.summary_text
    assert "GET /metrics" not in reduced.summary_text
    assert "Noise dropped: 3" in reduced.summary_text
    assert len(reduced.summary_text) <= 4000


def test_extract_stack_files_python_node_go_java() -> None:
    multi_lang_trace = """
Traceback (most recent call last):
  File "/usr/local/lib/python3.12/site-packages/fastapi/routing.py", line 99, in app
    return await endpoint()
  File "/app/services/pricing.py", line 42, in apply_discount
    return total / count

TypeError: Cannot read properties of undefined
    at processPayment (/usr/src/app/src/pay.ts:42:15)
    at async /usr/src/app/node_modules/express/router.js:12:3

panic: runtime error: integer divide by zero
goroutine 1 [running]:
main.computeTotal(0x64, 0x0)
\t/go/src/checkout/pricing.go:88 +0x2a

java.lang.ArithmeticException: / by zero
\tat com.acme.checkout.PricingService.calculate(PricingService.java:42)
\tat com.acme.checkout.CheckoutController.submit(CheckoutController.java:19)
"""
    files = extract_stack_files(multi_lang_trace)
    assert "/app/services/pricing.py" in files
    assert "/usr/src/app/src/pay.ts" in files
    assert "/go/src/checkout/pricing.go" in files
    assert "com/acme/checkout/PricingService.java" in files
    assert "com/acme/checkout/CheckoutController.java" in files
    # Vendor/third-party noise must be excluded
    assert all("site-packages" not in f for f in files)
    assert all("node_modules" not in f for f in files)


def test_hard_character_cap_enforced() -> None:
    lines = [
        f"2026-12-17T14:12:{i % 60:02d}Z ERROR Unique failure #{i}: " + ("x" * 120)
        for i in range(60)
    ]
    reducer = LogReducer(max_log_chars=4000)

    for cap in (4000, 600, 200, 15):
        reduced = reducer.reduce("\n".join(lines), service="checkout-api", max_log_chars=cap)
        assert len(reduced.summary_text) <= cap


def test_empty_logs_handled_gracefully() -> None:
    reducer = LogReducer()
    reduced = reducer.reduce("", service="worker-pdf")
    assert reduced.total_raw_lines == 0
    assert reduced.unique_errors == 0
    assert reduced.extracted_files == []
    assert "worker-pdf" in reduced.summary_text
