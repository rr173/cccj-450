"""Error type shared by the rack turnover service and its HTTP layer."""

from __future__ import annotations


class RackError(Exception):
    """An error that maps directly onto an HTTP JSON error response."""

    def __init__(self, status: int, code: str, message: str, details=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details

    def to_dict(self) -> dict:
        body = {"code": self.code, "message": self.message}
        if self.details is not None:
            body["details"] = self.details
        return {"error": body}


class TransportUnavailable(RuntimeError):
    """Raised by a peer transport when the other cabinet cannot be reached."""
