import traceback
from http import HTTPStatus
from typing import Any, NotRequired, TypedDict, override

from mirino import ExpressionNode, ExpressionTree
from peritype import FWrap, TWrap

from bolinette.core.exceptions import BolinetteError, ParameterError


class WebError(BolinetteError, ParameterError):
    def __init__(
        self,
        message: str,
        error_code: str,
        status: HTTPStatus,
        error_args: dict[str, Any] | None = None,
        *,
        ctrl: TWrap[Any] | None = None,
        route: FWrap[..., Any] | None = None,
    ) -> None:
        ParameterError.__init__(self, ctrl="Controller {}", route="Route {}")
        BolinetteError.__init__(self, self._format_params(message, ctrl=ctrl, route=route))
        self.error_code = error_code
        self.status = status
        self.error_args = error_args or {}

    @override
    def __str__(self) -> str:
        if not self.error_args:
            return self.error_code
        return f"{self.error_code}|{'|'.join(f'{k}:{v}' for k, v in self.error_args.items())}"


class GroupedWebError(WebError):
    def __init__(
        self,
        errors: list[WebError],
        status: HTTPStatus,
        *,
        ctrl: TWrap[Any] | None = None,
        route: FWrap[..., Any] | None = None,
    ) -> None:
        super().__init__(
            "Error raised during route executions",
            "internal.web.exception",
            status,
            {},
            ctrl=ctrl,
            route=route,
        )
        self.errors = errors

    def add(self, *errors: WebError) -> None:
        self.errors.extend(errors)


class BadRequestError(WebError):
    def __init__(
        self,
        message: str,
        error_code: str,
        error_args: dict[str, Any] | None = None,
        *,
        ctrl: TWrap[Any] | None = None,
        route: FWrap[..., Any] | None = None,
    ) -> None:
        super().__init__(message, error_code, HTTPStatus.BAD_REQUEST, error_args, ctrl=ctrl, route=route)


class ForbiddenError(WebError):
    def __init__(
        self,
        message: str,
        error_code: str,
        error_args: dict[str, Any] | None = None,
        *,
        ctrl: TWrap[Any] | None = None,
        route: FWrap[..., Any] | None = None,
    ) -> None:
        super().__init__(message, error_code, HTTPStatus.FORBIDDEN, error_args, ctrl=ctrl, route=route)


class UnauthorizedError(WebError):
    def __init__(
        self,
        message: str,
        error_code: str,
        error_args: dict[str, Any] | None = None,
        *,
        ctrl: TWrap[Any] | None = None,
        route: FWrap[..., Any] | None = None,
    ) -> None:
        super().__init__(message, error_code, HTTPStatus.UNAUTHORIZED, error_args, ctrl=ctrl, route=route)


class MissingParameterError(BadRequestError):
    def __init__(
        self,
        expr: ExpressionNode,
        *,
        ctrl: TWrap[Any] | None = None,
        route: FWrap[..., Any] | None = None,
    ) -> None:
        path = ExpressionTree.format(expr, max_depth=1)
        super().__init__(
            f"Parameter '{path}' is missing in payload",
            "payload.parameter.missing",
            {"path": path},
            ctrl=ctrl,
            route=route,
        )


class ParameterNotNullableError(BadRequestError):
    def __init__(
        self,
        expr: ExpressionNode,
        *,
        ctrl: TWrap[Any] | None = None,
        route: FWrap[..., Any] | None = None,
    ) -> None:
        path = ExpressionTree.format(expr, max_depth=1)
        super().__init__(
            f"Parameter '{path}' must not be null",
            "payload.parameter.not_nullable",
            {"path": path},
            ctrl=ctrl,
            route=route,
        )


class WrongParameterTypeError(BadRequestError):
    def __init__(
        self,
        expr: ExpressionNode,
        target: TWrap[Any],
        *,
        ctrl: TWrap[Any] | None = None,
        route: FWrap[..., Any] | None = None,
    ) -> None:
        path = ExpressionTree.format(expr, max_depth=1)
        super().__init__(
            f"Parameter '{path}' could not be converted to '{target}'",
            "payload.parameter.wrong_type",
            {"path": path},
            ctrl=ctrl,
            route=route,
        )


class NotFoundError(WebError):
    def __init__(
        self,
        message: str,
        error_code: str,
        error_args: dict[str, Any] | None = None,
        *,
        ctrl: TWrap[Any] | None = None,
        route: FWrap[..., Any] | None = None,
    ) -> None:
        super().__init__(message, error_code, HTTPStatus.NOT_FOUND, error_args, ctrl=ctrl, route=route)


class InternalServerError(WebError):
    def __init__(
        self,
        message: str,
        error_code: str | None = None,
        error_args: dict[str, Any] | None = None,
        *,
        ctrl: TWrap[Any] | None = None,
        route: FWrap[..., Any] | None = None,
    ) -> None:
        super().__init__(
            message,
            error_code or "internal.web.exception",
            HTTPStatus.INTERNAL_SERVER_ERROR,
            error_args,
            ctrl=ctrl,
            route=route,
        )


class DispatchError(BolinetteError, ParameterError):
    def __init__(
        self,
        message: str,
        *,
        path: str | None = None,
    ) -> None:
        ParameterError.__init__(self, path="Path {}")
        BolinetteError.__init__(
            self,
            self._format_params(message, path=path),
        )


class NotFoundDispatchError(DispatchError):
    def __init__(self, path: str) -> None:
        super().__init__("did not match any endpoint", path=path)
        self.path = path


class RouteNotFoundDispatchError(NotFoundDispatchError):
    pass


class ChannelNotFoundDispatchError(NotFoundDispatchError):
    pass


class MethodNotAllowedDispatchError(DispatchError):
    def __init__(self, path: str, method: str) -> None:
        super().__init__(
            f"did not match any endpoint with method {method}",
            path=path,
        )
        self.path = path
        self.method = method


class WebErrorHandler:
    @classmethod
    def create_error_payload(cls, err: Exception, debug: bool) -> "tuple[HTTPStatus, ErrorResponseContent]":
        if isinstance(err, WebError):
            status = err.status
            if isinstance(err, GroupedWebError):
                errors = err.errors
            else:
                errors = [err]
        else:
            status = HTTPStatus.INTERNAL_SERVER_ERROR
            errors = [err]
        content: ErrorResponseContent = {
            "status": status.value,
            "reason": status.phrase,
            "errors": [cls._format_error(e) for e in errors],
        }
        if debug:
            content["debug"] = {
                "type": str(type(err)),
                "message": str(err),
                "stacktrace": traceback.format_exc().split("\n"),
            }
        return status, content

    @staticmethod
    def _format_error(err: Exception) -> "ErrorDescription":
        if isinstance(err, WebError):
            message = err.message
            code = err.error_code
            params = err.error_args
        else:
            message = "An unexpected error has occurred while processing the request"
            code = "internal.error"
            params = {}
        f_err: ErrorDescription = {"message": message, "code": code, "params": params}
        return f_err


class DebugErrorDetails(TypedDict):
    type: str
    message: str
    stacktrace: list[str]


class ErrorDescription(TypedDict):
    message: str
    code: str
    params: dict[str, Any]


class ErrorResponseContent(TypedDict):
    status: int
    reason: str
    errors: list[ErrorDescription]
    debug: NotRequired[DebugErrorDetails]
