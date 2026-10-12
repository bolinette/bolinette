from http import HTTPStatus
from typing import Any

import pytest
from escondite import Cache
from peritype import wrap_func, wrap_type

from bolinette.core.exceptions import InitError
from bolinette.web import AsgiApplication, Controller, Request, ResponseData, controller, dispatch_error_handler, get
from bolinette.web._asgi._responses import AsgiResponse
from bolinette.web._endpoints import DispatchErrorHandlerMeta
from bolinette.web._endpoints._routes import RouteDispatcher
from bolinette.web.exceptions import (
    BadRequestError,
    ChannelNotFoundDispatchError,
    DispatchError,
    MethodNotAllowedDispatchError,
    NotFoundDispatchError,
    RouteNotFoundDispatchError,
)
from tests.web.conftest import AppFactory, AsgiClient, HttpResult


class _Request:
    def __init__(self, method: str, path: str) -> None:
        self.method = method
        self.path = path
        self.headers: dict[str, str] = {}
        self.query_params: dict[str, list[str]] = {}
        self.path_params: dict[str, str] = {}

    async def raw(self) -> bytes:
        return b""

    async def text(self, *, encoding: str = "utf-8") -> str:
        return ""

    async def json(self, *, cls: Any = None) -> Any:
        return None

    def has_header(self, key: str, /) -> bool:
        return key in self.headers

    def get_header(self, key: str, /) -> str:
        return self.headers[key]


class _UnhandledError(DispatchError):
    def __init__(self) -> None:
        super().__init__("is not handled", path="/x")


def _metas(cache: Cache) -> list[DispatchErrorHandlerMeta[Any]]:
    return list(cache.get(DispatchErrorHandlerMeta.KEY, hint=DispatchErrorHandlerMeta[Any]))


def _items(cache: Cache) -> None:
    @controller("items", cache=cache)
    class Items(Controller):
        @get("")
        async def index(self) -> str:
            return "ok"

    del Items


async def _client(make_app: AppFactory) -> AsgiClient:
    blnt = await make_app()
    return AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())


def _summary(result: HttpResult) -> tuple[int, str]:
    return result.status, result.text


class TestDecorator:
    def test_the_decorator_registers_the_handler(self, cache: Cache) -> None:
        @dispatch_error_handler(NotFoundDispatchError, cache=cache)
        def handler() -> str:
            return "missing"

        [handler_meta] = _metas(cache)

        assert handler_meta.error_tw == wrap_type(NotFoundDispatchError)
        assert handler_meta.handler == wrap_func(handler)

    def test_the_decorated_function_is_returned_unchanged(self, cache: Cache) -> None:
        def handler() -> str:
            return "missing"

        assert dispatch_error_handler(NotFoundDispatchError, cache=cache)(handler) is handler

    def test_a_handler_can_be_registered_directly(self, cache: Cache) -> None:
        def handler() -> str:
            return "missing"

        registered = dispatch_error_handler(NotFoundDispatchError, handler, cache=cache)

        assert registered is handler
        assert [m.handler for m in _metas(cache)] == [wrap_func(handler)]

    def test_any_other_call_is_rejected(self, cache: Cache) -> None:
        with pytest.raises(TypeError):
            dispatch_error_handler(cache=cache)  # pyright: ignore[reportCallIssue]


class TestDefaultHandlers:
    async def test_an_unknown_path_is_not_found(self, make_app: AppFactory, cache: Cache) -> None:
        _items(cache)
        client = await _client(make_app)

        result = await client.request("GET", "/nope")

        assert _summary(result) == (404, "Not Found")
        assert result.headers["content-type"] == "text/plain"

    async def test_an_unknown_method_is_not_allowed(self, make_app: AppFactory, cache: Cache) -> None:
        _items(cache)
        client = await _client(make_app)

        result = await client.request("POST", "/items")

        assert _summary(result) == (405, "Method Not Allowed")
        assert result.headers["content-type"] == "text/plain"


class TestCustomHandlers:
    async def test_a_handler_replaces_the_default(self, make_app: AppFactory, cache: Cache) -> None:
        _items(cache)

        @dispatch_error_handler(NotFoundDispatchError, cache=cache)
        async def handler(data: ResponseData) -> dict[str, str]:
            data.set_status(HTTPStatus.NOT_FOUND)
            return {"error": "missing"}

        client = await _client(make_app)

        result = await client.request("GET", "/nope")

        assert (result.status, result.json()) == (404, {"error": "missing"})
        assert _summary(await client.request("POST", "/items")) == (405, "Method Not Allowed")

    async def test_a_handler_receives_the_error(self, make_app: AppFactory, cache: Cache) -> None:
        _items(cache)

        @dispatch_error_handler(NotFoundDispatchError, cache=cache)
        def not_found(error: NotFoundDispatchError) -> str:
            return f"{error.path}|{error.message}"

        @dispatch_error_handler(MethodNotAllowedDispatchError, cache=cache)
        def not_allowed(error: MethodNotAllowedDispatchError) -> str:
            return f"{error.method} {error.path}"

        client = await _client(make_app)

        assert (await client.request("GET", "/nope")).text == "/nope|Path /nope, did not match any endpoint"
        assert (await client.request("POST", "/items")).text == "POST /items"

    async def test_a_handler_receives_the_request(self, make_app: AppFactory, cache: Cache) -> None:
        @dispatch_error_handler(NotFoundDispatchError, cache=cache)
        def handler(request: Request) -> str:
            return f"{request.method} {request.path}"

        client = await _client(make_app)

        assert (await client.request("DELETE", "/nope")).text == "DELETE /nope"

    async def test_a_base_handler_covers_every_dispatch_error(self, make_app: AppFactory, cache: Cache) -> None:
        _items(cache)

        @dispatch_error_handler(DispatchError, cache=cache)
        def handler(error: DispatchError) -> str:
            return type(error).__name__

        client = await _client(make_app)

        assert (await client.request("GET", "/nope")).text == "RouteNotFoundDispatchError"
        assert (await client.request("POST", "/items")).text == "MethodNotAllowedDispatchError"

    async def test_a_route_handler_serves_routes(self, make_app: AppFactory, cache: Cache) -> None:
        @dispatch_error_handler(RouteNotFoundDispatchError, cache=cache)
        def handler(error: RouteNotFoundDispatchError) -> str:
            return f"route {error.path}"

        client = await _client(make_app)

        assert (await client.request("GET", "/nope")).text == "route /nope"

    async def test_a_channel_handler_does_not_serve_routes(self, make_app: AppFactory, cache: Cache) -> None:
        @dispatch_error_handler(ChannelNotFoundDispatchError, cache=cache)
        def handler() -> str:
            return "channel"

        client = await _client(make_app)

        assert _summary(await client.request("GET", "/nope")) == (404, "Not Found")

    async def test_the_most_specific_handler_wins(self, make_app: AppFactory, cache: Cache) -> None:
        _items(cache)

        @dispatch_error_handler(DispatchError, cache=cache)
        def base() -> str:
            return "base"

        @dispatch_error_handler(NotFoundDispatchError, cache=cache)
        def specific() -> str:
            return "specific"

        client = await _client(make_app)

        assert (await client.request("GET", "/nope")).text == "specific"
        assert (await client.request("POST", "/items")).text == "base"

    async def test_two_handlers_for_one_error_are_rejected(self, make_app: AppFactory, cache: Cache) -> None:
        @dispatch_error_handler(NotFoundDispatchError, cache=cache)
        def first() -> str:
            return "first"

        @dispatch_error_handler(NotFoundDispatchError, cache=cache)
        def second() -> str:
            return "second"

        blnt = await make_app()

        with pytest.raises(InitError, match="only one dispatch error handler can be registered for an error"):
            await blnt.injector.require(RouteDispatcher)

    async def test_a_handler_can_be_added_to_the_dispatcher(self, make_app: AppFactory) -> None:
        def not_found() -> str:
            return "added"

        def not_allowed() -> str:
            return "wrapped"

        blnt = await make_app()
        dispatcher = await blnt.injector.require(RouteDispatcher)
        client = AsgiClient((await blnt.injector.require(AsgiApplication)).get_app())

        dispatcher.add_dispatch_error_handler(NotFoundDispatchError, not_found)
        dispatcher.add_dispatch_error_handler(wrap_type(DispatchError), wrap_func(not_allowed))

        assert (await client.request("GET", "/nope")).text == "added"


class TestFailingHandlers:
    async def test_a_web_error_keeps_its_status(self, make_app: AppFactory, cache: Cache) -> None:
        @dispatch_error_handler(NotFoundDispatchError, cache=cache)
        def handler() -> str:
            raise BadRequestError("Nope", "handler.nope")

        client = await _client(make_app)

        result = await client.request("GET", "/nope")

        assert result.status == 400
        assert result.json()["errors"][0]["code"] == "handler.nope"

    async def test_an_unexpected_error_is_an_internal_error(self, make_app: AppFactory, cache: Cache) -> None:
        @dispatch_error_handler(NotFoundDispatchError, cache=cache)
        def handler() -> str:
            raise RuntimeError("boom")

        client = await _client(make_app)

        result = await client.request("GET", "/nope")

        assert result.status == 500
        assert result.json()["errors"][0]["code"] == "internal.error"

    async def test_an_error_after_the_response_started_is_not_sent(self, make_app: AppFactory, cache: Cache) -> None:
        @dispatch_error_handler(NotFoundDispatchError, cache=cache)
        async def handler() -> Any:
            yield "partial"
            raise RuntimeError("boom")

        client = await _client(make_app)

        result = await client.request("GET", "/nope")

        assert result.status == 200
        assert "partial" in result.text

    async def test_a_dispatch_error_without_a_handler_is_an_internal_error(self, make_app: AppFactory) -> None:
        blnt = await make_app()
        dispatcher = await blnt.injector.require(RouteDispatcher)
        sent: list[dict[str, Any]] = []

        async def send(message: Any) -> None:
            sent.append(message)

        await dispatcher._handle_dispatch_error(  # pyright: ignore[reportPrivateUsage]
            _UnhandledError(), _Request("GET", "/x"), AsgiResponse(send)
        )

        assert HttpResult(sent).status == 500
