"""领域异常。API 层把它们映射为稳定的错误码与 HTTP 状态。"""

from __future__ import annotations


class DomainError(Exception):
    status_code = 400
    code = "bad_request"

    def __init__(self, message: str, **extra):
        super().__init__(message)
        self.message = message
        self.extra = extra

    def to_dict(self) -> dict:
        payload = {"error": self.code, "message": self.message}
        if self.extra:
            payload["detail"] = self.extra
        return payload


class ValidationError(DomainError):
    status_code = 422
    code = "validation_error"


class NotFound(DomainError):
    status_code = 404
    code = "not_found"


class Conflict(DomainError):
    status_code = 409
    code = "conflict"


class PermissionDenied(DomainError):
    status_code = 403
    code = "permission_denied"


class Unauthorized(DomainError):
    status_code = 401
    code = "unauthorized"


class QuotaExceeded(DomainError):
    status_code = 429
    code = "quota_exceeded"

    def __init__(self, message: str, **extra):
        super().__init__(message, **extra)
        self.limit = extra.get("limit")
        self.observed = extra.get("observed")
        self.requested = extra.get("requested")


class TooManyRequests(DomainError):
    status_code = 429
    code = "rate_limited"


class PeriodBlocked(Conflict):
    code = "period_blocked"


class JobError(DomainError):
    status_code = 500
    code = "job_failed"
