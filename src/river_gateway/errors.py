from __future__ import annotations

from typing import Any
from urllib.parse import quote

from starlette.responses import JSONResponse


class GatewayError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status_code: int = 400,
        error_type: str = "invalid_request_error",
        code: str = "gateway_error",
        param: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.error_type = error_type
        self.code = code
        self.param = param
        self.headers = headers or {}


class UpstreamError(GatewayError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        code: str = "upstream_error",
        error_type: str = "upstream_error",
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(
            message,
            status_code=status_code,
            error_type=error_type,
            code=code,
            headers=headers,
        )


class ReauthenticationRequired(GatewayError):
    def __init__(
        self, message: str = "River session expired; run `river-gateway login` again."
    ):
        super().__init__(
            message,
            status_code=401,
            error_type="authentication_error",
            code="reauth_required",
            headers={"WWW-Authenticate": 'Bearer error="invalid_token"'},
        )


def error_payload(error: GatewayError) -> dict[str, Any]:
    return {
        "error": {
            "message": error.message,
            "type": error.error_type,
            "param": error.param,
            "code": error.code,
        }
    }


def error_response(error: GatewayError) -> JSONResponse:
    return JSONResponse(
        error_payload(error),
        status_code=error.status_code,
        headers=error.headers,
    )


def unauthorized(
    message: str = "Missing or invalid local gateway API key.",
) -> GatewayError:
    return GatewayError(
        message,
        status_code=401,
        error_type="authentication_error",
        code="invalid_gateway_key",
        headers={"WWW-Authenticate": "Bearer"},
    )


def safe_header_value(value: str) -> str:
    # Prevent accidental control characters when forwarding upstream identifiers.
    return quote(value, safe="!#$&'*+-.^_`|~/:@[]")
