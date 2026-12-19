"""Sample FastAPI checkout service for reproducing incident triage scenarios."""

from __future__ import annotations

import logging
import os
import traceback
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse
from prometheus_fastapi_instrumentator import Instrumentator

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("checkout-api")

# Global buffer list used by /leak to reproduce OOMKill under 64MB memory limit.
_LEAK_BUFFERS: list[bytearray] = []


def load_webhook_secret() -> str:
    """Validate webhook secret at startup when REQUIRE_WEBHOOK_SECRET=true."""
    if os.environ.get("REQUIRE_WEBHOOK_SECRET", "false").lower() == "true":
        return os.environ["STRIPE_WEBHOOK_SECRET"]
    return os.environ.get("STRIPE_WEBHOOK_SECRET", "")


def apply_tier_discount(total: float, promo_items: int) -> float:
    """Compute per-item promotional discount (intentionally lacks zero check when promo_items=0)."""
    unit_discount = total / promo_items
    return round(max(0.0, total - unit_discount), 2)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    load_webhook_secret()
    logger.info("checkout-api startup complete")
    yield


app = FastAPI(title="checkout-api", version="0.1.0", lifespan=lifespan)
Instrumentator(should_group_status_codes=False).instrument(app).expose(app)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/checkout")
@app.get("/checkout")
def checkout(
    total: float = Query(default=120.0),
    promo_items: int = Query(default=1),
) -> JSONResponse:
    """Process checkout; promo_items=0 triggers a ZeroDivisionError and HTTP 500."""
    try:
        final_total = apply_tier_discount(total=total, promo_items=promo_items)
        return JSONResponse({"status": "charged", "final_total": final_total})
    except Exception as exc:  # noqa: BLE001
        tb = traceback.format_exc()
        logger.error("Unhandled exception in /checkout: %s\n%s", exc, tb)
        raise HTTPException(status_code=500, detail="Internal pricing calculation error") from exc


@app.post("/leak")
@app.get("/leak")
def leak_memory(mb: int = Query(default=20, ge=1, le=256)) -> dict[str, int]:
    """Allocate and dirty `mb` megabytes of RAM to trigger container OOMKill."""
    buf = bytearray(mb * 1024 * 1024)
    # Touch pages so Linux commits physical RSS pages immediately.
    for offset in range(0, len(buf), 4096):
        buf[offset] = 1
    _LEAK_BUFFERS.append(buf)
    total_mb = sum(len(chunk) for chunk in _LEAK_BUFFERS) // (1024 * 1024)
    logger.warning("Allocated %dMB buffer; cumulative leaked memory=%dMB", mb, total_mb)
    return {"allocated_mb": mb, "total_leaked_mb": total_mb}
