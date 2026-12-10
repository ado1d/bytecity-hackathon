"""Night Watch HTTP service: GET /health and POST /decide.

The grader streams the events of many simulated nights at us. For every
event we must apply the live ruleset exactly and answer synchronously.
See the Problem Statement for the full contract.
"""

from __future__ import annotations

import json
import logging
import os

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from .errors import ApiError, MALFORMED_JSON, UNKNOWN_SESSION
from .session import DEFAULT_GAP_TIMEOUT_MS, SessionRegistry
from .validate import validate_event

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "info").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("nightwatch")

app = FastAPI(title="Night Watch", version="0.1.0")

registry = SessionRegistry()


@app.get("/health")
async def health() -> dict[str, str]:
    """The grader waits up to 90 seconds for this before the first night."""
    return {"status": "ok"}


def _error_response(exc: ApiError) -> JSONResponse:
    return JSONResponse(status_code=exc.status, content=exc.body())


@app.post("/decide")
async def decide(request: Request) -> Response:
    """Receive one event and return one response.

    Every event type uses this route; the type says which one it is.
    """
    raw = await request.body()
    try:
        event = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return _error_response(ApiError(MALFORMED_JSON))

    if not isinstance(event, dict):
        return _error_response(ApiError(MALFORMED_JSON))

    # The event is checked before anything else happens, so an invalid
    # event changes no state and does not take its seq turn
    # (Problem Statement 8.4).
    try:
        validate_event(event)
    except ApiError as exc:
        return _error_response(exc)

    session_id = event.get("session_id")
    seq = event.get("seq")
    event_type = event.get("type")

    if not isinstance(session_id, str) or not session_id:
        return _error_response(ApiError(UNKNOWN_SESSION))

    session = registry.get(session_id)
    if session is None:
        # A night only exists once its SESSION_START has been accepted.
        if event_type != "SESSION_START":
            return _error_response(ApiError(UNKNOWN_SESSION))
        gap_timeout = DEFAULT_GAP_TIMEOUT_MS
        config = event.get("config")
        if isinstance(config, dict):
            raw_timeout = config.get("gap_timeout_ms")
            if isinstance(raw_timeout, int) and raw_timeout > 0:
                gap_timeout = raw_timeout
        session = registry.create(session_id, gap_timeout)

    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1:
        from .errors import INVALID_FIELD

        return _error_response(ApiError(INVALID_FIELD))

    try:
        status, body = await session.submit(event)
    except ApiError as exc:
        return _error_response(exc)

    return Response(content=body, status_code=status, media_type="application/json")
