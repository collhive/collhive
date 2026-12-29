from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel

from backend.bus import get_bus
from backend.services.health import check_chat_runner, check_database, check_sandbox_runners

router = APIRouter(prefix="/api", tags=["health"])


class HealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    checks: dict[str, Literal["ok", "down"]]


@router.get("/health", response_model=HealthResponse)
async def health(probe: Literal["full", "liveness"] = "full") -> HealthResponse:
    """The platform's health.

    ``probe=liveness`` (the container healthcheck and ``collhive.sh update``'s upgrade
    gate) judges the PROCESS only: the database and the bus. The default also
    reports ``chat_runner`` - no runner alive, or chat
    turns waiting too long - which drives ``degraded`` and the dashboard pill but
    is informational for the container: a web replica is not broken because no
    runner is up, and an upgrade must not wait on (or fail for) one. It also reports
    ``sandbox_runners``: ``down`` when an enabled sandbox runner that records
    use failed its last health check - informational in the same way."""
    db_ok = await check_database()
    # The live bus - its LISTEN connection is up. Without
    # it this process serves chat but no frame reaches the other processes.
    bus_ok = get_bus().connected
    checks: dict[str, Literal["ok", "down"]] = {
        "database": "ok" if db_ok else "down",
        "bus": "ok" if bus_ok else "down",
    }
    if probe == "full":
        # With the database down it cannot be read: down.
        runner_ok = await check_chat_runner() if db_ok else False
        checks["chat_runner"] = "ok" if runner_ok else "down"
        # An enabled sandbox runner that records use failed its last check.
        # Informational for the container, like the chat runner.
        sandbox_ok = await check_sandbox_runners() if db_ok else False
        checks["sandbox_runners"] = "ok" if sandbox_ok else "down"
    status: Literal["ok", "degraded"] = (
        "ok" if all(v == "ok" for v in checks.values()) else "degraded"
    )
    return HealthResponse(status=status, checks=checks)
