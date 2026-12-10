"""Error codes and helpers for the /decide endpoint (Problem Statement 8.4)."""

from __future__ import annotations

from typing import Any

# 400 - malformed request
MALFORMED_JSON = "MALFORMED_JSON"
MISSING_FIELD = "MISSING_FIELD"
INVALID_FIELD = "INVALID_FIELD"
UNKNOWN_TYPE = "UNKNOWN_TYPE"
UNKNOWN_SESSION = "UNKNOWN_SESSION"
UNKNOWN_ACCOUNT = "UNKNOWN_ACCOUNT"

# 409 - conflict with what we already know
PAYLOAD_MISMATCH = "PAYLOAD_MISMATCH"
STALE_SEQ = "STALE_SEQ"

# 422 - ruleset could not be compiled (Rule Language 1.8: never the expected answer)
COMPILATION_FAILED = "COMPILATION_FAILED"

STATUS_FOR_CODE = {
    MALFORMED_JSON: 400,
    MISSING_FIELD: 400,
    INVALID_FIELD: 400,
    UNKNOWN_TYPE: 400,
    UNKNOWN_SESSION: 400,
    UNKNOWN_ACCOUNT: 400,
    PAYLOAD_MISMATCH: 409,
    STALE_SEQ: 409,
    COMPILATION_FAILED: 422,
}


class ApiError(Exception):
    """Raised for any event that cannot be accepted.

    Carries the HTTP status and the error code so the endpoint can answer
    with {"error": code} exactly as Problem Statement 8.4 requires.
    """

    def __init__(self, code: str, status: int | None = None):
        super().__init__(code)
        self.code = code
        self.status = status if status is not None else STATUS_FOR_CODE.get(code, 400)

    def body(self) -> dict[str, Any]:
        return {"error": self.code}
